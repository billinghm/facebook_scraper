"""Resale-price estimation: what is a CLEAN, RUNNING example of this car worth?

The owner buys damaged cars cheaply in Brisbane, repairs them and sells them on,
so the number that matters is the after-repair value, set against the price of
the wreck. There is no free Australian source of SOLD prices (RedBook and
AutoGrab sell valuation APIs; carsales, Gumtree and Drive block plain fetches;
Kelley Blue Book is US-only; Pickles hides its prices). So the data here is what
this project already collects: Facebook Marketplace ASKING prices. Every figure
below is an asking price, and the one place a "sold" number appears
(``est_sold_median``) is an assumption, not an observation.

Four layers, each usable on its own:

1. **The comparable pool** (:func:`load_pool`). A comparable is a listing that is
   genuinely a whole, clean, running car at a real price. Each way a listing can
   fail that test is one small named function (``rule_*``, all in ``RULES``),
   so each is testable alone and :func:`rule_report` can say how many listings
   each one removes. Validity is the whole game: one "$1" listing, one wreck
   priced as a wreck, or one weekly-repayment ad moves a median of a dozen
   asking prices more than any amount of statistics fixes.
2. **The estimate** (:func:`estimate_resale`). Match on make and model, take the
   year window that yields enough comparables, remove outliers, take quartiles.
3. **Comparables on demand** (:func:`ensure_comps`). The database only holds what
   has been searched for, which is mostly MX-5s, Skylines and damaged "fixer"
   cars (excluded above), so a 2009 Honda Jazz has almost no clean comparables
   until someone looks for them. This runs one bounded Facebook search, at most
   once per make/model per fortnight.
4. **History** (:func:`take_snapshot`, :func:`price_history`). Dated statistics
   written to ``PriceSnapshot``, so a trend survives the listings behind it.

Locking
-------
Everything here that WRITES (:func:`ensure_comps`, :func:`take_snapshot`) or
talks to Facebook must run under the runner's cross-process scrape lock
(``FileLock(runner.LOCK_PATH)``), exactly like every other writer in this app.
Both check it with :func:`assert_scrape_lock_held`. :func:`estimate_resale` and
:func:`price_history` only read, take no lock, and never raise.

Everything needs an active Flask application context (it uses ``db.session``).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy.orm import defer

from .db_instance import db
from .geo import haversine_km
from .logging_setup import logger
from .models import (SOURCE_FACEBOOK, AuctionSale, VEHICLE_CATEGORY_ID, CategoryPlace, CompSearch,
                     Listing, PlaceCoord, PriceHistory, PriceSnapshot, SearchCategory, SearchLocation,
                     place_key, utcnow)


# ── Tuning knobs ──────────────────────────────────────────────────────────────
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# ASSUMPTION, NOT A MEASUREMENT. Facebook gives asking prices and nothing here
# observes what a car actually sold for, so "estimated sold price" is the
# asking-price median less a flat 7% haggle. 7% is a plausible figure for
# private sales, not a calibrated one. When a sold-price source exists (or the
# `sold_proxy` below has enough data to compare against asking prices), fit this
# against it and replace the constant. Override with the NEGOTIATION_DISCOUNT
# environment variable (a fraction: 0.07 = 7%).
NEGOTIATION_DISCOUNT = _env_float("NEGOTIATION_DISCOUNT", 0.07)

SOURCE = "facebook"            # recorded on every PriceSnapshot, for a future second source

# Counts and bands, from the brief.
MIN_COMPS_HIGH = 8             # n >= this: "high" (or "medium" if the window widened)
MIN_COMPS_LOW = 4              # n >= this: "low"; below it there is no estimate at all
YEAR_WINDOWS = (1, 2, 3)       # +/- years tried, narrowest first
MIN_ODOMETER_KM = 1_000        # known odometer outside [1,000, 600,000] means a
MAX_ODOMETER_KM = 600_000      # typo or a placeholder, not a car
MIN_REAL_PRICE = 500           # prices at or below this are tokens, not asking prices

# The km adjustment needs enough comparables WITH a km reading, spread widely
# enough that a slope means something. Below that the honest thing is to report
# the km band and leave the prices alone.
KM_MIN_COMPS = 6
KM_MIN_SPREAD = 40_000
KM_PAIR_MIN_GAP = 5_000        # pairs closer than this give noise, not slope
KM_MAX_ADJUST_FRACTION = 0.30  # no comparable moves more than 30% on km alone

# A listing whose price fell more than this before it vanished was probably a
# fire sale or a stale ad, not a sale at its last asking price.
SOLD_PROXY_MAX_DROP = 0.15

# ── Home-area pricing ─────────────────────────────────────────────────────────
# The owner buys, repairs and resells in Brisbane, so the price that matters is a
# BRISBANE price. Comparables are sorted into three tiers by where the seller is:
#   home       the "Brisbane area": every enabled place learned by a local
#              SearchCategory anchored at HOME_ANCHOR (see home_places())
#   state      the rest of HOME_STATE (Toowoomba, Rockhampton, Cairns ...)
#   interstate everywhere else
# With HOME_MIN_COMPS or more home comparables in the year window the estimate
# uses those alone. Otherwise all tiers are blended: each comparable carries its
# tier's weight, and the state and interstate prices are first multiplied by the
# measured regional factor (below) so they are stated at Brisbane level.
HOME_ANCHOR = os.environ.get("PRICING_HOME_ANCHOR", "Brisbane")
HOME_STATE = os.environ.get("PRICING_HOME_STATE", "QLD").upper()
HOME_MIN_COMPS = 6                       # home-only at or above this many (after trimming)
TIER_WEIGHTS = {"home": 1.0, "state": 0.6, "interstate": 0.35}
# Used only when no local category anchored at HOME_ANCHOR has learned a place
# yet (a fresh install): the metro towns Marketplace labels Brisbane-area cars with.
DEFAULT_HOME_TOWNS = ("Brisbane", "Ipswich", "Logan", "Gold Coast", "Redcliffe",
                      "Caboolture", "Cleveland", "Strathpine", "Springfield", "Capalaba",
                      "Beenleigh", "Morayfield", "North Lakes", "Redland Bay")
# The regional factor: home-area price / elsewhere price, measured, then clamped.
FACTOR_BOUNDS = (0.85, 1.15)
FACTOR_MIN_SIDE = 3            # comparables needed on EACH side of a make/model/year-band
FACTOR_MIN_GROUPS = 3          # make/model/year-bands with both sides needed for a measurement
FACTOR_YEAR_BAND = 3           # model years per band

# A home-anchor place with known coordinates counts as "the Brisbane area" only
# within this distance of the anchor; places never geocoded are taken as they are.
PRICING_HOME_RADIUS_KM = float(os.environ.get("PRICING_HOME_RADIUS_KM", 100))

COMPS_RADIUS_KM = 300          # the on-demand search is wide: any QLD/N-NSW car will do

# Only these categories' membership counts as "this car is a fixer" (the matcher
# decides membership from title AND description, which is the only place most
# damage is ever admitted). Names, lower case, comma-separated.
FIXER_CATEGORY_NAMES = tuple(
    n.strip().lower() for n in
    os.environ.get("PRICING_FIXER_CATEGORIES", "fixer cars").split(",") if n.strip())


# Read at CALL time, never import time — the same reason as scrapers/search.py:
# a CLI that sets the environment after import must still be honoured.
def comps_max_age_days() -> int:
    """Only listings seen within this many days count as comparables."""
    return _env_int("COMPS_MAX_AGE_DAYS", 180)


def comps_max_pages() -> int:
    """Facebook result pages fetched per on-demand search (24 listings each)."""
    return _env_int("COMPS_MAX_PAGES", 2)


def comps_research_days() -> int:
    """A make/model searched more recently than this is not searched again."""
    return _env_int("COMPS_RESEARCH_DAYS", 14)


def comps_public() -> bool | None:
    """Comparables and sold searches run LOGGED OUT (first page of 24) unless
    COMPS_LOGGED_IN is on. Pricing needs prices, not every page, and these
    searches were most of the account's search volume (up to 20 a report,
    four reports a day) when Facebook blocked and then checkpointed it.
    None (logged in unless the account is blocked) when COMPS_LOGGED_IN=1."""
    on = os.environ.get("COMPS_LOGGED_IN", "0").strip().lower() in ("1", "true", "yes", "on")
    return None if on else True


def comps_max_searches_per_run() -> int:
    """Searches one process may make, however many cars it prices."""
    return _env_int("COMPS_MAX_SEARCHES_PER_RUN", 20)


def comps_sold_days() -> int:
    """A make/model whose SOLD search is younger than this is not searched again."""
    return _env_int("COMPS_SOLD_DAYS", 7)


def comps_sold_max_per_run() -> int:
    """Sold searches one process may make. 0 turns them off."""
    return _env_int("COMPS_SOLD_MAX_PER_RUN", 5)


def comps_sold_pages() -> int:
    """Result pages per sold search (24 listings each, most recently sold first)."""
    return max(1, _env_int("COMPS_SOLD_PAGES", 1))


# ── Normalisation ─────────────────────────────────────────────────────────────
# Facebook data spells one car many ways: "Mazda3", "Mazda 3", "mazda2",
# "Mazda Mazda2", "MX-5", "mx5", "Nissan Nissan Skyline". The match is therefore
# made on a COMPACT form (lower case, only letters and digits) and at the TOKEN
# level, so that "mx" + "5" equals "mx5" but "3" does not equal "323".
#
# Makes are a closed list. A title is "YEAR MAKE MODEL ...", so a make that is
# not in the list means we cannot say what the car is, and a listing we cannot
# identify is excluded rather than guessed at. The list covers what is sold new
# in Australia plus the older and rarer marques that turn up as fixers.
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_APOSTROPHE = re.compile(r"[’ʼ'`]")

KNOWN_MAKES = frozenset("""
toyota holden ford mazda nissan honda hyundai kia mitsubishi subaru suzuki
volkswagen bmw mercedesbenz audi lexus jeep isuzu landrover volvo peugeot
renault citroen skoda mini fiat alfaromeo chrysler dodge chevrolet daihatsu saab
jaguar porsche tesla ssangyong ldv haval mg proton greatwall datsun hsv fpv
infiniti genesis mclaren ferrari lamborghini maserati bentley rollsroyce
astonmartin lotus smart opel seat cupra byd rover mahindra tata ram gmc cadillac
buick pontiac lincoln hummer morris austin triumph
""".split())

_MAKES_LONGEST_FIRST = sorted(KNOWN_MAKES, key=len, reverse=True)

# Spellings that mean one of the makes above.
_MAKE_ALIASES = {
    "vw": "volkswagen", "merc": "mercedesbenz", "mercedes": "mercedesbenz",
    "benz": "mercedesbenz", "chev": "chevrolet", "alfa": "alfaromeo",
    "gwm": "greatwall", "landrover": "landrover", "rangerover": "landrover",
}

# A model that is a different, usually cheaper or larger, vehicle once this word
# follows it: "Corolla Cross" is an SUV, "Barina Spark" a city micro-car. Without
# this, a query for the Corolla would be priced against SUVs.
_DISTINCT_NEXT = frozenset({"cross", "spark"})


def _tokens(text: str | None) -> list[str]:
    """Lower-case alphanumeric tokens, apostrophes dropped ("won't" -> "wont")."""
    if not text:
        return []
    return [t for t in _NON_ALNUM.split(_APOSTROPHE.sub("", str(text).lower())) if t]


def norm_make(make: str | None) -> str | None:
    """Canonical make key: "Mercedes-Benz" and "Merc" -> "mercedesbenz",
    "VW" -> "volkswagen". Unknown makes still normalise (to their compact form);
    whether they are KNOWN is a separate question, see :data:`KNOWN_MAKES`."""
    compact = "".join(_tokens(make))
    if not compact:
        return None
    return _MAKE_ALIASES.get(compact, compact)


def _strip_make(tokens: list[str], make: str) -> list[str]:
    """Drop the make from the front of a model: "Mazda Mazda2" -> ["2"],
    "Mazda3" -> ["3"], "Nissan Nissan Skyline" -> ["skyline"].

    A token only loses a make PREFIX when a digit follows it ("mazda2",
    "bmw320i"). Without that guard "minibus" would lose "mini" and "audio" would
    lose "audi".
    """
    out = list(tokens)
    while out:
        first = out[0]
        if norm_make(first) == make:
            out.pop(0)
        elif first.startswith(make) and first[len(make):][:1].isdigit():
            out[0] = first[len(make):]
            break
        else:
            break
    return out


def norm_model(model: str | None, make: str | None = None) -> str | None:
    """Compact model key with the make stripped: "Mazda Mazda2" and "mazda2" ->
    "2"; "MX-5" and "mx5" -> "mx5"; "Santa Fe" -> "santafe"."""
    toks = _tokens(model)
    if make:
        toks = _strip_make(toks, norm_make(make) or "")
    return "".join(toks) or None


def model_tokens(model: str | None, make: str | None = None) -> list[str]:
    toks = _tokens(model)
    return _strip_make(toks, norm_make(make) or "") if make else toks


def normalise_query(make: str | None, model: str | None) -> tuple[str | None, str | None]:
    """(make_key, model_key) for a caller's make and model, or Nones."""
    mk = norm_make(make)
    return mk, (norm_model(model, mk) if mk else None)


