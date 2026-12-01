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
import os
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.orm import defer

from .db_instance import db
from .logging_setup import logger
from .models import (VEHICLE_CATEGORY_ID, CompSearch, Listing, PriceHistory,
                     PriceSnapshot, SearchLocation, utcnow)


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
MIN_STATE_COMPS = 4            # fewer than this in the requested state -> national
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


def comps_max_searches_per_run() -> int:
    """Searches one process may make, however many cars it prices."""
    return _env_int("COMPS_MAX_SEARCHES_PER_RUN", 5)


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
        listings = Listing.query.options(
            defer(Listing.raw_search_json), defer(Listing.raw_detail_json)).all()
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
            listing.is_active is False and listing.last_checked_at is not None))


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
                    .filter(Listing.fb_category_id == VEHICLE_CATEGORY_ID,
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


# ── The estimate ──────────────────────────────────────────────────────────────
def _empty(make, model, year, *, method: str, year_window: int = YEAR_WINDOWS[-1],
           n: int = 0, ids: list[str] | None = None) -> dict:
    return {"make": make, "model": model, "year": year, "n": n, "median": None,
            "p25": None, "p75": None, "est_sold_median": None, "confidence": "none",
            "year_window": year_window, "method": method, "comparable_ids": ids or [],
            "sold_proxy": {"n": 0, "median": None, "unconfirmed": 0}}


def _match(pool: list[Comp], make_key: str, model_key: str) -> list[Comp]:
    return [c for c in pool if c.make == make_key and model_matches(c.model_tokens, model_key)]


def _select(matched: list[Comp], year: int, state: str, window: int):
    """The comparables for one year window: the requested state if it has at
    least MIN_STATE_COMPS, else everywhere. Returns (comps, scope_label)."""
    in_window = [c for c in matched if abs(c.year - year) <= window]
    local = [c for c in in_window if (c.state or "").upper() == state]
    if state and len(local) >= MIN_STATE_COMPS:
        return local, state
    if not state:
        return in_window, "national"
    return in_window, f"national ({state} had {len(local)}, need {MIN_STATE_COMPS})"


def estimate_from_comps(pool: list[Comp], make_key: str, model_key: str, year: int,
                        odometer_km: int | None = None, *, state: str = "QLD",
                        exclude_fb_id: str | None = None,
                        discount: float | None = None) -> tuple[dict, list[Comp], tuple | None]:
    """The estimate, as a pure function of an already-built pool.

    Returns (result, comps_in_window_before_outlier_removal, fences) — the last
    two let the caller compute the sold proxy over exactly the same set. The
    result has no ``sold_proxy`` yet.
    """
    discount = NEGOTIATION_DISCOUNT if discount is None else discount
    state = (state or "").upper()
    if state in ("AU", "ALL", "NATIONAL"):
        state = ""
    matched = _match([c for c in pool if c.fb_id != exclude_fb_id], make_key, model_key)

    chosen = None
    for window in YEAR_WINDOWS:
        comps, scope = _select(matched, year, state, window)
        kept, fences = remove_outliers(comps)
        chosen = (window, comps, scope, kept, fences)
        if len(kept) >= MIN_COMPS_HIGH:
            break
    window, comps, scope, kept, fences = chosen
    n = len(kept)
    ids = [c.fb_id for c in kept]
    base = {"make": make_key, "model": model_key, "year": year}

    if n < MIN_COMPS_LOW:
        result = _empty(make_key, model_key, year, year_window=window, n=n, ids=ids, method=(
            f"{scope}: only {n} usable comparable asking price(s) for {make_key} {model_key} "
            f"{year} within +/-{window}y (need {MIN_COMPS_LOW}); no estimate"))
        result.pop("sold_proxy")
        return result, comps, fences

    prices = [c.price for c in kept]
    notes = []
    km_adjusted = False
    if odometer_km is not None and n >= MIN_COMPS_HIGH:
        prices, note = km_adjusted_prices(kept, int(odometer_km))
        km_adjusted = note.startswith("km-adjusted")
        notes.append(note)
    elif odometer_km is not None:
        notes.append(f"km not adjusted (only {n} comparables, need {MIN_COMPS_HIGH})")
    p25, median, p75 = quartiles(prices)

    confidence = ("medium" if window != YEAR_WINDOWS[0] else "high") if n >= MIN_COMPS_HIGH else "low"
    method = [f"{scope}: {n} asking prices for {make_key} {model_key} {year} within +/-{window}y"]
    if window != YEAR_WINDOWS[0]:
        method.append(f"year window widened from +/-{YEAR_WINDOWS[0]}y (fewer than {MIN_COMPS_HIGH})")
    if len(comps) != n:
        method.append(f"{len(comps) - n} outlier(s) removed (Tukey 1.5xIQR)")
    method += notes
    method.append(f"est. sold = median x (1 - {discount:.0%}), an assumed haggle, not a measured one")

    result = {
        **base, "n": n, "median": round(median, 2), "p25": round(p25, 2), "p75": round(p75, 2),
        "est_sold_median": round(median * (1 - discount), 2), "confidence": confidence,
        "year_window": window, "method": "; ".join(method), "comparable_ids": ids,
        "km_adjusted": km_adjusted,
    }
    return result, comps, fences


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


def estimate_resale(make, model, year, odometer_km=None, *, state="QLD", exclude_fb_id=None) -> dict:
    """Market value of a CLEAN, RUNNING example of this car, from Facebook
    asking prices. Never raises; a failure comes back as confidence "none" with
    the error in ``method``.

    Returns the contract shape::

        make, model, year   normalised echo of the query ("honda", "jazz", 2009)
        n                   comparables used (found, when below the 4 needed)
        median, p25, p75    asking prices after Tukey outlier removal
        est_sold_median     median x (1 - NEGOTIATION_DISCOUNT)  (an ASSUMPTION)
        confidence          "high" n>=8 and +/-1y; "medium" n>=8 but widened;
                            "low" n 4-7; "none" n<4 (prices are None)
        year_window         +/- years actually used (1, then 2, then 3)
        method              one line saying how the figure was made
        comparable_ids      fb_ids used, for transparency

    plus the extras ``sold_proxy`` ({"n", "median", "unconfirmed"}; see :func:`sold_proxy`) and,
    when there are enough comparables, ``km_adjusted``.

    Matching is by normalised make and model (see :func:`norm_model`) and year
    within +/-1, widened to 2 then 3 while fewer than 8 comparables remain. The
    requested ``state`` is preferred when it has at least 4 comparables,
    otherwise national data is used and ``method`` says so. With ``odometer_km``
    and 8 or more comparables, prices are restated to that km by a Theil-Sen fit
    (:func:`km_adjusted_prices`); otherwise the km band is reported.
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
        pool = load_pool()
        result, comps, fences = estimate_from_comps(
            pool, make_key, model_key, year_i, odometer_km, state=state,
            exclude_fb_id=exclude_fb_id)
        if "sold_proxy" not in result:
            result["sold_proxy"] = sold_proxy(comps, fences)
        return result
    except Exception as exc:    # the contract is: never raises
        logger.exception("estimate_resale failed for %r %r %r", make, model, year)
        return _empty(None, None, None, method=f"error: {type(exc).__name__}: {exc}")


# ── Comparables on demand ─────────────────────────────────────────────────────
_searches_this_run = 0     # per process; see reset_search_counter()


def reset_search_counter() -> None:
    """Zero the per-process search count (tests; long-lived processes)."""
    global _searches_this_run
    _searches_this_run = 0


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


def _last_search(make_key: str, model_key: str) -> CompSearch | None:
    return (CompSearch.query.filter_by(make=make_key, model=model_key)
            .order_by(CompSearch.searched_at.desc()).first())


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
    touched = Listing.query.filter(Listing.last_seen_at >= since).all()
    for item in touched:
        item.is_part = bool(part_index) and part_match(item.title or "", part_index) is not None
        item.price_is_placeholder = is_placeholder_price(item.price_amount)
    db.session.commit()
    return len(touched)


def ensure_comps(make, model, year=None, *, state="QLD", max_pages: int | None = None,
                 max_searches: int | None = None, now: datetime | None = None) -> dict:
    """Make sure there are enough clean comparables for this make and model,
    searching Facebook once if there are not. **Call with the scrape lock held.**

    Does nothing (and says why in ``reason``) when:

    * the estimate already has 8 or more comparables ("enough"); with ``year``
      this is the estimate's own count, without it every year of the model;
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
    """
    global _searches_this_run
    assert_scrape_lock_held()
    now = now or utcnow()
    make_key, model_key = normalise_query(make, model)
    if not make_key or not model_key:
        return {"searched": False, "reason": "make and model are required"}

    if year is not None:
        have = estimate_resale(make, model, year, state=state)["n"]
    else:
        have = len(_match(load_pool(now), make_key, model_key))
    if have >= MIN_COMPS_HIGH:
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
                category_ids=None)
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
    after = (estimate_resale(make, model, year, state=state)["n"] if year is not None
             else len(_match(load_pool(now), make_key, model_key)))
    logger.info("Comparables for %r: %d seen, %d new, %d request(s); n %d -> %d",
                term, seen, new, requests, have, after)
    return {"searched": True, "term": term, "seen": seen, "new": new, "requests": requests,
            "n_before": have, "n_after": after}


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