# A model that is two tokens in titles but one name: "Santa Fe", "Grand Cherokee".
_TWO_WORD_MODELS = frozenset({
    ("santa", "fe"), ("grand", "cherokee"), ("grand", "vitara"), ("grand", "scenic"),
    ("land", "cruiser"), ("range", "rover"), ("grand", "i10"), ("cr", "v"), ("hr", "v"),
    ("br", "v"), ("wr", "v"), ("gt", "r"), ("rav", "4"),
})


def canonical_model_key(tokens: list[str] | tuple[str, ...]) -> str | None:
    """The model's name as a single compact key, taken from its title tokens.

    Snapshots are keyed by model, and a title's model tokens run on into trim
    and rubbish ("corolla ascent sport hatch"). The model is the FIRST word,
    unless the first word is a prefix that only means something with its
    neighbour: a one or two letter stem and a number ("mx", "5" -> "mx5"; "cx",
    "5"; "bt", "50"), a digit and "series", or a known two-word name.
    """
    if not tokens:
        return None
    first = tokens[0]
    second = tokens[1] if len(tokens) > 1 else None
    if second is not None:
        if first.isalpha() and len(first) <= 2 and second.isdigit():
            return first + second
        if first.isdigit() and second == "series":
            return first + second
        if (first, second) in _TWO_WORD_MODELS:
            return first + second
    return first


def parse_title_identity(title: str | None) -> tuple[str | None, list[str]]:
    """(make_key, model_tokens) read from a "2009 Honda Jazz VTi" style title.

    The make must be a known one within the first six tokens (a title is year,
    make, model, so it is nearly always second). Handles "Mazda3" (make glued to
    the model), a two-word make ("Land Rover"), and a make written twice.
    """
    toks = _tokens(title)
    for i, tok in enumerate(toks[:6]):
        joined = norm_make(tok + toks[i + 1]) if i + 1 < len(toks) else None
        if joined in KNOWN_MAKES:
            return joined, _strip_make(toks[i + 2:], joined)[:6]
        make = norm_make(tok)
        if make in KNOWN_MAKES:
            return make, _strip_make(toks[i + 1:], make)[:6]
        # "mazda3": the make glued to a model that starts with a digit.
        for known in _MAKES_LONGEST_FIRST:
            if len(known) >= 3 and tok.startswith(known) and tok[len(known):][:1].isdigit():
                return known, _strip_make([tok] + toks[i + 1:], known)[:6]
    return None, []


def listing_identity(listing) -> tuple[str | None, list[str]]:
    """(make_key, model_tokens) for a listing.

    Facebook's own vehicle attributes (``make``/``model``, present once a
    listing has been enriched) win when they name a known make: they are what
    the seller selected. Otherwise the title is parsed, which is all a search
    result carries and therefore what most listings have.
    """
    if listing.make and listing.model:
        mk = norm_make(listing.make)
        if mk in KNOWN_MAKES:
            toks = model_tokens(listing.model, mk)
            if toks:
                return mk, toks[:6]
    return parse_title_identity(listing.title)


def model_matches(tokens: list[str] | tuple[str, ...], model_key: str) -> bool:
    """True if a listing's model tokens begin with ``model_key``.

    Token-level on purpose: the first k tokens joined must EQUAL the key, so
    "mx"+"5" matches "mx5" and "3" matches "3 sp25" but not "323". Trim levels
    after the model are ignored ("jazz vti" matches "jazz"), except the few
    words in :data:`_DISTINCT_NEXT` that make it a different vehicle.
    """
    for k in range(1, min(4, len(tokens)) + 1):
        if "".join(tokens[:k]) == model_key:
            nxt = tokens[k] if k < len(tokens) else None
            return nxt not in _DISTINCT_NEXT
    return False


# ── Validity rules ────────────────────────────────────────────────────────────
# Each rule takes a Listing and returns True when the listing must be REJECTED.
# They are ordered cheapest first, because the pool runs them over every listing
# and the last ones may touch the database.
_FLEX = r"[\s\-]+"


def _compile(patterns: list[str]) -> re.Pattern:
    return re.compile("|".join(f"(?:{p})" for p in patterns), re.I)


# The car is not whole, clean or running. Phrases are from the brief; the
# patterns tolerate the variants sellers actually type ("non-runner", "wont
# start", "write-off"). Deliberately blunt: an over-eager match costs one clean
# comparable, a missed one prices a wreck as a good car.
_DAMAGE = _compile([
    rf"\bnot{_FLEX}running\b", r"\bnon[\s\-]*runners?\b", r"\bwon['’]?t\s+start\b",
    r"\bdoesn['’]?t\s+start\b", r"\bneeds?\s+(?:some\s+)?work\b",
    r"\bneeds?\s+(?:some\s+)?repairs?\b", r"\bproject\b",
    r"\bspares?\s+(?:or|and|&)\s+repairs?\b", r"\bwrecking\b", r"\bparts\s+only\b",
    r"\bfor\s+parts\b", r"\bwrite[\s\-]*off\b", r"\bwritten[\s\-]*off\b",
    r"\bwov[ir]\b", r"\bhail\s+damage", r"\baccident", r"\bdamaged\b", r"\bblown\b",
    r"\bhead\s+gasket\b", r"\bno\s+rego\b", r"\bunregistered\b",
    rf"\bsold{_FLEX}as{_FLEX}is\b", rf"\bas{_FLEX}is{_FLEX}where{_FLEX}is\b",
    r"\bmechanics?['’]?s?\s+special\b",
])
# "Accident" and "damaged" are as often DENIED as admitted ("accident free",
# "never been in an accident", "no damage"). Those phrases are removed before the
# test, so a car advertised as clean is not thrown out for saying so.
_DAMAGE_DENIAL = re.compile(
    r"(?:\b(?:no|never|not|without)\s+(?:been\s+)?(?:in\s+(?:an?\s+)?)?(?:any\s+)?"
    r"(?:previous\s+|prior\s+)?(?:accidents?|damage[d]?)\b)"
    r"|\baccident[\s\-]?free\b|\bundamaged\b|\bdamage[\s\-]?free\b", re.I)

# The price is not a price for the car: a repayment, a deposit, a starting
# figure, or "plus costs". "p/w" is only a price trick beside a dollar figure,
# because "p/w" is also how sellers abbreviate POWER WINDOWS in a perfectly
# ordinary car ad.
_PRICE_TRICK = _compile([
    r"\bper\s+week\b", r"/\s*we?e?k\b", r"\bweekly\b", r"\bdeposit\b", r"\bfinance\b",
    r"\bfrom\s*\$", r"\bpoa\b", r"\bnegotiable\s+from\b", r"\bdrive[\s\-]*away\b",
    r"\bplus\s+on[\s\-]?roads?\b", r"\$\s*\d[\d,\.]*\s*(?:p\s*/\s*w|pw)\b",
])

_WANTED = _compile([r"\bwanted\b", r"\bwtb\b", r"\bwant\s+to\s+buy\b", r"\bswap\b"])
# "No swaps" is a seller closing the door on swaps, and appears on a large share
# of ordinary car ads. It is removed before the test, like the accident denials.
_SWAP_DENIAL = re.compile(
    r"\b(?:no|not\s+interested\s+in|not\s+looking\s+for)\s+(?:\w+\s+)?swap(?:s|ping)?\b", re.I)


def _text(listing) -> str:
    return f"{listing.title or ''} {listing.description or ''}"


def parse_odometer(text: str | None) -> int | None:
    """km from free text: "128,000 km", "215K km", "98.5k kms". The search
    parser's own pattern misses the "215K km" form that Facebook's subtitles use
    (it needs digits straight into "km"), so this one is used for the pool."""
    if not text:
        return None
    m = re.search(r"(\d[\d,\.]*)\s*(k)?\s*(?:km|kms|kilometres?|kilometers?)\b", text, re.I)
    if not m:
        return None
    try:
        value = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return int(value * 1000) if m.group(2) else int(value)


def listing_odometer(listing) -> int | None:
    """Best odometer for a listing: the stored value (enrichment, or a title
    hint), else the subtitle of the raw search payload ("215K km"), else the
    title."""
    if listing.odometer_km is not None:
        return listing.odometer_km
    raw = listing.raw_search
    subs = (raw.get("custom_sub_titles_with_rendering_flags")
            or raw.get("custom_sub_titles") or []) if isinstance(raw, dict) else []
    for sub in subs if isinstance(subs, list) else []:
        text = sub.get("subtitle") if isinstance(sub, dict) else sub
        km = parse_odometer(text if isinstance(text, str) else None)
        if km is not None:
            return km
    return parse_odometer(listing.title)


# Prices typed to mean "make me an offer" rather than as a price.
TYPED_PLACEHOLDERS = frozenset({1, 12, 123, 1234, 12345, 123456, 99999, 999999, 111111})


def is_typed_placeholder_price(amount: float | None) -> bool:
    """True for prices that are tokens: anything at or below $500 (no running
    car sells for that), the typed placeholders ($1234, $99999 ...), any
    repeated digit ($11111, $77777) and any ascending run ($2345, $34567).
    ``None`` is False: a missing price is its own rule."""
    if amount is None:
        return False
    if amount <= MIN_REAL_PRICE:
        return True
    if amount != int(amount):
        return False
    whole = int(amount)
    digits = str(whole)
    if whole in TYPED_PLACEHOLDERS:
        return True
    if len(digits) >= 3 and len(set(digits)) == 1:
        return True
    if len(digits) >= 3 and all(int(b) - int(a) == 1 for a, b in zip(digits, digits[1:])):
        return True
    return False


def rule_not_vehicle(listing) -> bool:
    """Facebook's own category is not Vehicles. The reliable car/not-car signal:
    costumes, Hot Wheels, boats and hire ads all fail it."""
    return listing.fb_category_id != VEHICLE_CATEGORY_ID


def rule_part(listing) -> bool:
    """The title names a car part (the matcher's ``is_part`` flag)."""
    return bool(listing.is_part)


def rule_missing_price(listing) -> bool:
    return listing.price_amount is None


def rule_placeholder_price(listing) -> bool:
    """The matcher's placeholder flag, or a typed placeholder price. Both are
    checked because the flag is rebuilt only when the matcher runs."""
    from .matcher import is_placeholder_price
    price = listing.price_amount
    return bool(listing.price_is_placeholder) or (
        price is not None and (is_placeholder_price(price) or is_typed_placeholder_price(price)))


def rule_wanted_or_swap(listing) -> bool:
    """A wanted-to-buy ad or a swap, so the "price" is a budget or nothing."""
    return bool(_WANTED.search(_SWAP_DENIAL.sub(" ", _text(listing))))


def rule_price_trick(listing) -> bool:
    """The number is a weekly repayment, deposit, "from" price or "plus costs"."""
    return bool(_PRICE_TRICK.search(_text(listing)))


def rule_damaged(listing) -> bool:
    """Damaged, non-running, salvage or being wrecked — not the after-repair
    car we are pricing. Reads the description as well as the title, which only
    enriched listings have."""
    return bool(_DAMAGE.search(_DAMAGE_DENIAL.sub(" ", _text(listing))))


def rule_fixer_category(listing) -> bool:
    """The matcher put the listing in a fixer category. That match reads title
    AND description with word-locality, so it catches damage no regex over the
    title could; it matters most for listings that were never enriched."""
    return any((c.name or "").lower() in FIXER_CATEGORY_NAMES for c in listing.categories)


def rule_unknown_identity(listing) -> bool:
    """Year, make or model unknown: it cannot be matched to anything."""
    if listing.year is None:
        return True
    make, toks = listing_identity(listing)
    return make is None or not toks


def rule_odometer_range(listing) -> bool:
    """A KNOWN odometer outside 1,000-600,000 km. Unknown is not rejected."""
    km = listing_odometer(listing)
    return km is not None and not (MIN_ODOMETER_KM <= km <= MAX_ODOMETER_KM)


def rule_stale(listing, now: datetime | None = None, max_age_days: int | None = None) -> bool:
    """Not seen within COMPS_MAX_AGE_DAYS. Not a defect of the listing, but an
    old asking price describes an old market."""
    if listing.last_seen_at is None:
        return True
    age = ((now or utcnow()) - listing.last_seen_at).days
    return age > (comps_max_age_days() if max_age_days is None else max_age_days)


# name -> predicate(listing) -> True to reject. The order is the order the
# sequential counts in rule_report() are attributed in.
RULES = [
    ("not_vehicle_category", rule_not_vehicle),
    ("is_part", rule_part),
    ("missing_price", rule_missing_price),
    ("placeholder_price", rule_placeholder_price),
    ("wanted_or_swap", rule_wanted_or_swap),
    ("price_trick", rule_price_trick),
    ("damaged_text", rule_damaged),
    ("fixer_category", rule_fixer_category),
    ("unknown_identity", rule_unknown_identity),
    ("odometer_out_of_range", rule_odometer_range),
]


def rejection_reason(listing, now: datetime | None = None) -> str | None:
    """Name of the first rule that rejects the listing, or None if it is valid
    (and recent: staleness is checked last)."""
    for name, rule in RULES:
        if rule(listing):
            return name
    if rule_stale(listing, now):
        return "stale"
    return None


def _seller_key(listing) -> str | None:
    return listing.seller_id or (listing.seller_name or "").strip().lower() or None


def dedupe_listings(listings: list) -> list:
    """One listing per seller + title + price, the most recently seen.

    A relisted car comes back under a new id with the same words and price, and
    would otherwise be counted as two cars and drag the median toward itself. A
    listing with no seller at all is never merged: two anonymous "2009 Honda Jazz
    $5,000" may well be two cars.
    """
    best: dict[tuple, object] = {}
    for item in listings:
        seller = _seller_key(item)
        key = (seller, " ".join(_tokens(item.title)), item.price_amount) if seller else ("id", item.fb_id)
        current = best.get(key)
        if current is None or (item.last_seen_at or datetime.min) > (current.last_seen_at or datetime.min):
            best[key] = item
    return list(best.values())


def rule_report(listings: list | None = None, now: datetime | None = None) -> dict:
    """How many listings each rule removes, over ``listings`` (default: the
    whole table).

    ``standalone`` is the rule applied alone to everything: its true reach,
    overlaps and all (a $1 non-runner counts under both price and damage).
    ``sequential`` attributes each listing to the FIRST rule that rejects it, in
    ``RULES`` order, so the sequential column plus ``valid`` plus
    ``duplicates_removed`` adds up to ``total``.
    """
    if listings is None:
        # Facebook only: an auction lot's price is a bid, not an asking price.
        listings = (Listing.query
                    .filter(Listing.source == SOURCE_FACEBOOK)
                    .options(defer(Listing.raw_search_json), defer(Listing.raw_detail_json))
                    .all())
    now = now or utcnow()
    rules = [(name, fn) for name, fn in RULES] + [("stale", lambda l: rule_stale(l, now))]
    standalone = {name: 0 for name, _ in rules}
    sequential = {name: 0 for name, _ in rules}
    survivors = []
    for item in listings:
        first = None
        for name, fn in rules:
            if fn(item):
                standalone[name] += 1
                first = first or name
        if first:
            sequential[first] += 1
        else:
            survivors.append(item)
    kept = dedupe_listings(survivors)
    return {
        "total": len(listings),
        "rules": [{"rule": n, "standalone": standalone[n], "sequential": sequential[n]}
                  for n, _ in rules],
        "duplicates_removed": len(survivors) - len(kept),
        "valid": len(kept),
    }


# ── The pool ──────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Comp:
    """A listing reduced to what pricing needs. Frozen: it is shared between
    the estimate, the sold proxy and the snapshot."""
    fb_id: str
    price: float
    year: int
    km: int | None
    state: str | None
    last_seen_at: datetime | None
    make: str
    model_tokens: tuple
    is_active: bool
    is_sold: bool
    # Evidence that the listing really went: marked sold, or an item-page
    # re-fetch (scrapers.detail.recheck) found it gone. Merely not having been
    # SEEN lately flips is_active too, and is not evidence of anything.
    gone_confirmed: bool = False
    # place_key of the seller's "Town, STATE" label: what decides the home area.
    place: str = ""


def build_comp(listing) -> Comp | None:
    make, toks = listing_identity(listing)
    if make is None or not toks or listing.year is None or listing.price_amount is None:
        return None
    return Comp(
        fb_id=listing.fb_id, price=float(listing.price_amount), year=int(listing.year),
        km=listing_odometer(listing), state=(listing.location_state or None),
        last_seen_at=listing.last_seen_at, make=make, model_tokens=tuple(toks),
        is_active=listing.is_active is not False, is_sold=bool(listing.is_sold),
        gone_confirmed=bool(listing.is_sold) or (
            listing.is_active is False and listing.last_checked_at is not None),
        place=place_key(listing.location_text))


def load_pool(now: datetime | None = None, listings: list | None = None) -> list[Comp]:
    """Every valid, recent, de-duplicated comparable.

    With no ``listings`` it reads the table, pre-filtering in SQL on the cheap
    facts the rules would reject anyway (not a vehicle, no price, no year,
    stale) so only a few thousand rows are ever walked in Python. The raw JSON
    columns are deferred: they are the bulk of every row and are loaded lazily,
    for the odometer fallback, only for listings that survive that far.
    """
    now = now or utcnow()
    if listings is None:
        cutoff = now - timedelta(days=comps_max_age_days())
        listings = (Listing.query
                    .options(defer(Listing.raw_search_json), defer(Listing.raw_detail_json))
                    .filter(Listing.source == SOURCE_FACEBOOK,   # bids are not asking prices
                            Listing.fb_category_id == VEHICLE_CATEGORY_ID,
                            Listing.price_amount.isnot(None), Listing.year.isnot(None),
                            Listing.last_seen_at >= cutoff)
                    .all())
    valid = [item for item in listings if rejection_reason(item, now) is None]
    return [c for c in (build_comp(item) for item in dedupe_listings(valid)) if c]


# ── Statistics ────────────────────────────────────────────────────────────────
def quartiles(values: list[float]) -> tuple[float, float, float]:
    """(p25, median, p75), inclusive method, so a small sample's quartiles stay
    inside the data instead of being extrapolated past it."""
    data = sorted(values)
    if len(data) == 1:
        return data[0], data[0], data[0]
    q1, q2, q3 = statistics.quantiles(data, n=4, method="inclusive")
    return q1, q2, q3


def tukey_fences(values: list[float]) -> tuple[float, float] | None:
    """(low, high) = Q1 - 1.5 IQR, Q3 + 1.5 IQR. None below four values: with
    fewer there is no meaningful spread to call anything an outlier."""
    if len(values) < MIN_COMPS_LOW:
        return None
    q1, _, q3 = quartiles(values)
    iqr = q3 - q1
    return q1 - 1.5 * iqr, q3 + 1.5 * iqr


def remove_outliers(comps: list[Comp]) -> tuple[list[Comp], tuple[float, float] | None]:
    """Drop comparables outside the Tukey fences. Returns (kept, fences)."""
    fences = tukey_fences([c.price for c in comps])
    if fences is None:
        return list(comps), None
    lo, hi = fences
    return [c for c in comps if lo <= c.price <= hi], fences


def theil_sen_slope(points: list[tuple[float, float]]) -> float | None:
    """Median pairwise slope of price on km. Robust to the odd mislabelled car in
    a way least squares is not. Pairs under KM_PAIR_MIN_GAP apart are skipped
    (their slope is noise); None when too few pairs remain."""
    slopes = []
    for i in range(len(points)):
        for j in range(i + 1, len(points)):
            dx = points[j][0] - points[i][0]
            if abs(dx) >= KM_PAIR_MIN_GAP:
                slopes.append((points[j][1] - points[i][1]) / dx)
    return statistics.median(slopes) if len(slopes) >= 10 else None


def km_adjusted_prices(comps: list[Comp], odometer_km: int) -> tuple[list[float], str]:
    """Prices restated to ``odometer_km``, plus a sentence on what was done.

    Fits price ~ km across the set with Theil-Sen, then moves each comparable
    by slope x (our km - its km). A comparable with no reading is assumed to
    sit at the set's median km, so it is not left on a different footing from
    its neighbours. Each move is capped at 30% of that listing's price, so one
    bad slope can't rewrite the market.

    Simple on purpose. It does NOT adjust when there are fewer than 6 readings,
    when they span under 40,000 km, or when the fitted slope is not downward
    (cars do not get dearer with use, so that is noise): it returns the prices
    unchanged and reports the km band it saw instead.
    """
    prices = [c.price for c in comps]
    known = [(float(c.km), c.price) for c in comps if c.km is not None]
    if not known:
        return prices, "km not adjusted (no comparable has an odometer reading)"
    lo, hi = min(k for k, _ in known), max(k for k, _ in known)
    band = f"comparables span {lo:,.0f}-{hi:,.0f} km"
    if len(known) < KM_MIN_COMPS or hi - lo < KM_MIN_SPREAD:
        return prices, (f"km not adjusted (only {len(known)} readings, "
                        f"{band}); asked for {odometer_km:,} km")
    slope = theil_sen_slope(known)
    if slope is None or slope >= 0:
        return prices, f"km not adjusted (no downward trend in price with km; {band})"
    median_km = statistics.median(k for k, _ in known)
    adjusted = []
    for c in comps:
        km = float(c.km) if c.km is not None else median_km
        move = slope * (odometer_km - km)
        cap = KM_MAX_ADJUST_FRACTION * c.price
        adjusted.append(c.price + max(-cap, min(cap, move)))
    return adjusted, (f"km-adjusted to {odometer_km:,} km (Theil-Sen {slope * 1000:+,.0f} $/1000km "
                      f"over {len(known)} readings; {band})")


# ── Regions ───────────────────────────────────────────────────────────────────
def default_home_places() -> frozenset[str]:
    return frozenset(place_key(f"{town}, {HOME_STATE}") for town in DEFAULT_HOME_TOWNS)


def home_places() -> frozenset[str]:
    """The place keys that count as the home area ("the Brisbane area").

    The union of the ENABLED places of every local SearchCategory anchored at
    ``HOME_ANCHOR`` (Fixer Cars, MX-5 Parts ...): each learned its towns from
    Facebook searches run around that anchor, so the union is "where a search
    around Brisbane found cars". Filtered to ``HOME_STATE``, because a learned
    label can be a state away (Facebook's radius is not perfectly respected, and
    a category's own geography gate is not a pricing region). Falls back to
    :data:`DEFAULT_HOME_TOWNS` when no category has learned anything yet.
    One cheap query; callers that need it more than once hold on to the result.
    """
    rows = (db.session.query(CategoryPlace.label, SearchLocation.latitude,
                             SearchLocation.longitude)
            .join(SearchCategory, SearchCategory.id == CategoryPlace.category_id)
            .join(SearchLocation, SearchLocation.id == SearchCategory.location_id)
            .filter(db.func.lower(SearchLocation.name) == HOME_ANCHOR.lower(),
                    CategoryPlace.enabled.is_(True)).all())
    suffix = f", {HOME_STATE.lower()}"
    coords = {k: (lat, lng) for k, lat, lng in
              db.session.query(PlaceCoord.place_key, PlaceCoord.lat, PlaceCoord.lng)
              .filter(PlaceCoord.status == "ok", PlaceCoord.lat.isnot(None))}
    keys = set()
    for label, alat, alng in rows:
        key = place_key(label)
        if not key.endswith(suffix):
            continue
        point = coords.get(key)
        # A learned label can be hundreds of km out (Facebook pads results), so
        # with coordinates the distance decides; without, the label is trusted.
        if point is not None and haversine_km(alat, alng, *point) > PRICING_HOME_RADIUS_KM:
            continue
        keys.add(key)
    return frozenset(keys) if keys else default_home_places()


def tier_of(comp: Comp, home: frozenset[str], state: str) -> str:
    """"home", "state" or "interstate" for one comparable."""
    if home and comp.place in home:
        return "home"
    if state and (comp.state or "").upper() == state:
        return "state"
    return "interstate"


def compute_regional_factor(pool: list[Comp], home: frozenset[str]) -> dict:
    """How much cheaper (<1) or dearer (>1) the home area is than elsewhere.

    For every make/model/year-band (``FACTOR_YEAR_BAND`` model years) with at
    least ``FACTOR_MIN_SIDE`` comparables BOTH at home and elsewhere, the ratio
    of the two medians; the factor is the median of those ratios, clamped to
    ``FACTOR_BOUNDS``. Comparing like with like is the point: a raw home/elsewhere
    median would mostly measure which models happen to be sold where. With fewer
    than ``FACTOR_MIN_GROUPS`` usable bands there is no measurement, and the
    factor is 1.0 (no adjustment). Asking prices throughout, like everything here.
    """
    out = {"factor": 1.0, "raw": None, "groups": 0, "used": False,
           "bounds": list(FACTOR_BOUNDS), "reason": ""}
    if not home:
        out["reason"] = "no home area"
        return out
    groups: dict[tuple, tuple[list[float], list[float]]] = {}
    for c in pool:
        model_key = canonical_model_key(c.model_tokens)
        if not model_key:
            continue
        side = groups.setdefault((c.make, model_key, c.year // FACTOR_YEAR_BAND), ([], []))
        side[0 if c.place in home else 1].append(c.price)
    ratios = [statistics.median(h) / statistics.median(e)
              for h, e in groups.values()
              if len(h) >= FACTOR_MIN_SIDE and len(e) >= FACTOR_MIN_SIDE
              and statistics.median(e) > 0]
    out["groups"] = len(ratios)
    if len(ratios) < FACTOR_MIN_GROUPS:
        out["reason"] = (f"only {len(ratios)} model/year group(s) with {FACTOR_MIN_SIDE}+ "
                         f"listings at home and elsewhere (need {FACTOR_MIN_GROUPS}); not adjusted")
        return out
    raw = statistics.median(ratios)
    clamped = max(FACTOR_BOUNDS[0], min(FACTOR_BOUNDS[1], raw))
    out.update(raw=round(raw, 4), factor=round(clamped, 4), used=True,
               reason=f"median of {len(ratios)} model/year home:elsewhere price ratios")
    return out


_FACTOR_CACHE: dict = {}


def regional_factor(pool: list[Comp], home: frozenset[str]) -> dict:
    """:func:`compute_regional_factor`, remembered for the process. The key is
    the pool's size and total price plus the home set, so a changed pool is
    recomputed and an unchanged one (a report pricing forty cars) is not."""
    key = (len(pool), round(sum(c.price for c in pool), 2), frozenset(home))
    if _FACTOR_CACHE.get("key") != key:
        _FACTOR_CACHE["key"] = key
        _FACTOR_CACHE["value"] = compute_regional_factor(pool, home)
    return dict(_FACTOR_CACHE["value"])


def reset_caches() -> None:
    _FACTOR_CACHE.clear()


def regional_factor_info(now: datetime | None = None) -> dict:
    """The factor as it stands on the live database, for inspection."""
    home = home_places()
    return {**regional_factor(load_pool(now), home), "home_places": len(home)}


# ── The estimate ──────────────────────────────────────────────────────────────
def _empty(make, model, year, *, method: str, year_window: int = YEAR_WINDOWS[-1],
           n: int = 0, ids: list[str] | None = None, tiers: dict | None = None,
           regional: dict | None = None) -> dict:
    return {"make": make, "model": model, "year": year, "n": n, "median": None,
            "p25": None, "p75": None, "est_sold_median": None, "confidence": "none",
            "year_window": year_window, "method": method, "comparable_ids": ids or [],
            "home": None, "national": None, "scope": None,
            "tiers": tiers or {"home": 0, "state": 0, "interstate": 0},
            "regional_factor": regional,
            "sold_proxy": {"n": 0, "median": None, "unconfirmed": 0}}


def _match(pool: list[Comp], make_key: str, model_key: str) -> list[Comp]:
    return [c for c in pool if c.make == make_key and model_matches(c.model_tokens, model_key)]


def weighted_quantiles(values: list[float], weights: list[float],
                       qs: tuple = (0.25, 0.5, 0.75)) -> tuple[float, ...]:
    """Weighted p25/median/p75. With equal weights this IS :func:`quartiles`
    (the inclusive method): point i sits at C(i-1) / (W - w_i), which is
    i/(n-1) for equal weights, and a quantile interpolates between neighbours."""
    pairs = sorted(zip(values, weights))
    if len(pairs) == 1:
        return tuple(pairs[0][0] for _ in qs)
    total, before, pos = sum(w for _, w in pairs), 0.0, []
    for _, w in pairs:
        pos.append(before / (total - w) if total > w else 0.0)
        before += w
    pos[-1] = 1.0
    out = []
    for q in qs:
        i = next((k for k in range(len(pairs)) if pos[k] >= q), len(pairs) - 1)
        if i == 0 or pos[i] == pos[i - 1]:
            out.append(pairs[i][0])
        else:
            frac = (q - pos[i - 1]) / (pos[i] - pos[i - 1])
            out.append(pairs[i - 1][0] + frac * (pairs[i][0] - pairs[i - 1][0]))
    return tuple(out)


@dataclass
class _Window:
    """One year window's candidates."""
    window: int
    in_window: list          # every matching comparable in the window (originals)
    selected: list           # what the estimate uses: home level prices (adjusted copies) or home comps
    home_only: bool
    tiers: dict              # kept comparables per tier, blend view
    tier_by_id: dict
    trimmed: int             # outliers removed from the selection's own population


def _window_selection(matched: list[Comp], year: int, window: int, home: frozenset[str],
                      state: str, factor: float) -> _Window:
    """Home-only when the home area alone has HOME_MIN_COMPS comparables (after
    its own outlier trim); otherwise every tier, state and interstate prices
    multiplied by ``factor`` first, then trimmed together."""
    in_window = [c for c in matched if abs(c.year - year) <= window]
    tier_by_id = {c.fb_id: tier_of(c, home, state) for c in in_window}
    home_all = [c for c in in_window if tier_by_id[c.fb_id] == "home"]
    home_kept, _ = remove_outliers(home_all)
    adjusted = [c if tier_by_id[c.fb_id] == "home" else replace(c, price=round(c.price * factor, 2))
                for c in in_window]
    blend_kept, _ = remove_outliers(adjusted)
    tiers = {t: sum(1 for c in blend_kept if tier_by_id[c.fb_id] == t)
             for t in ("home", "state", "interstate")}
    if home and len(home_kept) >= HOME_MIN_COMPS:
        return _Window(window, in_window, home_kept, True, tiers, tier_by_id,
                       len(home_all) - len(home_kept))
    return _Window(window, in_window, blend_kept, False, tiers, tier_by_id,
                   len(in_window) - len(blend_kept))


def _summary(prices: list[float], weights: list[float], discount: float) -> dict:
    p25, median, p75 = weighted_quantiles(prices, weights)
    return {"n": len(prices), "median": round(median, 2), "p25": round(p25, 2),
            "p75": round(p75, 2), "est_sold_median": round(median * (1 - discount), 2)}


def estimate_from_comps(pool: list[Comp], make_key: str, model_key: str, year: int,
                        odometer_km: int | None = None, *, state: str = "QLD",
                        exclude_fb_id: str | None = None, discount: float | None = None,
                        home: frozenset[str] | None = None,
                        regional: dict | None = None) -> tuple[dict, list[Comp], tuple | None]:
    """The estimate, as a pure function of an already-built pool.

    ``home`` is the set of home-area place keys (none: there is no home tier and
    the requested state is the primary region); ``regional`` is a
    :func:`regional_factor` result (omitted: measured from ``pool``). A request
    for the whole country (``state`` "AU"/"ALL"/"NATIONAL") ignores both: every
    comparable counts equally, unadjusted.

    Returns (result, comparables_used, None). The comparables are the originals
    (never the factor-adjusted copies), so the sold proxy sees real prices, and
    outliers are already out, hence no fences. The result has no ``sold_proxy`` yet.
    """
    discount = NEGOTIATION_DISCOUNT if discount is None else discount
    state = (state or "").upper()
    national_request = state in ("AU", "ALL", "NATIONAL", "")
    if national_request:
        state, home = "", frozenset()
    home = frozenset(home or ())
    matched = _match([c for c in pool if c.fb_id != exclude_fb_id], make_key, model_key)
    if national_request:
        regional = {"factor": 1.0, "raw": None, "groups": 0, "used": False,
                    "bounds": list(FACTOR_BOUNDS), "reason": "national request"}
        tier_weights = {"home": 1.0, "state": 1.0, "interstate": 1.0}
    else:
        regional = regional or compute_regional_factor(pool, home)
        tier_weights = TIER_WEIGHTS
    factor = regional["factor"]

    for window in YEAR_WINDOWS:
        w = _window_selection(matched, year, window, home, state, factor)
        if len(w.selected) >= MIN_COMPS_HIGH or w.home_only:
            break
    selected, tiers = w.selected, w.tiers
    n = len(selected)
    originals = {c.fb_id: c for c in w.in_window}
    used = [originals[c.fb_id] for c in selected]
    ids = [c.fb_id for c in selected]
    label = HOME_ANCHOR

    if national_request:
        scope = f"national {n}"
    elif w.home_only:
        unused = [f"{name} {tiers[t]}" for t, name in (("state", state), ("interstate", "interstate"))
                  if tiers[t]]
        scope = f"{label} {n} (home area only" + (f"; {' and '.join(unused)} not needed)" if unused else ")")
    else:
        bits = [f"{name} {tiers[t]}" for t, name in
                (("home", label), ("state", state), ("interstate", "interstate")) if tiers[t]]
        scope = " + ".join(bits) or "no comparables"
        if tiers["state"] or tiers["interstate"]:
            scope += f" (x{factor:.2f})"

    if n < MIN_COMPS_LOW:
        result = _empty(make_key, model_key, year, year_window=w.window, n=n, ids=ids,
                        tiers=tiers, regional=regional, method=(
            f"{scope}: only {n} usable comparable asking price(s) for {make_key} {model_key} "
            f"{year} within +/-{w.window}y (need {MIN_COMPS_LOW}); no estimate"))
        result["scope"] = scope
        result.pop("sold_proxy")
        return result, used, None

    prices = [c.price for c in selected]
    notes = []
    km_adjusted = False
    if odometer_km is not None and n >= MIN_COMPS_HIGH:
        prices, note = km_adjusted_prices(selected, int(odometer_km))
        km_adjusted = note.startswith("km-adjusted")
        notes.append(note)
    elif odometer_km is not None:
        notes.append(f"km not adjusted (only {n} comparables, need {MIN_COMPS_HIGH})")
    weights = [1.0 if w.home_only else tier_weights[w.tier_by_id[c.fb_id]] for c in selected]
    brisbane = _summary(prices, weights, discount)

    # The national figure: every comparable in the window, equally weighted and
    # unadjusted, which is what this module reported before it had a home area.
    nat_kept, _ = remove_outliers(w.in_window)
    national = None
    if len(nat_kept) >= MIN_COMPS_LOW:
        nat_prices = [c.price for c in nat_kept]
        if odometer_km is not None and len(nat_kept) >= MIN_COMPS_HIGH:
            nat_prices = km_adjusted_prices(nat_kept, int(odometer_km))[0]
        national = _summary(nat_prices, [1.0] * len(nat_prices), discount)

    local_n = tiers["home"] + tiers["state"]
    if n >= MIN_COMPS_HIGH:
        first = w.window == YEAR_WINDOWS[0]
        confidence = "high" if first and (national_request or w.home_only
                                          or local_n >= MIN_COMPS_LOW) else "medium"
    elif w.home_only:
        confidence = "medium" if w.window == YEAR_WINDOWS[0] else "low"
    else:
        confidence = "low"
    method = [f"{scope}: {n} asking prices for {make_key} {model_key} {year} within +/-{w.window}y"]
    if w.window != YEAR_WINDOWS[0]:
        method.append(f"year window widened from +/-{YEAR_WINDOWS[0]}y (fewer than {MIN_COMPS_HIGH})")
    if w.trimmed:
        method.append(f"{w.trimmed} outlier(s) removed (Tukey 1.5xIQR)")
    if not w.home_only and (tiers["state"] or tiers["interstate"]) and not national_request:
        method.append(f"{state} and interstate prices x{factor:.2f} ({regional['reason']}); weights "
                      f"{label} {TIER_WEIGHTS['home']}, {state} {TIER_WEIGHTS['state']}, "
                      f"interstate {TIER_WEIGHTS['interstate']}")
    method += notes
    method.append(f"est. sold = median x (1 - {discount:.0%}), an assumed haggle, not a measured one")

    result = {
        "make": make_key, "model": model_key, "year": year, **brisbane,
        "confidence": confidence, "year_window": w.window, "method": "; ".join(method),
        "comparable_ids": ids, "km_adjusted": km_adjusted, "scope": scope, "tiers": tiers,
        "home_only": w.home_only, "regional_factor": regional,
        "home": {**brisbane, "label": "national" if national_request else label,
                 "home_only": w.home_only},
        "national": national,
    }
    return result, used, None


def sold_proxy(comps: list[Comp], fences: tuple[float, float] | None = None) -> dict:
    """What comparable cars last asked just before they disappeared.

    A listing that was marked sold, or that an item-page re-check found gone,
    and whose price had NOT fallen more than 15% from its peak, is taken to have
    sold near its last asking price. It is a PROXY and a rough one:

    * A listing also vanishes when it is deleted, relisted under a new id,
      expires, or the seller gives up. Some of these were never sales.
    * It is deliberately NOT enough that ``is_active`` is False. The sweep flips
      that on any unclassified listing it has not seen for 14 days
      (``deactivate_stale``), which says nothing about a sale: on the live
      database that was every inactive car, and counting them would have made
      the "sold" figure simply the asking figure for old listings. Only
      confirmed disappearances count (``Comp.gone_confirmed``); the others are
      reported as ``unconfirmed`` so the gap stays visible.
    * The last asking price is still an asking price; a buyer likely paid less.
      The gap between this and the live median is itself an estimate of the
      negotiation discount, once there are enough of them to trust.

    Returns ``{"n", "median", "unconfirmed"}`` (median None when n is 0). Same
    outlier fences as the main estimate, so both cover the same population.
    """
    inside = [c for c in comps if fences is None or fences[0] <= c.price <= fences[1]]
    unconfirmed = sum(1 for c in inside if not c.is_active and not c.gone_confirmed)
    gone = [c for c in inside if c.gone_confirmed]
    if not gone:
        return {"n": 0, "median": None, "unconfirmed": unconfirmed}
    peak: dict[str, float] = {}
    ids = [c.fb_id for c in gone]
    for start in range(0, len(ids), 500):
        rows = (PriceHistory.query
                .filter(PriceHistory.listing_id.in_(ids[start:start + 500])).all())
        for row in rows:
            if row.price_amount is not None:
                peak[row.listing_id] = max(peak.get(row.listing_id, 0.0), row.price_amount)
    final = [c.price for c in gone
             if not (peak.get(c.fb_id, c.price) > 0
                     and (peak.get(c.fb_id, c.price) - c.price) / peak.get(c.fb_id, c.price)
                     > SOLD_PROXY_MAX_DROP)]
    return {"n": len(final), "median": round(statistics.median(final), 2) if final else None,
            "unconfirmed": unconfirmed}


# ── A run's pool cache ────────────────────────────────────────────────────────
# Loading the pool reads and filters every recent listing: seconds each time.
# A report prices dozens of cars in a row, and each pricing used to load it two
# or three times. Inside ``with cached_pool():`` it is loaded once, and again
# only after a comparables search has added listings (invalidate_pool).
_pool_cache: dict | None = None


@contextlib.contextmanager
def cached_pool():
    global _pool_cache
    outer, _pool_cache = _pool_cache, {}
    try:
        yield
    finally:
        _pool_cache = outer


def invalidate_pool() -> None:
    if _pool_cache is not None:
        _pool_cache.clear()


def _pool_bundle():
    """(pool, home places, regional factor), from the run's cache when there is one."""
    if _pool_cache:
        return _pool_cache["pool"], _pool_cache["home"], _pool_cache["regional"]
    pool = load_pool()
    home = home_places()
    regional = regional_factor(pool, home)
    if _pool_cache is not None:
        _pool_cache.update(pool=pool, home=home, regional=regional)
    return pool, home, regional


def estimate_resale(make, model, year, odometer_km=None, *, state="QLD", exclude_fb_id=None) -> dict:
    """Market value of a CLEAN, RUNNING example of this car, from Facebook
    asking prices. Never raises; a failure comes back as confidence "none" with
    the error in ``method``.

    Returns the contract shape::

        make, model, year   normalised echo of the query ("honda", "jazz", 2009)
        n                   comparables used (found, when below the 4 needed)
        median, p25, p75    the BRISBANE-biased asking prices (see below)
        est_sold_median     median x (1 - NEGOTIATION_DISCOUNT)  (an ASSUMPTION)
        confidence          "high" n>=8 and +/-1y; "medium" n>=8 but widened (or
                            home-only n 6-7); "low" otherwise; "none" n<4
        year_window         +/- years actually used (1, then 2, then 3)
        method              one line saying how the figure was made
        comparable_ids      fb_ids used, for transparency

    plus the extras ``sold_proxy`` ({"n", "median", "unconfirmed"}; see :func:`sold_proxy`),
    ``km_adjusted`` when there are enough comparables, and the regional detail:

        home                {"label", "n", "median", "p25", "p75", "est_sold_median",
                            "home_only"}: the same figures as the top level, named
        national            the same keys without label: every comparable in the
                            window, equally weighted, unadjusted (None below 4)
        scope               "Brisbane 3 + QLD 4 + interstate 9 (x0.96)"
        tiers               {"home", "state", "interstate"}: comparables per tier
        regional_factor     {"factor", "raw", "groups", "used", "reason", ...}

    Matching is by normalised make and model (see :func:`norm_model`) and year
    within +/-1, widened to 2 then 3 while fewer than 8 comparables remain. The
    figure is a Brisbane price: with 6 or more comparables in the home area
    (:func:`home_places`) it uses those alone; otherwise it blends home (weight
    1.0), rest-of-``state`` (0.6) and interstate (0.35) comparables, the last two
    first multiplied by the measured regional factor (:func:`compute_regional_factor`).
    ``state`` "AU" asks for the unweighted national figure instead. With
    ``odometer_km`` and 8 or more comparables, prices are restated to that km by
    a Theil-Sen fit (:func:`km_adjusted_prices`); otherwise the km band is reported.
    ``exclude_fb_id`` removes a listing from its own comparables, so pricing a
    car you have found does not count that car.
    """
    try:
        make_key, model_key = normalise_query(make, model)
        try:
            year_i = int(year) if year is not None else None
        except (TypeError, ValueError):
            year_i = None
        if not make_key or not model_key or year_i is None:
            return _empty(make_key, model_key, year_i,
                          method="cannot estimate: make, model and year are all required")
        pool, home, regional = _pool_bundle()
        result, comps, fences = estimate_from_comps(
            pool, make_key, model_key, year_i, odometer_km, state=state,
            exclude_fb_id=exclude_fb_id, home=home, regional=regional)
        if "sold_proxy" not in result:
            result["sold_proxy"] = sold_proxy(comps, fences)
        return result
    except Exception as exc:    # the contract is: never raises
        logger.exception("estimate_resale failed for %r %r %r", make, model, year)
        return _empty(None, None, None, method=f"error: {type(exc).__name__}: {exc}")


# ── Auction sold history (report-only) ────────────────────────────────────────
AUCTION_NOTE = ("auction hammer prices (wholesale, before buyer's premium): not comparable "
                "to private resale and not used in the estimate")


def _is_clean_sale(row) -> bool:
    return not (row.damage or "").strip() and not (row.wovr or "").strip()         and row.driveable is not False


def _sale_block(prices: list[float]) -> dict:
    if not prices:
        return {"n": 0, "median": None, "p25": None, "p75": None, "min": None, "max": None}
    p25, median, p75 = quartiles(prices)
    return {"n": len(prices), "median": round(median), "p25": round(p25), "p75": round(p75),
            "min": round(min(prices)), "max": round(max(prices))}


def auction_sold_rows(make, model, year=None, window: int = 2, limit: int | None = None) -> list:
    """AuctionSale rows of this make/model (and +/- ``window`` years of ``year``),
    newest first. Every outcome except the internal bookkeeping ones. Never
    raises (an unreadable table is no history)."""
    try:
        make_key, model_key = normalise_query(make, model)
        if not make_key or not model_key:
            return []
        year_i = int(year) if year is not None else None
        query = (AuctionSale.query
                 .filter(AuctionSale.make_key == make_key,
                         AuctionSale.outcome.in_(("sold", "passed_in", "withdrawn", "unknown"))))
        if year_i is not None:
            query = query.filter(AuctionSale.year.isnot(None),
                                 AuctionSale.year.between(year_i - window, year_i + window))
        rows = [r for r in query.order_by(AuctionSale.ended_at.desc(), AuctionSale.id.desc()).all()
                if r.model_tokens and model_matches(r.model_tokens.split(), model_key)]
        return rows[:limit] if limit else rows
    except Exception:
        logger.exception("auction_sold_rows failed for %r %r %r", make, model, year)
        return []


def auction_sold_summary(make, model, year=None, window: int = 2) -> dict:
    """What this car has SOLD for at auction (Slattery's public sold prices):
    n / median / p25 / p75, split into clean lots (no damage or write-off text,
    not reported undriveable) and damaged ones, plus how many were passed in.

    REPORT-ONLY. These are wholesale hammer prices for mostly damaged, fleet and
    repo stock, so they are never mixed into the resale comparables or the
    estimate; they are context for a human or a model reading the estimate.
    Never raises."""
    out = {"make": norm_make(make), "model": norm_model(model, make), "year": year,
           "window": window, "n": 0, "passed_in": 0, "clean": _sale_block([]),
           "damaged": _sale_block([]), "note": AUCTION_NOTE}
    rows = auction_sold_rows(make, model, year, window)
    sold = [r for r in rows if r.outcome == "sold" and r.sold_price]
    out["n"] = len(sold)
    out["passed_in"] = sum(1 for r in rows if r.outcome == "passed_in")
    out["clean"] = _sale_block([float(r.sold_price) for r in sold if _is_clean_sale(r)])
    out["damaged"] = _sale_block([float(r.sold_price) for r in sold if not _is_clean_sale(r)])
    return out


def auction_sold_line(summary: dict | None) -> str | None:
    """One line for a prompt, digest or CLI, or None when there is nothing."""
    if not summary or not summary.get("n"):
        return None
    parts = []
    for label, key in (("clean", "clean"), ("damaged", "damaged")):
        b = summary[key]
        if b["n"]:
            parts.append(f"{b['n']} {label}: median ${b['median']:,} (IQR ${b['p25']:,}-${b['p75']:,})")
    if summary.get("passed_in"):
        parts.append(f"{summary['passed_in']} passed in")
    return "; ".join(parts)


def auction_last_bid_summary(make, model, year=None, window: int = 2) -> dict:
    """The last bid seen before close on lots of this car at auction houses that
    show bids but not sale prices (today Grays; see scrapers/auctions/last_bids).
    LOWER BOUNDS, not sales: split into reserve met (it probably sold at or
    above this) and reserve not met / unknown (it may have been passed in).
    Report-only, like :func:`auction_sold_summary`. Never raises."""
    out = {"n": 0, "sources": [], "reserve_met": _sale_block([]),
           "reserve_not_met": _sale_block([])}
    try:
        make_key, model_key = normalise_query(make, model)
        if not make_key or not model_key:
            return out
        query = AuctionSale.query.filter(AuctionSale.make_key == make_key,
                                         AuctionSale.outcome == "last_bid",
                                         AuctionSale.sold_price.isnot(None))
        if year is not None:
            year_i = int(year)
            query = query.filter(AuctionSale.year.isnot(None),
                                 AuctionSale.year.between(year_i - window, year_i + window))
        rows = [r for r in query.all()
                if r.model_tokens and model_matches(r.model_tokens.split(), model_key)]
        met, other = [], []
        for r in rows:
            try:
                reserve = (json.loads(r.raw_json or "{}") or {}).get("reserve")
            except (TypeError, ValueError, AttributeError):
                reserve = None
            (met if reserve == "met" else other).append(float(r.sold_price))
        out.update(n=len(rows), sources=sorted({r.source for r in rows}),
                   reserve_met=_sale_block(met), reserve_not_met=_sale_block(other))
    except Exception:
        logger.exception("auction_last_bid_summary failed for %r %r %r", make, model, year)
    return out


def auction_last_bid_line(summary: dict | None) -> str | None:
    """One line for a prompt or digest, or None when there is nothing."""
    if not summary or not summary.get("n"):
        return None
    parts = []
    for label, key in (("reserve met, so it probably sold at or above", "reserve_met"),
                       ("reserve NOT met, may have been passed in", "reserve_not_met")):
        b = summary[key]
        if b["n"]:
            parts.append(f"{b['n']} {label}: median last bid ${b['median']:,} "
                         f"(range ${b['min']:,}-${b['max']:,})")
    src = "/".join(s.capitalize() for s in summary.get("sources") or []) or "auction"
    return f"{src} last bids seen before close (lower bounds, not sale prices): " + "; ".join(parts)


# ── Comparables on demand ─────────────────────────────────────────────────────
_searches_this_run = 0     # per process; see reset_search_counter()
_sold_searches_this_run = 0


def reset_search_counter() -> None:
    """Zero the per-process search count (tests; long-lived processes)."""
    global _searches_this_run, _sold_searches_this_run
    _searches_this_run = 0
    _sold_searches_this_run = 0


def assert_scrape_lock_held() -> None:
    """Raise unless some process holds the scrape lock.

    Cheap and not airtight: it tries to take the lock itself without waiting,
    and if that SUCCEEDS nobody holds it, which is the mistake being caught.
    If it fails the lock is held, which we take to mean by the caller — it
    cannot tell the caller from another process, so this catches "forgot to
    lock", not "locked the wrong thing". Skipped if filelock is not installed.
    """
    from . import runner
    if not runner._HAVE_FILELOCK:
        return
    probe = runner.FileLock(runner.LOCK_PATH)
    try:
        probe.acquire(timeout=0)
    except runner.Timeout:
        return
    probe.release()
    raise RuntimeError(
        "pricing writes and Facebook searches must run under the scrape lock: "
        "`with FileLock(runner.LOCK_PATH): ...`")


@contextlib.contextmanager
def _page_limit(pages: int):
    """Make scrapers.search fetch exactly ``pages`` pages for the duration.

    ``_scan_term`` reads FB_MAX_PAGES (hard ceiling) and FB_LOOKBACK_PAGES
    (forced page count) from the environment at call time, and stops early
    whenever a page adds nothing new. A comparables search wants the pages
    whether or not they are new — the listings are already in the table, but
    refreshing them is the point — so both are set, then restored.
    """
    keys = ("FB_MAX_PAGES", "FB_LOOKBACK_PAGES")
    saved = {k: os.environ.get(k) for k in keys}
    os.environ["FB_MAX_PAGES"] = os.environ["FB_LOOKBACK_PAGES"] = str(pages)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _last_search(make_key: str, model_key: str, kind: str = "for_sale") -> CompSearch | None:
    kinds = (CompSearch.kind == kind if kind != "for_sale"
             else db.or_(CompSearch.kind.is_(None), CompSearch.kind == "for_sale"))
    return (CompSearch.query.filter_by(make=make_key, model=model_key).filter(kinds)
            .order_by(CompSearch.searched_at.desc()).first())


def _search_term(make, model) -> str:
    make_text, model_text = str(make).strip(), str(model).strip()
    return model_text if model_text.lower().startswith(make_text.lower()) else f"{make_text} {model_text}"


def _search_is_fresh(row: CompSearch | None, now: datetime) -> bool:
    """A search blocks another for COMPS_RESEARCH_DAYS — unless it found nothing,
    in which case one day. An empty result is either a rare car or a Facebook
    request that failed (``_scan_term`` swallows those), and a failure must not
    shut the door for a fortnight."""
    if row is None or row.searched_at is None:
        return False
    window = comps_research_days() if row.found > 0 else 1
    return now - row.searched_at < timedelta(days=window)


def _refresh_flags(since: datetime) -> int:
    """Set ``is_part`` and ``price_is_placeholder`` on listings this search just
    touched. A search result has neither: both are normally rebuilt by the full
    matcher, which is a rebuild of EVERY assignment — far more than a
    comparables search should do, so only the two fields the pool needs are
    set, and only on the listings seen since ``since``."""
    from .matcher import build_part_index, is_placeholder_price, part_match
    part_index = build_part_index()
    touched = Listing.query.filter(Listing.source == SOURCE_FACEBOOK,
                                   Listing.last_seen_at >= since).all()
    for item in touched:
        item.is_part = bool(part_index) and part_match(item.title or "", part_index) is not None
        item.price_is_placeholder = is_placeholder_price(item.price_amount)
    db.session.commit()
    return len(touched)


def _local_comps(make, model, make_key, model_key, year, state, now) -> tuple[int, int]:
    """(home + rest-of-state comparables, home-area comparables) for a make/model:
    the estimate's own tier counts for ``year``, else every year of the model."""
    if year is not None:
        tiers = estimate_resale(make, model, year, state=state).get("tiers") or {}
        return tiers.get("home", 0) + tiers.get("state", 0), tiers.get("home", 0)
    home, st = home_places(), (state or "").upper()
    tiers = [tier_of(c, home, st) for c in _match(_pool_bundle()[0], make_key, model_key)]
    return tiers.count("home") + tiers.count("state"), tiers.count("home")


def _enough_local(home_n: int, local_n: int) -> bool:
    return home_n >= HOME_MIN_COMPS or local_n >= MIN_COMPS_HIGH


def ensure_comps(make, model, year=None, *, state="QLD", max_pages: int | None = None,
                 max_searches: int | None = None, now: datetime | None = None) -> dict:
    """Make sure there are enough clean comparables for this make and model,
    searching Facebook once if there are not. **Call with the scrape lock held.**

    Does nothing (and says why in ``reason``) when:

    * there are already enough LOCAL comparables ("enough"): 6 in the home area,
      or 8 in the home area and the rest of the state together. Interstate cars
      don't count: the search is for Brisbane's market, and a plentiful national
      pool must not stop it. With ``year`` these are the estimate's own tier
      counts, without it every year of the model;
    * this make/model was searched within COMPS_RESEARCH_DAYS ("recent"), or
      within a day if that search found nothing;
    * this process has already made COMPS_MAX_SEARCHES_PER_RUN searches ("cap").

    Otherwise it searches around the Brisbane anchor at COMPS_RADIUS_KM for
    "<make> <model>" in Facebook's vehicles category, COMPS_MAX_PAGES pages,
    through ``scrapers.search._scan_term`` so results are upserted as ordinary
    Listings. Search results already carry the category id, price, and year and
    km from the title and subtitle, which is everything the pool reads, so NOTHING
    IS ENRICHED (that is one request per listing). Make and model are read from
    the title. Only the part and placeholder flags are then set, on the listings
    this search touched. The search is recorded in ``CompSearch`` either way, so
    the rule is "is there a recent row?", which stays right however long the
    server has been off.

    While Facebook search is blocked for the account (health.search_throttled)
    the search runs logged out: first page only (scrapers.public_search).
    Sold listings are a separate search: :func:`ensure_sold_comps`.
    """
    global _searches_this_run
    assert_scrape_lock_held()
    now = now or utcnow()
    make_key, model_key = normalise_query(make, model)
    if not make_key or not model_key:
        return {"searched": False, "reason": "make and model are required"}

    have, home_have = _local_comps(make, model, make_key, model_key, year, state, now)
    if _enough_local(home_have, have):
        return {"searched": False, "reason": "enough", "n_before": have}

    last = _last_search(make_key, model_key)
    if _search_is_fresh(last, now):
        return {"searched": False, "reason": "recent", "n_before": have,
                "last_searched_at": last.searched_at.isoformat(timespec="seconds")}

    cap = comps_max_searches_per_run() if max_searches is None else max_searches
    if _searches_this_run >= cap:
        return {"searched": False, "reason": "cap", "n_before": have}

    anchor = SearchLocation.query.filter_by(name="Brisbane").first()
    if anchor is None:
        return {"searched": False, "reason": "no Brisbane search location", "n_before": have}

    make_text, model_text = str(make).strip(), str(model).strip()
    term = model_text if model_text.lower().startswith(make_text.lower()) else f"{make_text} {model_text}"
    pages = comps_max_pages() if max_pages is None else max_pages

    from .scrapers import search as fb_search
    requests = 0
    real_search = fb_search.gql_search

    def counting_search(*args, **kwargs):
        nonlocal requests
        requests += 1
        return real_search(*args, **kwargs)

    _searches_this_run += 1       # counted before the attempt: a failure still costs a request
    started = utcnow()
    fb_search.gql_search = counting_search
    try:
        with _page_limit(pages):
            seen, new = fb_search._scan_term(
                term, anchor, radius_km=COMPS_RADIUS_KM, label=f"comps/{term}",
                category_ids=None, public=comps_public())
    except Exception as exc:
        db.session.rollback()
        logger.exception("Comparables search failed for %r", term)
        return {"searched": True, "error": f"{type(exc).__name__}: {exc}",
                "requests": requests, "n_before": have}
    finally:
        fb_search.gql_search = real_search

    _refresh_flags(started)
    db.session.add(CompSearch(make=make_key, model=model_key, term=term, searched_at=now,
                              found=seen, new=new, requests=requests))
    db.session.commit()
    if new:
        invalidate_pool()
    after = _local_comps(make, model, make_key, model_key, year, state, now)[0]
    logger.info("Comparables for %r: %d seen, %d new, %d request(s); n %d -> %d",
                term, seen, new, requests, have, after)
    return {"searched": True, "term": term, "seen": seen, "new": new, "requests": requests,
            "n_before": have, "n_after": after}


def ensure_sold_comps(make, model, *, now: datetime | None = None) -> dict:
    """Search Facebook's SOLD listings for this make and model around Brisbane,
    unless that was done within COMPS_SOLD_DAYS (a day, if it found nothing).
    **Call with the scrape lock held.**

    Sold listings come back with their last asking price and are stored sold
    and inactive, which makes them gone-confirmed comparables for
    :func:`sold_proxy`: what cars like this actually went for, rather than what
    is still unsold. Unlike :func:`ensure_comps` this does not wait until the
    for-sale pool is thin: a common car (the ones the for-sale search never
    needs) is exactly where sold prices are most plentiful. Capped at
    COMPS_SOLD_MAX_PER_RUN per process, COMPS_SOLD_PAGES pages each; recorded in
    ``CompSearch`` with ``kind="sold"``. Logged out while the account's search
    is blocked.
    """
    global _sold_searches_this_run
    assert_scrape_lock_held()
    now = now or utcnow()
    make_key, model_key = normalise_query(make, model)
    if not make_key or not model_key:
        return {"searched": False, "reason": "make and model are required"}
    last = _last_search(make_key, model_key, kind="sold")
    if last is not None and last.searched_at is not None:
        window = comps_sold_days() if last.found > 0 else 1
        if now - last.searched_at < timedelta(days=window):
            return {"searched": False, "reason": "recent"}
    if _sold_searches_this_run >= comps_sold_max_per_run():
        return {"searched": False, "reason": "cap"}
    anchor = SearchLocation.query.filter_by(name="Brisbane").first()
    if anchor is None:
        return {"searched": False, "reason": "no Brisbane search location"}

    term = _search_term(make, model)
    from .scrapers import search as fb_search
    _sold_searches_this_run += 1
    before = fb_search._requests
    try:
        seen, new = fb_search._scan_term(term, anchor, radius_km=COMPS_RADIUS_KM,
                                         label=f"comps-sold/{term}", category_ids=None,
                                         sold=True, pages=comps_sold_pages(),
                                         public=comps_public())
    except Exception as exc:
        db.session.rollback()
        logger.exception("Sold comparables search failed for %r", term)
        return {"searched": True, "error": f"{type(exc).__name__}: {exc}"}
    requests = fb_search._requests - before
    db.session.add(CompSearch(make=make_key, model=model_key, term=term, searched_at=now,
                              found=seen, new=new, requests=requests, kind="sold"))
    db.session.commit()
    if new:
        invalidate_pool()
    logger.info("Sold comparables for %r: %d sold listing(s), %d new", term, seen, new)
    return {"searched": True, "term": term, "seen": seen, "new": new, "requests": requests}


# ── History ───────────────────────────────────────────────────────────────────
def take_snapshot(min_n: int = MIN_COMPS_LOW, now: datetime | None = None) -> dict:
    """Write today's statistics for every make/model/year with enough comparables.

    One row per (make, model, year, state) where ``state`` is each state seen
    and "AU" for the whole country, each from the Part 1 pool with Tukey
    outliers removed, and written only if at least ``min_n`` comparables
    remain. Running it twice in a day updates that day's rows rather than
    adding to them. History accumulates even after the listings vanish — which
    is the point: a snapshot is the only record of what the market looked like.

    The model is the first word of the title's model tokens (see
    :func:`canonical_model_key`), so "corolla ascent" and "corolla" are one
    model here; a trend by trim would need its own key. Years are exact, not
    windowed. **Call with the scrape lock held.**
    """
    assert_scrape_lock_held()
    now = now or utcnow()
    period = now.strftime("%Y-%m-%d")
    pool = load_pool(now)

    groups: dict[tuple, list[Comp]] = defaultdict(list)
    for c in pool:
        model_key = canonical_model_key(c.model_tokens)
        if model_key:
            groups[(c.make, model_key, c.year, "AU")].append(c)
            if c.state:
                groups[(c.make, model_key, c.year, c.state.upper())].append(c)

    existing = {(r.source, r.make, r.model, r.year, r.state): r
                for r in PriceSnapshot.query.filter_by(period=period, source=SOURCE).all()}
    written = updated = 0
    for (make, model_key, year, state), comps in groups.items():
        kept, _ = remove_outliers(comps)
        if len(kept) < min_n:
            continue
        p25, median, p75 = quartiles([c.price for c in kept])
        row = existing.get((SOURCE, make, model_key, year, state))
        if row is None:
            db.session.add(PriceSnapshot(
                source=SOURCE, make=make, model=model_key, year=year, period=period,
                n=len(kept), median=round(median, 2), p25=round(p25, 2), p75=round(p75, 2),
                state=state))
            written += 1
        else:
            row.n, row.median, row.p25, row.p75 = (
                len(kept), round(median, 2), round(p25, 2), round(p75, 2))
            updated += 1
    db.session.commit()
    logger.info("Price snapshot %s: %d written, %d updated, %d groups", period, written,
                updated, len(groups))
    return {"period": period, "pool": len(pool), "groups": len(groups),
            "written": written, "updated": updated}


def price_history(make, model, year=None, *, state=None) -> list[dict]:
    """The stored snapshots for a make/model, oldest first, for a trend line.

    ``year`` limits to one model year; without it every year is returned (each
    row says which), since one line per year is how a trend should be drawn.
    ``state`` limits to a state code or "AU"; without it every state is
    returned. The model is reduced to the same first-word key snapshots use, so
    "Corolla Ascent" finds the Corolla series. Returns [] if nothing matches or
    on any error.
    """
    try:
        make_key = norm_make(make)
        key = canonical_model_key(model_tokens(model, make_key)) if make_key else None
        if not make_key or not key:
            return []
        query = PriceSnapshot.query.filter_by(source=SOURCE, make=make_key, model=key)
        if year is not None:
            query = query.filter_by(year=int(year))
        if state:
            query = query.filter_by(state=str(state).upper())
        rows = query.order_by(PriceSnapshot.period, PriceSnapshot.year, PriceSnapshot.state).all()
        return [{"source": r.source, "make": r.make, "model": r.model, "year": r.year,
                 "period": r.period, "state": r.state, "n": r.n, "median": r.median,
                 "p25": r.p25, "p75": r.p75} for r in rows]
    except Exception:
        logger.exception("price_history failed for %r %r", make, model)
        return []
