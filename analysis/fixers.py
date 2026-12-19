"""The fixer prospect report: new Brisbane cars worth buying, repairing and selling.

The owner is a handy home mechanic who buys cheap damaged or non-running cars,
fixes them and resells. The "Fixer Cars" category finds candidates; this report
decides which are worth a look, and says why.

Same split as the MX-5 report (analysis/mx5_parts.py): code does everything
deterministic, the Claude CLI is called once per listing for the judgement that
needs eyes and a mechanic's knowledge, and the verdict that drives the email
(``is_match``) and the ranking (``score``) are computed here from the structured
answer, never taken from the model.

One thing is deliberately NOT left to the model: what the car is worth once
fixed. A model's idea of a price is a guess; the pricing module holds real
comparable listings, so resale comes from those and the model is told to anchor
on them. With no comparables it is told to say so and give a wide range.

Driven by "what hasn't been processed yet": a missing ListingAnalysis row or an
error row under its retry limit. The server isn't always on, so nothing here
depends on the time since the last run. FIXER_MAX_PER_RUN caps CLI calls, since
each spends the owner's weekly usage.
"""
from __future__ import annotations

import html as _html
import json
import contextlib
import os
import re
from datetime import datetime, timedelta

from .. import pacing
from ..db_instance import db
from ..logging_setup import logger
from ..matcher import is_placeholder_price
from ..models import (SOURCE_FACEBOOK, VEHICLE_CATEGORY_ID, Listing, ListingAnalysis,
                      PriceHistory, SearchCategory, is_token_auction_price, utcnow)
from ..notify import mailer, photos
from ..scrapers import detail
from . import claude_cli, claude_pause, fixer_rules, galleries
from .mx5_parts import brisbane_time

KIND = "fixer"
# Auction lots get their own kind, so their retries, scores and emails never mix
# with Facebook's (a lot has no asking price; its verdict is a maximum bid).
AUCTION_KIND = "fixer_auction"
# Skylines and MX-5s at any auction house, nationwide: listed in the email for
# the owner to see, no CLI call. Rows exist only to email each lot once.
WATCH_KIND = "fixer_watch"
WATCH_RE = re.compile(r"\b(skyline|mx-?5|miata|eunos)\b", re.I)
# Skylines after 2005 are the V36/V37 sedans and coupes (Infiniti G35/G37 under
# another badge), not what the owner is watching for. Unknown years are kept.
WATCH_SKYLINE_MAX_YEAR = 2005
STATUTORY_RE = re.compile(r"\bstatutory\b", re.I)
# Damage that makes a lot SALVAGE: Pickles' damage types, and the wording of a
# real accident, flood, fire or theft. NOT the condition notes Grays and
# Slattery put in the same field ("scratches and dents visible", "warning light
# on dash", "no keys"): a clean car with a scuff is still a clean car.
SALVAGE_DAMAGE_RE = re.compile(
    r"\b(impact|collision|accident|malicious|vandal\w*|hail|fire|burnt|flood\w*|water|"
    r"theft|stolen|airbags?|structural|damage to)\b", re.I)
# A lot ending sooner than this after the run is no use in an email.
AUCTION_MIN_LEAD = timedelta(hours=2)
DEFAULT_OVERFLOW_MODEL = "claude-sonnet-5-5"
CATEGORY_NAME = "Fixer Cars"
STATE = "QLD"
MIN_PRICE = 300
MIN_YEAR = 1985
FRESH_DAYS = 14
STILL_AVAILABLE_SHOWN = 15          # rows in the "still available" section

# Makes that are cars. A whitelist because Marketplace's vehicle category also
# holds motorbikes, boats, caravans and ride-on mowers.
CAR_MAKES = {
    "toyota", "holden", "ford", "mazda", "hyundai", "nissan", "mitsubishi", "subaru",
    "honda", "kia", "volkswagen", "vw", "bmw", "mercedes-benz", "mercedes", "audi",
    "suzuki", "peugeot", "renault", "jeep", "land rover", "volvo", "daewoo", "daihatsu",
    "proton", "skoda", "lexus", "chrysler", "dodge", "great wall", "ssangyong", "mg",
    "alfa romeo", "fiat", "citroen", "isuzu", "saab", "mini", "opel", "infiniti",
    "genesis", "haval", "chery",
}
_MAKE_RE = re.compile(r"\b(" + "|".join(re.escape(m) for m in sorted(CAR_MAKES, key=len, reverse=True)) + r")\b", re.I)

NOT_A_CAR_RE = re.compile(
    r"\b(pit ?bike|dirt ?bike|motorbike|motorcycle|scooter|moped|quad|atv|jet ?ski|boat|"
    r"dinghy|tinnie|outboard|caravan|camper|trailer|mower|tractor|forklift|\d{2,3} ?cc|"
    r"two stroke|2 stroke)\b", re.I)
WRECKING_RE = re.compile(
    r"\b(wrecking|wreckers|dismantl|parts only|parting out|for parts|stripping|all parts|"
    r"parts available|selling for parts)\b", re.I)

VERDICTS = ["strong_buy", "consider", "pass"]
DIFFICULTY = ["diy", "needs_tools", "workshop"]
RISK = ["low", "medium", "high"]
CONFIDENCE = ["high", "medium", "low"]
DUMMY_PRICE = ["genuine", "unsure", "dummy"]
REPAIR_BASIS = ["stated", "photo", "likely", "routine"]

_NUM = {"type": "number"}
_STR = {"type": "string"}
SCHEMA = {
    "type": "object",
    "properties": {
        "fault_summary": _STR,
        "repairs": {"type": "array", "items": {
            "type": "object",
            "properties": {"item": _STR,
                           "basis": {"type": "string", "enum": REPAIR_BASIS},
                           "evidence": _STR, "priced_as": _STR,
                           "parts_cost_low": _NUM, "parts_cost_high": _NUM,
                           "difficulty": {"type": "string", "enum": DIFFICULTY}},
            "required": ["item", "basis", "evidence", "priced_as", "parts_cost_low",
                         "parts_cost_high", "difficulty"],
            "additionalProperties": False}},
        "repair_cost_low": _NUM, "repair_cost_high": _NUM,
        "resale_low": _NUM, "resale_high": _NUM,
        "resale_basis": {"type": "string", "enum": ["comparables", "model_estimate"]},
        "margin_low": _NUM, "margin_high": _NUM,
        "hidden_damage_risk": {"type": "string", "enum": RISK},
        "trust_flags": {"type": "array", "items": _STR},
        "red_flags": {"type": "array", "items": _STR},
        "verdict": {"type": "string", "enum": VERDICTS},
        "summary": _STR,
        "confidence": {"type": "string", "enum": CONFIDENCE},
        "job_type": {"type": "string", "enum": fixer_rules.JOB_TYPES},
        "job_count": _NUM, "work_hours_low": _NUM, "work_hours_high": _NUM,
    },
    "required": ["fault_summary", "repairs", "repair_cost_low", "repair_cost_high",
                 "resale_low", "resale_high", "resale_basis", "margin_low", "margin_high",
                 "hidden_damage_risk", "trust_flags", "red_flags", "verdict", "summary",
                 "confidence", "job_type", "job_count", "work_hours_low", "work_hours_high"],
    "additionalProperties": False,
}
# A Facebook car has an asking price that may not be real; an auction lot has none.
FB_SCHEMA = {
    **SCHEMA,
    "properties": {**SCHEMA["properties"],
                   "dummy_price": {"type": "string", "enum": DUMMY_PRICE},
                   "dummy_price_reason": _STR},
    "required": [*SCHEMA["required"], "dummy_price", "dummy_price_reason"],
}


# ── Knobs (read at call time) ─────────────────────────────────────────────────
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def max_price() -> int:
    return _env_int("FIXER_MAX_PRICE", 6000)


def min_score() -> float:
    """Prospects scoring below this are never emailed: Marketplace cars and
    auction lots alike (Skylines and MX-5s in the watch list are not scored)."""
    try:
        return float(os.environ.get("FIXER_MIN_SCORE", 55))
    except (TypeError, ValueError):
        return 55.0


def max_per_run() -> int:
    """CLI analyses per run. Every one spends the owner's weekly usage."""
    return _env_int("FIXER_MAX_PER_RUN", 30)


def max_photos() -> int:
    return _env_int("FIXER_MAX_PHOTOS", 10)


def recheck_max() -> int:
    """Shortlisted listings re-fetched per run to confirm they're still for sale."""
    return _env_int("FIXER_RECHECK_MAX", 20)


def auction_max_per_run() -> int:
    """Auction lots analysed per run on the primary model."""
    return max(0, _env_int("FIXER_AUCTION_MAX_PER_RUN", 10))


def overflow_model() -> str:
    """The cheaper model used once the primary caps are spent and candidates are
    still waiting, so a backlog is worked through instead of left behind."""
    return os.environ.get("FIXER_OVERFLOW_MODEL") or DEFAULT_OVERFLOW_MODEL


def overflow_max_per_run() -> int:
    """Extra Facebook prospects per run on :func:`overflow_model` (0 disables)."""
    return max(0, _env_int("FIXER_OVERFLOW_MAX_PER_RUN", 30))


def auction_overflow_max_per_run() -> int:
    """Extra auction lots per run on :func:`overflow_model` (0 disables)."""
    return max(0, _env_int("FIXER_AUCTION_OVERFLOW_MAX_PER_RUN", 20))


def model_for(done: int, primary_cap: int) -> str:
    """The primary model for the first ``primary_cap`` analyses, then overflow."""
    return claude_cli.analysis_model() if done < primary_cap else overflow_model()


def buyer_premium() -> float:
    """Buyer's premium and fees as a fraction of the hammer price. Houses differ
    (and add flat fees), so this is a rough allowance; AUCTION_BUYER_PREMIUM_PCT."""
    try:
        return max(0.0, float(os.environ.get("AUCTION_BUYER_PREMIUM_PCT", 0.12)))
    except (TypeError, ValueError):
        return 0.12


def target_profit() -> int:
    """The profit the suggested maximum bid leaves, at the expected figures."""
    return _env_int("FIXER_AUCTION_TARGET_PROFIT", 1500)


def auction_max_known_price() -> int:
    """The most the owner will pay for a lot. One whose public bid is already
    above this is not a fixer, nor one whose suggested max bid is (other bidders
    doing the same sums will take it past it). Skylines are exempt."""
    return _env_int("FIXER_AUCTION_MAX_PRICE", 10000)


def auction_max_resale() -> int:
    """A lot worth more than this once fixed is not a fixer buy (it hammers out
    of reach): by Marketplace comparables before analysis (lots with none still
    count), and by the model's own resale figure after it. Skylines and salvage
    lots are exempt (see :func:`resale_cap_exempt`)."""
    return _env_int("FIXER_AUCTION_MAX_RESALE", 10000)


def run_interval() -> timedelta:
    """The longest gap between fixer reports (the timer: 00:30, 07:30, 12:30,
    18:30, so 7 hours)."""
    return timedelta(hours=max(1, _env_int("FIXER_RUN_INTERVAL_HOURS", 7)))


def auction_overflow_hard_max() -> int:
    """However many lots are about to close, never more than this many overflow
    calls in one run: a safety valve on the usage allowance."""
    return max(0, _env_int("FIXER_AUCTION_OVERFLOW_HARD_MAX", 60))


# ── Deterministic filters ─────────────────────────────────────────────────────
def listing_text(listing: Listing) -> str:
    return f"{listing.title or ''}\n{listing.description or ''}"


def make_of(listing: Listing) -> str | None:
    """The car make: Facebook's attribute when the page has been fetched, else
    a whitelisted make named in the title. None when neither says."""
    if listing.make and listing.make.strip().lower() in CAR_MAKES:
        return listing.make.strip()
    if listing.make:                       # an attribute that isn't a car make
        return None
    found = _MAKE_RE.search(listing.title or "")
    return found.group(1) if found else None


def is_prospect_shape(listing: Listing) -> bool:
    """Is this a whole car of a kind worth analysing? Applies the rules from a
    manual pass that worked: a car make, no bike/boat/caravan words, no wrecker
    or parts-ad words, and a year of 1985 or later (an unknown year fails: with
    no year there are no comparables and no sensible resale)."""
    if listing.year is None or listing.year < MIN_YEAR:
        return False
    if make_of(listing) is None:
        return False
    text = listing_text(listing)
    return not (NOT_A_CAR_RE.search(text) or WRECKING_RE.search(text)
                or fixer_rules.is_motorbike(listing))


def has_fake_price(listing: Listing) -> bool:
    """A Facebook price typed to mean "make an offer" ($1,234, $1,111, $1,243):
    not what the car costs, so no margin or score built on it means anything.
    The number is checked as well as the flag, which only the matcher rebuilds."""
    return bool(listing.price_is_placeholder) or is_placeholder_price(listing.price_amount)


def pre_score(listing: Listing, now=None) -> float:
    """Cheap ranking to choose which candidates earn a CLI call (0-100).

    Favours what makes a listing analysable and trustworthy, and a lower price:

    * description present:  +10 if at least 30 chars, +25 if at least 150
    * photos:               +15 if the gallery has 3 or more
    * established seller:   +20 if the account is over 2 years old
    * price:                up to +40, linearly higher the further under the cap
                            (a $300 car scores 40, one at the cap scores 0)

    Unenriched listings have no description, gallery or seller, so they rank on
    price alone until the detail job fills those in.
    """
    now = now or utcnow()
    score = 0.0
    n = len(listing.description or "")
    score += 25 if n >= 150 else 10 if n >= 30 else 0
    if len(listing.photos) >= 3:
        score += 15
    if listing.seller_join_time and (now - listing.seller_join_time).days > 730:
        score += 20
    cap = max_price()
    if listing.price_amount is not None and cap > MIN_PRICE:
        score += 40 * max(0.0, min(1.0, (cap - listing.price_amount) / (cap - MIN_PRICE)))
    return score


def is_dummy_price(data: dict) -> bool:
    """The model is confident the asking price is not real. "unsure" is not
    enough: a car is better shown than lost."""
    return isinstance(data, dict) and data.get("dummy_price") == "dummy"


def price_since_changed(row: ListingAnalysis | None, listing: Listing) -> bool:
    """A car dropped for a dummy price that now shows a different one: the
    judgement was about the old number, so look again."""
    if row is None or row.status != "ok" or not is_dummy_price(row.result):
        return False
    judged = (row.result.get("_computed") or {}).get("price")
    return judged is not None and judged != listing.price_amount


def needs_analysis(row: ListingAnalysis | None) -> bool:
    if row is None:
        return True
    return row.status == "error" and (row.attempts or 0) < ListingAnalysis.MAX_ATTEMPTS


def _fixer_category() -> SearchCategory | None:
    return SearchCategory.query.filter(
        db.func.lower(SearchCategory.name) == CATEGORY_NAME.lower()).first()


def find_candidates() -> list[Listing]:
    """Every unanalysed prospect, NEWEST first (when Facebook says it was
    posted, else when we first saw it), so a car listed since the last run is
    judged before it can sell while a backlog waits; pre-score breaks ties.
    Callers apply the cap."""
    cat = _fixer_category()
    if cat is None:
        return []
    cutoff = utcnow() - timedelta(days=FRESH_DAYS)
    rows = (Listing.query
            .filter(Listing.is_active.is_(True), Listing.is_sold.is_(False),
                    # Facebook only, for now: an auction lot's price is a
                    # current bid, not something you can buy it for.
                    Listing.source == SOURCE_FACEBOOK,
                    Listing.fb_category_id == VEHICLE_CATEGORY_ID,
                    Listing.location_state == STATE,
                    Listing.price_is_placeholder.is_(False),
                    Listing.price_amount.between(MIN_PRICE, max_price()),
                    Listing.is_part.is_(False),
                    Listing.last_seen_at >= cutoff,
                    db.or_(Listing.categories.any(id=cat.id),
                           Listing.found_via_category_id == cat.id))
            .all())
    analyses = {a.listing_id: a for a in ListingAnalysis.query.filter_by(kind=KIND).all()}
    now = utcnow()
    keep = [l for l in rows if not has_fake_price(l) and is_prospect_shape(l)
            and not fixer_rules.is_rotary(l)          # always out: don't pay to analyse
            and (needs_analysis(analyses.get(l.fb_id))
                 or price_since_changed(analyses.get(l.fb_id), l))]
    keep.sort(key=lambda l: (-pre_score(l, now), l.price_amount or 0))
    keep.sort(key=lambda l: l.posted_at or l.first_seen_at or datetime.min, reverse=True)
    return keep


# ── Auction lots ──────────────────────────────────────────────────────────────
def _raw(listing: Listing) -> dict:
    try:
        raw = json.loads(listing.raw_search_json or "{}")
    except (TypeError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def reference_price(listing: Listing) -> tuple[float | None, str | None]:
    """A real PUBLIC number to set a maximum bid against: the current bid
    (Grays), a real starting bid (Manheim; Pickles' ``minimumBid``), or a
    buy-now price. (None, None) when the house shows nothing, which for Pickles
    auction lots is the norm: it never shows bids to the public."""
    if listing.price_amount and listing.price_kind in ("current_bid", "starting", "buy_now"):
        return float(listing.price_amount), listing.price_kind
    if listing.source == "pickles":
        try:
            start = float(_raw(listing).get("minimumBid") or 0)
        except (TypeError, ValueError):
            start = 0.0
        if start > 0 and not is_token_auction_price("starting", start):
            return start, "starting"
    return None, None


def _ref_text(price: float | None, kind: str | None, listing: Listing) -> str:
    if price is None:
        if listing.source == "pickles":
            return "no public price (Pickles never shows bids to the public)"
        return "no bids shown yet"
    label = {"current_bid": "current bid", "starting": "starting bid",
             "buy_now": "buy now"}.get(kind or "", "price")
    return f"{label} {_money(price)}"


def is_statutory(listing: Listing) -> bool:
    """A statutory write-off can never be re-registered: no use to a fixer."""
    return bool(STATUTORY_RE.search(" ".join(
        str(x or "") for x in (listing.wovr, listing.damage, listing.title))))


def is_salvage(listing: Listing) -> bool:
    """A written-off, accident/flood/fire/theft-damaged or non-driving lot, or
    one in Manheim's damaged catalogue. Its value once fixed depends on repairs
    nobody can see, so the resale cap does not apply; the bid cap still does.
    Cosmetic condition notes in the damage field do not make a lot salvage."""
    if (listing.wovr or "").strip():
        return True
    if SALVAGE_DAMAGE_RE.search(listing.damage or ""):
        return True
    if listing.driveable is False:
        return True
    return "/damaged-vehicles/" in (listing.url or "")


def resale_cap_exempt(listing: Listing) -> bool:
    """Skylines and salvage lots are emailed whatever they would resell for."""
    return watch_label(listing) == "Skyline" or is_salvage(listing)


def is_auction_prospect(listing: Listing, now=None) -> bool:
    """A whole car, salvage or not, worth a CLI call: a car make, a year, no
    bike/boat or parts-only wording, not a statutory write-off, ending late
    enough to act on, and not already bid past what a fixer would pay."""
    now = now or utcnow()
    if listing.year is None or listing.year < MIN_YEAR or make_of(listing) is None:
        return False
    text = listing_text(listing)
    if (NOT_A_CAR_RE.search(text) or WRECKING_RE.search(text) or is_statutory(listing)
            or fixer_rules.is_motorbike(listing)):
        return False
    if listing.auction_end is not None and listing.auction_end <= now + AUCTION_MIN_LEAD:
        return False
    price, _ = reference_price(listing)
    return (price is None or price <= auction_max_known_price()
            or watch_label(listing) == "Skyline")


def find_auction_candidates() -> list[Listing]:
    """Unanalysed QLD auction lots from every house (Pickles, Manheim, Grays,
    Slattery), salvage and clean, ending SOONEST first: a lot closing tomorrow
    must be judged before one closing next week. Callers apply the caps."""
    now = utcnow()
    rows = (Listing.query
            .filter(Listing.source != SOURCE_FACEBOOK,
                    Listing.is_active.is_(True), Listing.is_sold.is_(False),
                    Listing.location_state == STATE,
                    Listing.last_seen_at >= now - timedelta(days=FRESH_DAYS),
                    db.or_(Listing.auction_end.is_(None),
                           Listing.auction_end > now + AUCTION_MIN_LEAD))
            .all())
    analyses = {a.listing_id: a for a in
                ListingAnalysis.query.filter_by(kind=AUCTION_KIND).all()}
    keep = [l for l in rows
            if is_auction_prospect(l, now) and needs_analysis(analyses.get(l.fb_id))]
    if keep:
        lookup = _resale_lookup()                 # one pool load for the whole run
        keep = [l for l in keep if not _too_valuable(l, lookup)]
    far = now + timedelta(days=3650)
    keep.sort(key=lambda l: (l.auction_end or far, l.fb_id))
    return keep


def _resale_lookup():
    """A function (listing) -> Marketplace median resale or None, over ONE load
    of the comparable pool and with no new searches. None if pricing fails."""
    pricing = _load_pricing()
    if pricing is None:
        return None
    try:
        pool = pricing.load_pool()
        home = pricing.home_places()
        regional = pricing.regional_factor(pool, home)
    except Exception:
        logger.exception("Auction resale pre-filter unavailable")
        return None

    def lookup(listing: Listing):
        make_key, model_key = pricing.normalise_query(*comps_identity(listing))
        if not make_key or not model_key or not listing.year:
            return None
        try:
            est, _, _ = pricing.estimate_from_comps(
                pool, make_key, model_key, int(listing.year), listing.odometer_km,
                state=STATE, exclude_fb_id=listing.fb_id, home=home, regional=regional)
        except Exception:
            return None
        if not est.get("n") or est.get("confidence") == "none":
            return None
        return est.get("median")
    return lookup


def resale_over_cap(row: ListingAnalysis) -> bool:
    """The model's resale estimate (midpoint) for this lot is past the cap."""
    if resale_cap_exempt(row.listing):
        return False
    lo, hi = _num(row.result.get("resale_low")), _num(row.result.get("resale_high"))
    return None not in (lo, hi) and (lo + hi) / 2 > auction_max_resale()


def bid_over_cap(row: ListingAnalysis) -> bool:
    """The suggested max bid for this lot is past what the owner will pay: it
    will hammer out of reach. Salvage included; Skylines exempt."""
    if watch_label(row.listing) == "Skyline":
        return False
    max_bid = _num((row.result.get("_computed") or {}).get("max_bid"))
    return max_bid is not None and max_bid > auction_max_known_price()


def _too_valuable(listing: Listing, lookup) -> bool:
    if lookup is None or resale_cap_exempt(listing):
        return False
    median = lookup(listing)
    return median is not None and median > auction_max_resale()


def auction_overflow_cap(candidates: list[Listing], now=None) -> int:
    """Overflow calls this run: the configured number, raised to cover every
    candidate that would CLOSE before the next run (those can't wait), never
    above :func:`auction_overflow_hard_max`."""
    now = now or utcnow()
    deadline = now + run_interval() + AUCTION_MIN_LEAD
    due = sum(1 for l in candidates if l.auction_end is not None and l.auction_end <= deadline)
    need = max(0, due - auction_max_per_run())
    return min(max(auction_overflow_max_per_run(), need), auction_overflow_hard_max())


def watch_label(listing: Listing) -> str | None:
    """"Skyline" / "MX-5" when the lot is one of the cars the owner wants to see
    at any auction, else None."""
    found = WATCH_RE.search(f"{listing.title or ''} {listing.model or ''}")
    if not found:
        return None
    if found.group(1).lower() == "skyline":
        if listing.year is not None and listing.year > WATCH_SKYLINE_MAX_YEAR:
            return None
        return "Skyline"
    return "MX-5"


def record_watch_lots(now=None) -> int:
    """A WATCH_KIND row for every live auction lot, anywhere in Australia, that
    is a Skyline or an MX-5 and has none yet, so the email lists each once. No
    CLI call, so this runs even while analysis is paused. Returns rows added."""
    now = now or utcnow()
    rows = (Listing.query
            .filter(Listing.source != SOURCE_FACEBOOK,
                    Listing.is_active.is_(True), Listing.is_sold.is_(False),
                    db.or_(Listing.auction_end.is_(None), Listing.auction_end > now))
            .all())
    known = {a.listing_id for a in ListingAnalysis.query.filter_by(kind=WATCH_KIND).all()}
    added = 0
    for listing in rows:
        label = watch_label(listing)
        if not label or listing.fb_id in known:
            continue
        db.session.add(ListingAnalysis(
            listing_id=listing.fb_id, kind=WATCH_KIND, status="ok", is_match=True,
            attempts=0, analysed_at=now, result_json=json.dumps({"watch": label})))
        known.add(listing.fb_id)
        added += 1
    if added:
        db.session.commit()
    return added


# ── Resale evidence ───────────────────────────────────────────────────────────
def _load_pricing():
    """The pricing module, or None if it isn't available (it is built
    separately; the report still works without it, just with no comparables)."""
    try:
        from .. import pricing
        return pricing
    except ImportError:
        return None


def comps_identity(listing: Listing) -> tuple[str | None, str | None]:
    """(make, model) to price this car against, keyed the way the comparables
    pool keys every listing (pricing.listing_identity): Facebook's own model
    when the item page has been fetched, else the title, cut to the model's
    name ("rx330 auto" -> "rx330", "tribeca 4x4 luxury..." -> "tribeca",
    "5 series" -> "5series"). Most listings are search results with a title
    and no model field, so using the raw field left them with no comparables
    and the model guessing the price."""
    make = make_of(listing)
    pricing = _load_pricing()
    if pricing is None or not make:
        return make, None
    _, toks = pricing.listing_identity(listing)
    if not toks and listing.model:
        toks = pricing.model_tokens(listing.model, make)
    key = pricing.canonical_model_key(toks) if toks else None
    if key is None:
        return make, None
    # Readable for the Facebook search ("5 series", not "5series"); it
    # normalises to the same key for matching.
    two = len(toks) > 1 and toks[0] + toks[1] == key
    return make, (f"{toks[0]} {toks[1]}" if two else toks[0])


def get_comps(listing: Listing) -> dict | None:
    """Real-market comparables for this car, or None if there are none.

    ensure_comps may run a bounded Facebook search, so this needs the scrape
    lock (the report job already holds it). Any failure counts as "no comps"
    rather than failing the analysis.
    """
    pricing = _load_pricing()
    make, model = comps_identity(listing)
    if pricing is None or not make or not model:
        return None
    try:
        # Pass the year. Without it, ensure_comps counts every year of the model
        # as comparables, so eight 2018 Jazzes would read as "enough" and skip
        # the search — leaving a 2009 Jazz with nothing to be priced against.
        pricing.ensure_comps(make, model, listing.year, state=STATE)
        est = pricing.estimate_resale(make, model, listing.year, listing.odometer_km,
                                      state=STATE, exclude_fb_id=listing.fb_id)
        if not est or not est.get("n") or est.get("confidence") == "none":
            return None              # not analysed, so no sold search either
        # What cars like this actually sold for (Facebook's Sold filter), so
        # the estimate's sold proxy has more than item-page rechecks to go on.
        # Only for a car that will be analysed: each search takes a minute or
        # two. Its failure costs only the sold data, never the estimate.
        try:
            sold = pricing.ensure_sold_comps(make, model)
        except Exception:
            logger.exception("Sold comparables search failed for %s", listing.fb_id)
            sold = None
        if (sold or {}).get("new"):
            est = pricing.estimate_resale(make, model, listing.year, listing.odometer_km,
                                          state=STATE, exclude_fb_id=listing.fb_id) or est
    except Exception:
        logger.exception("Pricing lookup failed for %s", listing.fb_id)
        return None
    if not est or not est.get("n") or est.get("confidence") == "none":
        return None
    return est


def get_auction_sold(listing: Listing) -> dict | None:
    """What this make/model/year has sold for at auction (Slattery's public sold
    prices), or None. REPORT-ONLY context: wholesale hammer prices that never
    feed the resale estimate. Read-only; any failure counts as "none"."""
    pricing = _load_pricing()
    make, model = comps_identity(listing)
    if pricing is None or not make or not model:
        return None
    try:
        summary = pricing.auction_sold_summary(make, model, listing.year)
    except Exception:
        logger.exception("Auction sold lookup failed for %s", listing.fb_id)
        return None
    return summary if summary and summary.get("n") else None


def get_last_bids(listing: Listing) -> dict | None:
    """The last bids seen before close on this make/model/year at auction houses
    that show bids but not sale prices (Grays), or None. LOWER BOUNDS, report-
    only like :func:`get_auction_sold`. Read-only; any failure counts as "none"."""
    pricing = _load_pricing()
    make, model = comps_identity(listing)
    if pricing is None or not make or not model:
        return None
    try:
        summary = pricing.auction_last_bid_summary(make, model, listing.year)
    except Exception:
        logger.exception("Auction last-bid lookup failed for %s", listing.fb_id)
        return None
    return summary if summary and summary.get("n") else None


def auction_block(auction: dict | None, last_bids: dict | None = None) -> str:
    """The prompt paragraph for :func:`get_auction_sold` and
    :func:`get_last_bids`, or "" when both are empty."""
    pricing = _load_pricing()
    out = ""
    line = pricing.auction_sold_line(auction) if pricing and auction else None
    if line:
        out += ("\nAUCTION SOLD PRICES (Slattery; context only: auction hammer prices, "
                "wholesale, mostly damaged, fleet or repo stock bought by the trade before the "
                "buyer's premium; NOT comparable to private resale, so do not anchor resale on "
                f"them): {line}.\n")
    bid_line = pricing.auction_last_bid_line(last_bids) if pricing and last_bids else None
    if bid_line:
        out += (f"\nAUCTION LAST BIDS (context only, wholesale, and LOWER BOUNDS: the final "
                f"bid was probably higher, and a lot whose reserve was not met may not have "
                f"sold at all): {bid_line}.\n")
    return out


def _money(value) -> str:
    return "n/a" if value is None else f"${value:,.0f}"


def comps_block(est: dict | None, listing: Listing) -> str:
    if est is None:
        return ("COMPARABLE LISTINGS: none were found for this make, model and year, so "
                "there is NO market data. Do not invent a price from memory as if it were "
                "data: give a WIDE resale range, say plainly in resale_basis "
                "(model_estimate) and in your summary that it is a guess, and lower your "
                "confidence.")
    what = (f"{est.get('make') or make_of(listing)} {est.get('model') or listing.model}, "
            f"+/-{est.get('year_window', '?')} years of {listing.year}")
    if est.get("tiers") is None:       # an estimate from before the Brisbane-first pricing
        line = (f"{est['n']} comparable clean listings in QLD ({what}): median "
                f"{_money(est.get('median'))} (IQR {_money(est.get('p25'))}-{_money(est.get('p75'))})")
        if est.get("est_sold_median") is not None:
            line += f", estimated sold price about {_money(est['est_sold_median'])}"
        national_line = ""
    else:
        line = (f"{est['n']} comparable clean listings ({what}; {est.get('scope') or 'scope n/a'}). "
                f"BRISBANE PRICE (the buyer repairs and resells in Brisbane; Brisbane-area "
                f"asking prices first, rest of QLD and interstate adjusted to Brisbane level): "
                f"median {_money(est.get('median'))} "
                f"(IQR {_money(est.get('p25'))}-{_money(est.get('p75'))})")
        if est.get("est_sold_median") is not None:
            line += f", estimated sold price about {_money(est['est_sold_median'])}"
        nat = est.get("national")
        national_line = (f" For reference, the NATIONAL price (every comparable, unweighted, "
                         f"unadjusted; {nat['n']} listings) is a median of {_money(nat['median'])} "
                         f"(IQR {_money(nat['p25'])}-{_money(nat['p75'])}); do not anchor on it, "
                         f"Brisbane is the market that matters." if nat else "")
    sold = est.get("sold_proxy") or {}
    sold_line = (f" RECENTLY SOLD on Marketplace: {sold['n']} comparable listing(s) were marked "
                 f"sold or confirmed gone, last asking a median of {_money(sold.get('median'))} "
                 f"(a proxy for what they sold for; the buyer likely paid a little less)."
                 if sold.get("n") else "")
    return (f"COMPARABLE LISTINGS (real market data, your PRIMARY evidence for resale; "
            f"asking prices run higher than sold prices): {line}.{national_line}{sold_line} Confidence in this "
            f"estimate: {est.get('confidence')}. Anchor resale_low/resale_high on the Brisbane "
            f"price and set resale_basis to \"comparables\".")


# ── The prompt ────────────────────────────────────────────────────────────────
# Step 2 of both prompts: the repair list, grounded item by item, so a cost can
# be traced to something in the ad and to a named part rather than a hunch.
REPAIR_RULES = """2. List ONLY the repairs this car is SHOWN to need. Every item must be grounded:
   - basis: "stated" (the ad or the auction house says it; quote their words in evidence), "photo" (you can see it; say which photo and what you see), "likely" (the most probable cause of a symptom that IS stated or shown; name that symptom in evidence) or "routine" (getting it on the road in QLD: {routine}).
   - Do NOT list repairs for faults nobody has mentioned and the photos don't show. What MIGHT be wrong belongs in hidden_damage_risk and red_flags, never in the repair list or its costs.
   - When a symptom has several possible causes and the ad doesn't say which (e.g. "won't start", "overheating"), make ONE item for it whose range runs from the cheapest plausible cause to the most expensive plausible one, and name both ends in priced_as. Never price only the cheapest guess.
   - priced_as: the specific part(s) priced for THIS make, model and year, and the figure for each, in about 30 words at most (e.g. "aftermarket radiator for SH Forester ~$180-250 + coolant $30"). Use typical Australian retail prices (Repco, Supercheap Auto, eBay AU) or wrecker prices for used parts. If you don't know a part's price, say so in priced_as and widen the range; never invent a precise figure.
   - Costs: diy and needs_tools items are parts (plus tool hire); workshop items are parts PLUS labour at Brisbane workshop rates (about $150-180 an hour), with the hours in priced_as.
   - difficulty: diy (hand tools, driveway), needs_tools (specialist tools, a hoist, or a few weekends) or workshop (should be done by a professional).
   repair_cost_low and repair_cost_high are the SUMS of the items' parts_cost_low and parts_cost_high, nothing more: the code adds the items up itself and uses its own total."""
JOB_RULES = """THE WORK. The buyer weighs profit against work: a car that needs a battery for $1,000 profit beats one that needs ten things for $1,500. He can do anything that doesn't mean opening up the engine: bolt-on parts, a clutch, basic engine work. Never work inside the engine or gearbox, never an engine replacement, a head gasket only on a simple engine, and only simple jobs on a car from 2019 on. Describe the work honestly; the code applies his limits.
- job_type: the HARDEST job this car needs. none; paperwork (rego, roadworthy, a service, battery, tyres); cosmetic (panels, paint, interior); bolt_on (parts outside the engine internals: sensors, coils, pumps, alternator, starter, radiator, hoses, a turbo, CV joints, brakes, suspension); electrical (a wiring or module fault whose cause is known); clutch; engine_top_end (head gasket, timing belt or chain, injectors); transmission_replacement (swapping in a used gearbox); unknown_cause (a symptom such as "won't start sometimes", "lost power" or "runs rough" whose cause the ad doesn't reveal); engine_internal (anything inside the bottom end: a rebuild, bearings, rings, pistons, low compression, a knock); engine_replacement; transmission_internal (rebuilding an auto, CVT or manual gearbox).
- job_count: how many SEPARATE jobs, not counting the routine safety certificate (0 if none).
- work_hours_low / work_hours_high: DIY hours for a competent home mechanic with hand tools and a jack, for all of it, not counting selling."""
# Registration itself is not a repair item: the code adds 6 months' rego to
# an unregistered car (rego_cost), so the model must not price it too.
FB_ROUTINE = ("a QLD safety certificate, needed to sell it registered or to register it; "
              "do NOT add registration itself, the code adds 6 months' rego if the car is unregistered")
AUCTION_ROUTINE = ("a QLD safety certificate; for a REPAIRABLE write-off, the written-off "
                   "vehicle inspection and its cost; do NOT add registration itself, the code "
                   "adds 6 months' rego")


def seller_line(listing: Listing) -> str:
    parts = []
    if listing.seller_join_time:
        days = (utcnow() - listing.seller_join_time).days
        parts.append(f"account created {days // 365}y {days % 365 // 30}m ago "
                     f"({listing.seller_join_time:%Y-%m-%d})")
    else:
        parts.append("account age unknown")
    if listing.seller_ratings_private:
        parts.append("ratings are hidden by the seller (private is NOT a bad sign)")
    elif listing.seller_rating is not None:
        parts.append(f"rating {listing.seller_rating:.1f}/5 from {listing.seller_rating_count or 0} ratings")
    else:
        parts.append("rating unknown (unknown is not a bad sign either)")
    return "; ".join(parts)


def build_prompt(listing: Listing, est: dict | None, auction: dict | None = None,
                 last_bids: dict | None = None) -> str:
    description = (listing.description or "(no description)").strip()[:6000]
    listed = (f"{(utcnow() - listing.posted_at).days} days ago" if listing.posted_at
              else "unknown")
    specs = ", ".join(f"{k} {v}" for k, v in (
        ("year", listing.year), ("make", listing.make or make_of(listing)),
        ("model", listing.model),
        ("odometer", f"{listing.odometer_km:,} km" if listing.odometer_km else None),
        ("transmission", listing.transmission)) if v) or "not stated"
    return f"""You are helping a buyer in Brisbane, Australia assess a Facebook Marketplace car. The buyer is a handy home mechanic who buys cheap damaged or non-running cars, repairs them, and resells them for a profit. Judge from the photos and text ONLY, and say so plainly where something can't be known.

WHAT TO DO:
1. Diagnose the likely fault(s) from the text and photos. Say how sure you are.
{REPAIR_RULES.format(routine=FB_ROUTINE)}
3. Assess hidden-damage risk (low/medium/high): what could be wrong that the seller hasn't said or the photos don't show (flood, structural or accident damage, a blown engine behind a "minor" fault).
4. Estimate the resale value of the car once repaired and registered, then compute the margin: margin_low = resale_low - price - repair_cost_high, margin_high = resale_high - price - repair_cost_low.
5. Look for too-good-to-be-true signals and put them in trust_flags: a new seller account with no ratings and a price well below comparables; placeholder odometer readings (1,234 / 99,999 / 123,456 and the like); "more description in the last photo" or other attempts to move details off the text; a car that looks parked long-term outside (weathering, moss, flat tyres); stock or mismatched photos; a seller asking you to move off Facebook or pay first.
6. Note any write-off or WOVI (written-off vehicle register) implications if mentioned; a statutory write-off can never be re-registered. Put other concerns in red_flags.
7. Give a verdict: strong_buy (clear profit for the work, with manageable risk), consider (possible, with caveats) or pass. Keep "summary" to two sentences for the buyer.
8. Judge whether the asking price is a DUMMY: a token typed to mean "make an offer", a swap ad's filler, a deposit or weekly figure, or a number the ad contradicts. Weigh it against what this car is worth in its ACTUAL condition and what the ad says. Cheap is NOT dummy: a faulty, unregistered or urgent car really can be cheap, and $999 can be a genuine price. Set dummy_price to "dummy" only when you are confident, "genuine" when the price fits, and "unsure" for anything between (an unsure car is still shown to the buyer, so do not guess "dummy"). Give the reason in one sentence in dummy_price_reason.

{JOB_RULES}

{comps_block(est, listing)}
{auction_block(auction, last_bids)}
THE LISTING:
Title: {listing.title or "(untitled)"}
Price: {_money(listing.price_amount)} (asking)
Location: {listing.location_text or "unknown"}
Vehicle: {specs}
Listed: {listed}
Seller: {seller_line(listing)}
Description:
{description}"""


def _yn(value) -> str:
    return "unknown" if value is None else ("yes" if value else "no")


def build_auction_prompt(listing: Listing, est: dict | None, auction: dict | None = None,
                         last_bids: dict | None = None) -> str:
    """The prompt for an AUCTION lot. Same buyer, same schema, but there is no
    asking price: the margins are asked for BEFORE the purchase price, and the
    maximum bid is worked out from them in code (:func:`bid_ceiling`)."""
    description = (listing.description or "(no description)").strip()[:6000]
    ends = (f"{brisbane_time(listing.auction_end)} Brisbane time"
            + (f" ({listing.auction_ends_in})" if listing.auction_ends_in else "")
            if listing.auction_end else "unknown")
    price, kind = reference_price(listing)
    specs = ", ".join(f"{k} {v}" for k, v in (
        ("year", listing.year), ("make", listing.make or make_of(listing)),
        ("model", listing.model), ("variant", listing.variant),
        ("odometer", f"{listing.odometer_km:,} km" if listing.odometer_km else None),
        ("colour", listing.colour_ext), ("body", listing.body_style),
        ("transmission", listing.transmission)) if v) or "not stated"
    return f"""You are helping a buyer in Brisbane, Australia assess a car being sold at AUCTION by {listing.source_label}. The buyer is a handy home mechanic who buys cheap damaged, non-running or tired cars, repairs them, and resells them for a profit. The lot may be salvage (damaged, a repairable write-off) or a clean fleet, government or dealer car. Judge from the photos and text ONLY, and say so plainly where something can't be known.

THERE IS NO ASKING PRICE: this is an auction, and the buyer needs to know what it is worth bidding. Do not guess the hammer price.

WHAT TO DO:
1. Diagnose the likely fault(s) or damage from the auction house's description, its damage and write-off fields, and the photos. Say how sure you are. A clean car with no fault may simply need a service and detail.
{REPAIR_RULES.format(routine=AUCTION_ROUTINE)}
3. Assess hidden-damage risk (low/medium/high): auction photos are few and flattering, and you can't drive it. Flood, fire, structural or airbag-deployment damage, and engines that "turn over" but never ran, are the usual surprises.
4. Estimate the resale value once repaired and registered, in Brisbane. Then set margin_low = resale_low - repair_cost_high and margin_high = resale_high - repair_cost_low: the margin BEFORE paying for the car. The buyer's maximum bid is worked out from your figures.
5. trust_flags: stock or mismatched photos, a lot that is really a different car, odometer or VIN notes, anything the auction house's wording hedges on.
6. A STATUTORY write-off can never be re-registered: that is always a pass. Put other concerns in red_flags.
7. Give a verdict: strong_buy (clearly worth bidding on), consider (worth bidding with caveats) or pass. Keep "summary" to two sentences for the buyer.

{JOB_RULES}

{comps_block(est, listing)}
{auction_block(auction, last_bids)}
THE LOT:
Auction house: {listing.source_label}
Title: {listing.title or "(untitled)"}
Public price: {_ref_text(price, kind, listing)}
Auction ends: {ends}
Where the car is: {listing.location_text or "unknown"}
Vehicle: {specs}
Damage (per the auction house): {listing.damage or "not stated"}
Write-off status: {listing.wovr or "not stated"}
Driveable: {_yn(listing.driveable)}; starts: {_yn(listing.starts)}; keys: {_yn(listing.has_keys)}
Description:
{description}"""


# ── Verdict and score, in code ────────────────────────────────────────────────
def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def repair_totals(data: dict) -> tuple[float | None, float | None]:
    """Repair cost range as the SUM of the itemised repairs, so a total can't
    carry money no listed (and grounded) repair accounts for. The model's own
    totals only when there are no usable items."""
    items = data.get("repairs") if isinstance(data, dict) else None
    if isinstance(items, list) and items and all(isinstance(r, dict) for r in items):
        lows = [_num(r.get("parts_cost_low")) for r in items]
        highs = [_num(r.get("parts_cost_high")) for r in items]
        if None not in lows and None not in highs:
            return float(sum(lows)), float(sum(max(l, h) for l, h in zip(lows, highs)))
    if not isinstance(data, dict):
        return None, None
    return _num(data.get("repair_cost_low")), _num(data.get("repair_cost_high"))


# An unregistered car. The resale comparables are registered cars, so one
# without rego must be registered before it fetches their price.
UNREG_RE = re.compile(
    r"\b(unregistered|un-registered|unreg|unrego|no rego|no registration|not registered|"
    r"without rego|off rego|no plates|(rego|registration) (has |is )?(expired|lapsed|cancelled)|"
    r"(expired|lapsed|cancelled) (rego|registration))\b", re.I)
# An auction lot is sold unregistered unless the lot says otherwise.
REGISTERED_RE = re.compile(
    r"\b(\d+ ?(months?|mths?) (of )?(rego|registration)|(rego|registration|registered) "
    r"(till|until|to|expires|expiry|exp|due)|current (rego|registration)|full rego)\b", re.I)
REGO_ITEM_RE = re.compile(r"\b(registration|rego)\b", re.I)
REGO_LABEL = "6 months' QLD rego with CTP"


def rego_cost_range() -> tuple[float, float]:
    """What 6 months' QLD registration with CTP costs: what a car is usually
    sold with. About half the 12-month $865-880 for a 4-cylinder, more for
    a 6 or 8 (qld.gov.au fees, Oct 2026)."""
    lo = max(0.0, fixer_rules._env_float("FIXER_REGO_COST_LOW", 450))
    return lo, max(lo, fixer_rules._env_float("FIXER_REGO_COST_HIGH", 550))


def _analysis_text(data: dict) -> str:
    parts = [str(data.get("fault_summary") or ""), str(data.get("summary") or "")]
    for r in data.get("repairs") or []:
        if isinstance(r, dict):
            parts += [str(r.get("item") or ""), str(r.get("evidence") or "")]
    return " ".join(parts)


def is_unregistered(data: dict, listing: Listing | None, auction: bool = False) -> bool:
    """Unregistered by the ad or the model's reading of it; an auction lot
    unless it says it has rego."""
    text = (listing_text(listing) if listing is not None else "") + " " + (
        _analysis_text(data) if isinstance(data, dict) else "")
    if UNREG_RE.search(text):
        return True
    return auction and not REGISTERED_RE.search(text)


def rego_cost(data: dict, listing: Listing | None, auction: bool = False) -> tuple[float, float]:
    """(low, high) registration to add to the repairs: 0 for a registered car,
    or when a repair item already prices registration at a real figure."""
    if not is_unregistered(data, listing, auction):
        return 0.0, 0.0
    lo, hi = rego_cost_range()
    for r in (data.get("repairs") or []) if isinstance(data, dict) else []:
        if (isinstance(r, dict) and REGO_ITEM_RE.search(str(r.get("item") or ""))
                and (_num(r.get("parts_cost_low")) or 0) >= lo):
            return 0.0, 0.0
    return lo, hi


def total_costs(data: dict, listing: Listing | None = None,
                auction: bool = False) -> tuple[float | None, float | None]:
    """Repairs (:func:`repair_totals`) plus registration for an unregistered car."""
    rep_lo, rep_hi = repair_totals(data)
    if rep_lo is None or rep_hi is None:
        return rep_lo, rep_hi
    reg_lo, reg_hi = rego_cost(data, listing, auction)
    return rep_lo + reg_lo, rep_hi + reg_hi


def computed_margin(data: dict, price: float | None, listing: Listing | None = None,
                    auction: bool = False) -> tuple[float | None, float | None]:
    """Margin range recomputed from the model's resale figures, the itemised
    repairs plus rego for an unregistered car (:func:`total_costs`) and the
    real asking price, so an arithmetic slip can't inflate a score. Falls back
    to the model's margins if a figure is missing."""
    resale_lo, resale_hi = _num(data.get("resale_low")), _num(data.get("resale_high"))
    rep_lo, rep_hi = total_costs(data, listing, auction)
    if None not in (resale_lo, resale_hi, rep_lo, rep_hi, price):
        return resale_lo - price - rep_hi, resale_hi - price - rep_lo
    return _num(data.get("margin_low")), _num(data.get("margin_high"))


def compute_is_match(data: dict) -> bool:
    """On the shortlist unless the model says to pass, or is confident the
    asking price is a dummy."""
    return (isinstance(data, dict) and data.get("verdict") in ("strong_buy", "consider")
            and not is_dummy_price(data))


def score_with_parts(data: dict, price: float | None = None,
                     listing: Listing | None = None) -> tuple[float, dict]:
    """(score, parts) for a Facebook car: cautious profit at the asking price
    for the work, plus the owner's rules (analysis/fixer_rules.py)."""
    if not isinstance(data, dict):
        return 0.0, {}
    return _with_rego_note(fixer_rules.score(
        data, fixer_rules.cautious(*computed_margin(data, price, listing)), listing),
        data, listing, False)


def _with_rego_note(result: tuple[float, dict], data: dict, listing: Listing | None,
                    auction: bool) -> tuple[float, dict]:
    score, parts = result
    if listing is not None and not parts.get("out") and any(rego_cost(data, listing, auction)):
        parts.setdefault("notes", []).append("unregistered: 6 months' rego counted")
    return score, parts


def auction_profit(data: dict, ref_price: float | None,
                   listing: Listing | None = None) -> float | None:
    """Cautious profit, fees included, if the lot were won at the public price
    (current or starting bid) or the max bid, whichever is higher. A lot open
    at $0 won't sell for $0: winning it at the max bid is what to plan for."""
    resale_lo, resale_hi = _num(data.get("resale_low")), _num(data.get("resale_high"))
    rep_lo, rep_hi = total_costs(data, listing, auction=True)
    if None in (resale_lo, resale_hi, rep_lo, rep_hi):
        return None
    hammer = max(ref_price or 0.0, bid_ceiling(data, listing)["max_bid"] or 0.0)
    cost = hammer * (1 + buyer_premium())
    return fixer_rules.cautious(resale_lo - rep_hi - cost, resale_hi - rep_lo - cost)


def auction_score_with_parts(data: dict, ref_price: float | None,
                             listing: Listing | None = None) -> tuple[float, dict]:
    if not isinstance(data, dict):
        return 0.0, {}
    return _with_rego_note(fixer_rules.score(data, auction_profit(data, ref_price, listing),
                                             listing), data, listing, True)


def compute_score(data: dict, price: float | None = None,
                  listing: Listing | None = None) -> float:
    """0-100 ranking score for a Facebook car (:func:`score_with_parts`)."""
    return score_with_parts(data, price, listing)[0]


def bid_ceiling(data: dict, listing: Listing | None = None) -> dict:
    """The most to bid on an auction lot, from the model's resale and repair
    figures, worked out here so a slip in the model's arithmetic can't move it.

        max_bid            leaves FIXER_AUCTION_TARGET_PROFIT at the EXPECTED
                           figures (midpoint resale minus midpoint repairs)
        break_even_worst   at the WORST figures (low resale, high repairs) this
                           bid loses nothing; above it, a bad outcome loses money

    Both are hammer prices: the buyer's premium and fees (AUCTION_BUYER_PREMIUM_PCT)
    come on top, so they are divided out. Repairs include 6 months' rego when
    the lot is unregistered (:func:`total_costs`). Floored at $0; None if a
    figure is missing. Never raises."""
    out = {"max_bid": None, "break_even_worst": None,
           "premium_pct": buyer_premium(), "target_profit": target_profit()}
    if not isinstance(data, dict):
        return out
    resale_lo, resale_hi = _num(data.get("resale_low")), _num(data.get("resale_high"))
    rep_lo, rep_hi = total_costs(data, listing, auction=True)
    if None in (resale_lo, resale_hi, rep_lo, rep_hi):
        return out
    k = 1 + out["premium_pct"]
    expected_net = (resale_lo + resale_hi) / 2 - (rep_lo + rep_hi) / 2
    out["max_bid"] = max(0, int(round((expected_net - out["target_profit"]) / k, -1)))
    out["break_even_worst"] = max(0, int(round((resale_lo - rep_hi) / k, -1)))
    return out


def compute_auction_score(data: dict, ceiling: dict | None, ref_price: float | None,
                          listing: Listing | None = None) -> float:
    """0-100 like :func:`compute_score`, on the cautious profit at the public
    price (:func:`auction_profit`). ``ceiling`` is unused; kept for callers."""
    return auction_score_with_parts(data, ref_price, listing)[0]


def _refresh_costs(data: dict, listing: Listing, is_auction: bool) -> None:
    """Margins, repair totals (rego included for an unregistered car) and,
    for an auction lot, the bid ceiling, into data['_computed']. An auction
    lot has no asking price: its margins are BEFORE the purchase."""
    comp = data.setdefault("_computed", {})
    price = comp.get("ref_price") if is_auction else listing.price_amount
    comp["margin_low"], comp["margin_high"] = computed_margin(data, price, listing, is_auction)
    comp["repair_low"], comp["repair_high"] = total_costs(data, listing, is_auction)
    reg = rego_cost(data, listing, is_auction)
    comp["rego"] = list(reg) if any(reg) else None
    if is_auction:
        comp.update(bid_ceiling(data, listing))


def _score(data: dict, listing: Listing, is_auction: bool) -> tuple[float, dict]:
    if is_auction:
        return auction_score_with_parts(data, (data.get("_computed") or {}).get("ref_price"),
                                        listing)
    return score_with_parts(data, listing.price_amount, listing)


def record_analysis(listing: Listing, outcome: dict, photos_used: int,
                    est: dict | None, auction: dict | None = None, *,
                    last_bids: dict | None = None, kind: str = KIND,
                    model: str | None = None) -> ListingAnalysis:
    """Store one analysis. ``kind`` AUCTION_KIND scores the lot on its maximum
    bid instead of an asking price; ``model`` is the model that was used (the
    primary one, or the overflow model on a backlog)."""
    row = ListingAnalysis.query.filter_by(listing_id=listing.fb_id, kind=kind).first()
    if row is None:
        row = ListingAnalysis(listing_id=listing.fb_id, kind=kind, attempts=0)
        db.session.add(row)
    row.attempts = (row.attempts or 0) + 1
    row.analysed_at = utcnow()
    row.model = model or claude_cli.analysis_model()
    row.photos_used = photos_used
    is_auction = kind == AUCTION_KIND
    ref_price, ref_kind = reference_price(listing) if is_auction else (None, None)
    if outcome.get("ok"):
        data = dict(outcome["data"])
        # Keep what the code worked out, and the evidence it was anchored on,
        # next to the model's own answer.
        data["_computed"] = {"comps_n": (est or {}).get("n", 0),
                             "comps_median": (est or {}).get("median"),
                             "comps_national_median": ((est or {}).get("national") or {}).get("median"),
                             "comps_scope": (est or {}).get("scope"),
                             "comps_confidence": (est or {}).get("confidence", "none")}
        sold = (est or {}).get("sold_proxy") or {}
        if sold.get("n"):
            data["_computed"]["fb_sold"] = {"n": sold["n"], "median": sold.get("median")}
        if auction:
            data["_computed"]["auction_sold"] = {
                "n": auction.get("n"), "clean": auction.get("clean"),
                "damaged": auction.get("damaged"), "passed_in": auction.get("passed_in")}
        if last_bids:
            data["_computed"]["last_bids"] = {
                "n": last_bids.get("n"), "sources": last_bids.get("sources"),
                "reserve_met": last_bids.get("reserve_met"),
                "reserve_not_met": last_bids.get("reserve_not_met")}
        if is_auction:
            data["_computed"]["ref_price"], data["_computed"]["ref_kind"] = ref_price, ref_kind
        else:
            data["_computed"]["price"] = listing.price_amount
        _refresh_costs(data, listing, is_auction)
        row.score, parts = _score(data, listing, is_auction)
        data["_computed"]["score_parts"] = parts
        row.status = "ok"
        row.result_json = json.dumps(data, separators=(",", ":"))
        row.is_match = compute_is_match(data)
        row.error = None
    else:
        row.status = "error"
        row.is_match = False
        row.score = None
        row.error = outcome.get("error")
    db.session.commit()
    return row


# ── Shortlist upkeep ──────────────────────────────────────────────────────────
def recheck_shortlist() -> dict:
    """Re-fetch the item page of shortlisted listings, least recently checked
    first, so one that has sold or vanished drops out. One request each, capped
    by FIXER_RECHECK_MAX; needs the scrape lock. A fetch that merely fails
    changes nothing: an unreadable page is not evidence the car is gone."""
    stats = {"checked": 0, "gone": 0, "sold": 0, "price_changes": 0}
    budget = recheck_max()
    if budget <= 0:
        return stats
    rows = (Listing.query.join(ListingAnalysis, ListingAnalysis.listing_id == Listing.fb_id)
            .filter(ListingAnalysis.kind == KIND, ListingAnalysis.status == "ok",
                    ListingAnalysis.is_match.is_(True),
                    ListingAnalysis.score >= min_score(),     # the rest are never emailed
                    Listing.source == SOURCE_FACEBOOK,
                    Listing.is_active.is_(True), Listing.is_sold.is_(False))
            .order_by(db.func.coalesce(Listing.last_checked_at, Listing.detail_fetched_at).asc())
            .limit(budget).all())
    for listing in rows:
        parsed, gone = detail.fetch_detail(listing.fb_id)
        now = utcnow()
        listing.last_checked_at = now
        stats["checked"] += 1
        if gone:
            listing.is_active = False
            stats["gone"] += 1
        elif parsed:
            listing.last_seen_at = now
            if parsed.get("is_sold"):
                listing.is_sold = True
                stats["sold"] += 1
            price = parsed.get("price_amount")
            if price is not None and price != listing.price_amount:
                listing.price_amount = price
                listing.price_is_placeholder = is_placeholder_price(price)
                if parsed.get("formatted_price"):
                    listing.formatted_price = parsed["formatted_price"]
                db.session.add(PriceHistory(listing_id=listing.fb_id, seen_at=now,
                                            price_amount=price))
                stats["price_changes"] += 1
        db.session.commit()
    return stats


# ── The email ─────────────────────────────────────────────────────────────────
def listing_url(listing: Listing) -> str:
    return listing.url or f"https://www.facebook.com/marketplace/item/{listing.fb_id}/"


def _range(lo, hi) -> str:
    return f"{_money(lo)} to {_money(hi)}"


def _evidence_facts(comp: dict) -> list[tuple[str, str]]:
    """The price-evidence rows for one prospect: Marketplace asking and sold,
    Slattery sold, auction last bids. Only the ones that exist."""
    out = []
    market = ""
    if comp.get("comps_median") is not None:
        market = f"Brisbane {_money(comp['comps_median'])}"
        if comp.get("comps_national_median") is not None:
            market += f", national {_money(comp['comps_national_median'])}"
        if comp.get("comps_scope"):
            market += f" ({comp['comps_scope']})"
        out.append(("Market price", market))
    fb_sold = comp.get("fb_sold") or {}
    if fb_sold.get("n"):
        out.append(("Marketplace sold", f"{fb_sold['n']} confirmed sold/gone, last asked a median of "
                                        f"{_money(fb_sold.get('median'))}"))
    pr = _load_pricing()
    if pr and comp.get("auction_sold"):
        line = pr.auction_sold_line(comp["auction_sold"])
        if line:
            out.append(("Auction sold (wholesale, not comparable)", line))
    if pr and comp.get("last_bids"):
        line = pr.auction_last_bid_line(comp["last_bids"])
        if line:
            out.append(("Auction last bids", line))
    return out


BASIS_LABEL = {"stated": "ad says", "photo": "in photos", "likely": "likely cause",
               "routine": "routine"}


def _repair_line(r: dict) -> str:
    """One itemised repair: what, why it's on the list, cost and what was priced."""
    line = f"- {r.get('item')}: {_range(r.get('parts_cost_low'), r.get('parts_cost_high'))}"
    if r.get("difficulty"):
        line += f", {str(r['difficulty']).replace('_', ' ')}"
    why = BASIS_LABEL.get(r.get("basis"))
    if why:
        line += f" [{why}" + (f": {r['evidence']}" if r.get("evidence") and r.get("basis") != "routine"
                              else "") + "]"
    if r.get("priced_as"):
        line += f" (priced as {r['priced_as']})"
    return line


def score_line(row: ListingAnalysis) -> str:
    """"78/100: ~$210 an hour (about $1,500 cautious profit for ~7 h with
    selling); bolt-on parts, 2 jobs" plus any penalty, from the stored parts."""
    d = row.result
    parts = (d.get("_computed") or {}).get("score_parts") or {}
    line = f"{(row.score or 0):.0f}/100"
    if parts.get("out"):
        return f"{line}: ruled out, {parts['out']}"
    if parts.get("rate") is not None and parts.get("profit") is not None:
        hours = (parts.get("hours") or 0) + fixer_rules.SELL_HOURS
        line += (f": ~{_money(parts['rate'])} an hour (about {_money(parts['profit'])} "
                 f"cautious profit for ~{hours:.0f} h with selling)")
    job = d.get("job_type")
    if job:
        jobs = d.get("job_count")
        line += f"; {fixer_rules.JOB_LABEL.get(job, job)}"
        if isinstance(jobs, (int, float)) and jobs > 1:
            line += f", {int(jobs)} jobs"
    if parts.get("notes"):
        line += "; " + "; ".join(parts["notes"])
    return line


def _prospect_item(row: ListingAnalysis, images: dict | None = None) -> tuple[str, str]:
    """(html, text) for one analysed prospect, Facebook or auction. With an
    ``images`` dict, the cover photo is added to it and shown inline."""
    esc = _html.escape
    listing, d = row.listing, row.result
    comp = d.get("_computed") or {}
    is_auction = row.kind == AUCTION_KIND
    basis = d.get("resale_basis", "model_estimate")
    basis_txt = (f"comparables, n={comp.get('comps_n', 0)}" if basis == "comparables"
                 else f"model estimate, no market data (n={comp.get('comps_n', 0)})")
    repairs = "\n".join(_repair_line(r) for r in d.get("repairs") or [] if isinstance(r, dict))
    if comp.get("rego"):
        repairs += (("\n" if repairs else "") + f"- Registration, {REGO_LABEL}: "
                    f"{_range(*comp['rego'])} [unregistered; the resale comparables are registered]")
    rep_lo, rep_hi = ((comp["repair_low"], comp["repair_high"]) if "repair_low" in comp
                      else (d.get("repair_cost_low"), d.get("repair_cost_high")))
    flags = [str(f) for f in (d.get("red_flags") or []) + (d.get("trust_flags") or [])]
    url = listing_url(listing)
    facts = [("Score", score_line(row))]
    if is_auction:
        ends = brisbane_time(listing.auction_end) if listing.auction_end else "unknown"
        if listing.auction_end and listing.auction_ends_in:
            ends += f" ({listing.auction_ends_in})"
        pct = round(100 * (comp.get("premium_pct") or 0))
        facts += [("Auction", f"{listing.source_label}, ends {ends}"),
                  ("Public price", _ref_text(comp.get("ref_price"), comp.get("ref_kind"), listing)),
                  ("Max bid", f"{_money(comp.get('max_bid'))} (leaves about "
                              f"{_money(comp.get('target_profit'))} profit; ~{pct}% fees on top)"),
                  ("Break-even bid", f"{_money(comp.get('break_even_worst'))} at the worst-case figures"),
                  ("Damage", listing.damage or "not stated"),
                  ("Write-off", listing.wovr or "not stated")]
    facts += [("Fault", d.get("fault_summary") or ""),
              ("Repairs", repairs or "none listed"),
              ("Repair cost", _range(rep_lo, rep_hi) + (" incl. rego" if comp.get("rego") else "")),
              ("Resale", f"{_range(d.get('resale_low'), d.get('resale_high'))} ({basis_txt})"),
              *_evidence_facts(comp)]
    if not is_auction and d.get("dummy_price") == "unsure":
        facts.append(("Price check", "may not be the real price: "
                      + (d.get("dummy_price_reason") or "the model was unsure")))
    if not is_auction:
        facts.append(("Margin", _range(comp.get("margin_low"), comp.get("margin_high"))))
    facts += [("Hidden damage risk", d.get("hidden_damage_risk") or "unknown"),
              ("Confidence", d.get("confidence") or "unknown")]
    if row.model and row.model != claude_cli.DEFAULT_MODEL:
        facts.append(("Analysed by", f"{row.model} (backlog overflow)"))
    facts_html = "".join(
        f"<tr><td style='color:#666;padding:1px 12px 1px 0;vertical-align:top'>{esc(k)}</td><td>{esc(str(v)).replace(chr(10), '<br>')}</td></tr>"
        for k, v in facts)
    flags_html = ("<p style='margin:6px 0 0;color:#a33'><b>Flags:</b> "
                  + esc("; ".join(flags)) + "</p>") if flags else ""
    where = listing.location_text or ("unknown yard" if is_auction else "unknown location")
    headline = (_ref_text(comp.get("ref_price"), comp.get("ref_kind"), listing) if is_auction
                else _money(listing.price_amount))
    cid = photos.attach(images, listing)
    photo = (f"<a href='{esc(url, quote=True)}'><img src='cid:{cid}' alt='' width='480' "
             "style='display:block;max-width:100%;height:auto;border-radius:4px;margin:0 0 8px'>"
             "</a>") if cid else ""
    html = ("<div style='border:1px solid #ddd;border-radius:6px;padding:12px;margin:0 0 14px'>"
            f"{photo}<div style='font-size:16px;font-weight:bold'><a href='{esc(url, quote=True)}'>{esc(listing.title or '(untitled)')}</a></div>"
            f"<div style='color:#444;margin:2px 0 8px'>{esc(headline)} &middot; {esc(where)}</div>"
            f"<table style='font-size:14px;border-collapse:collapse'>{facts_html}</table>"
            f"<p style='margin:8px 0 0'>{esc(d.get('summary') or '')}</p>{flags_html}</div>")
    text = (f"{listing.title or '(untitled)'}\n  {headline} - {where}\n  {url}\n"
            + "".join(f"  {k}: {str(v).replace(chr(10), chr(10) + '    ')}\n" for k, v in facts)
            + f"  {d.get('summary') or ''}\n"
            + (f"  Flags: {'; '.join(flags)}\n" if flags else ""))
    return html, text


def _watch_item(row: ListingAnalysis) -> tuple[str, str]:
    esc = _html.escape
    listing = row.listing
    ends = brisbane_time(listing.auction_end) if listing.auction_end else "end unknown"
    bits = [listing.source_label, listing.formatted_price or "no price shown",
            listing.location_text or "unknown yard", f"ends {ends}"]
    if listing.damage:
        bits.append(f"damage: {listing.damage}")
    if listing.wovr:
        bits.append(listing.wovr)
    url = listing_url(listing)
    html = (f"<li><a href='{esc(url, quote=True)}'>{esc(listing.title or '(untitled)')}</a>"
            f" &middot; {esc(' · '.join(bits))}</li>")
    text = f"  {listing.title or '(untitled)'} - {' - '.join(bits)}\n    {url}\n"
    return html, text


def build_digest(new: list[ListingAnalysis], still: list[ListingAnalysis],
                 auction_new: list[ListingAnalysis] | None = None,
                 watch_new: list[ListingAnalysis] | None = None,
                 images: dict | None = None) -> tuple[str, str, str]:
    """(subject, html, text): new Facebook prospects ranked, new auction
    prospects ranked, every new Skyline/MX-5 at auction, then a short
    still-available list."""
    esc = _html.escape
    auction_new, watch_new = auction_new or [], watch_new or []
    n, a, w = len(new), len(auction_new), len(watch_new)
    plural = lambda k, word: f"{k} {word}{'s' if k != 1 else ''}"
    parts = []
    if n or not (a or w):
        parts.append(f"{plural(n, 'new car')} in Brisbane")
    if a:
        parts.append(f"{a} at auction")
    if w:
        parts.append(f"{plural(w, 'Skyline/MX-5')} listed at auction")
    subject = "Fixer prospects: " + ", ".join(parts)

    html_parts, text_parts = [], []
    if new:
        items = [_prospect_item(r, images) for r in new]
        if a or w:
            html_parts.append("<h3 style='margin:18px 0 6px'>Facebook Marketplace</h3>")
            text_parts.append("== Facebook Marketplace ==\n")
        html_parts += [h for h, _ in items]
        text_parts.append("\n".join(t for _, t in items))
    if auction_new:
        note = ("QLD auction lots, salvage and clean. No asking price: the max bid is worked out "
                "from resale minus repairs, with fees on top. Pickles never shows bids publicly.")
        items = [_prospect_item(r, images) for r in auction_new]
        html_parts.append("<h3 style='margin:18px 0 6px'>At auction</h3>"
                          f"<p style='color:#666;margin:0 0 10px'>{esc(note)}</p>")
        html_parts += [h for h, _ in items]
        text_parts.append("== At auction ==\n" + note + "\n\n" + "\n".join(t for _, t in items))
    if watch_new:
        items = [_watch_item(r) for r in watch_new]
        html_parts.append("<h3 style='margin:18px 0 6px'>Interesting at auction: Skylines and MX-5s</h3>"
                          "<p style='color:#666;margin:0 0 10px'>Every one listed at any auction "
                          "house in Australia, whatever its condition. Not analysed.</p><ul>"
                          + "".join(h for h, _ in items) + "</ul>")
        text_parts.append("== Interesting at auction: Skylines and MX-5s ==\n"
                          + "".join(t for _, t in items))

    still_html = still_text = ""
    if still:
        lines = [(r.listing.title or "(untitled)", _money(r.listing.price_amount),
                  f"{r.score or 0:.0f}", listing_url(r.listing)) for r in still]
        still_html = ("<h3 style='margin:18px 0 6px'>Still available from earlier</h3><ul>"
                      + "".join(f"<li><a href='{esc(u, quote=True)}'>{esc(t)}</a> &middot; {esc(p)} &middot; score {s}</li>"
                                for t, p, s, u in lines) + "</ul>")
        still_text = ("\nStill available from earlier:\n"
                      + "".join(f"  {t} - {p} - score {s}\n    {u}\n" for t, p, s, u in lines))

    body = ("<html><body style='font-family:Arial,Helvetica,sans-serif;max-width:680px'>"
            f"<h2 style='margin:0 0 4px'>{esc(subject)}</h2>"
            "<p style='color:#666;margin:0 0 14px'>Ranked by profit for the work: cautious profit "
            "per hour, with Japanese makes (and BMWs from 2009) preferred. Judged from photos and "
            "text by an AI model; resale uses real comparable listings where any exist. Inspect "
            "before you buy.</p>" + "".join(html_parts) + still_html + "</body></html>")
    text = (subject + "\n\n" + "\n".join(text_parts) + still_text
            + "\nJudged by an AI model; inspect before you buy.\n")
    return subject, body, text


def _live_lot():
    """SQL condition: the row's listing is a lot still open for bidding."""
    now = utcnow()
    return db.and_(Listing.is_active.is_(True), Listing.is_sold.is_(False),
                   db.or_(Listing.auction_end.is_(None), Listing.auction_end > now))


def notify_pending(watch_only: bool = False, facebook: bool = True) -> dict:
    """Email new prospects (Facebook and auction, ranked), new Skylines/MX-5s
    at auction, plus the earlier Facebook prospects still on the market.

    Sent only when there is something NEW: re-mailing an unchanged shortlist
    every six hours would train the owner to ignore it. ``notified_at`` is set
    only when the mailer reports a real send or a dry-run write. An auction lot
    that closed before it could be emailed is simply never sent. A Facebook car
    whose price is now a fake one is left out of both lists, unsent, until the
    seller shows a real price. Nor is a car or lot scoring under
    FIXER_MIN_SCORE, nor a lot past the resale or max-bid caps. ``watch_only``
    (the fixer report switched off): just the new Skylines/MX-5s at auction.
    Without ``facebook`` (quiet hours) no Facebook car is sent or checked: they
    stay queued for the next run.
    """
    def pending(kind):
        return (ListingAnalysis.query.join(Listing, Listing.fb_id == ListingAnalysis.listing_id)
                .filter(ListingAnalysis.kind == kind, ListingAnalysis.status == "ok",
                        ListingAnalysis.is_match.is_(True)))

    live = pending(KIND).filter(Listing.is_active.is_(True), Listing.is_sold.is_(False),
                                ListingAnalysis.score >= min_score())
    new = [r for r in live.filter(ListingAnalysis.notified_at.is_(None)).order_by(
        ListingAnalysis.score.desc()).all() if not has_fake_price(r.listing)]
    auction_new = [r for r in pending(AUCTION_KIND)
                   .filter(_live_lot(), ListingAnalysis.notified_at.is_(None),
                           ListingAnalysis.score >= min_score())
                   .order_by(ListingAnalysis.score.desc()).all()
                   if not resale_over_cap(r) and not bid_over_cap(r)]
    watch_new = (pending(WATCH_KIND).filter(_live_lot(), ListingAnalysis.notified_at.is_(None))
                 .order_by(Listing.auction_end.asc()).all())
    if watch_only:
        new, auction_new = [], []
    if not facebook:
        new = []
    # Check the Facebook cars are still for sale right before mailing them: one
    # can sell between being found and the end of a long analysis run.
    detail.confirm_live([r.listing for r in new])
    new = [r for r in new if detail.still_for_sale(r.listing)]
    if not (new or auction_new or watch_new):
        return {"new": 0, "auction": 0, "watch": 0, "emailed": False, "paths": {}, "error": None}
    still = [] if (watch_only or not facebook) else [
        r for r in live.filter(ListingAnalysis.notified_at.isnot(None))
        .order_by(ListingAnalysis.score.desc()).all()
        if not has_fake_price(r.listing)][:STILL_AVAILABLE_SHOWN]
    detail.confirm_live([r.listing for r in still])
    still = [r for r in still if detail.still_for_sale(r.listing)]

    images: dict = {}
    subject, body_html, body_text = build_digest(new, still, auction_new, watch_new, images)
    outcome = mailer.send(subject, body_html, body_text, images)
    delivered = outcome["sent"] or outcome["dry_run"]
    if delivered:
        now = utcnow()
        for row in (*new, *auction_new, *watch_new):
            row.notified_at = now
        db.session.commit()
    return {"new": len(new), "auction": len(auction_new), "watch": len(watch_new),
            "still": len(still), "emailed": delivered, "dry_run": outcome["dry_run"],
            "paths": outcome["paths"], "error": outcome["error"]}


# ── Re-scoring stored analyses ────────────────────────────────────────────────
BACKFILL_SCHEMA = {
    "type": "object",
    "properties": {"job_type": {"type": "string", "enum": fixer_rules.JOB_TYPES},
                   "job_count": _NUM, "work_hours_low": _NUM, "work_hours_high": _NUM},
    "required": ["job_type", "job_count", "work_hours_low", "work_hours_high"],
    "additionalProperties": False,
}


def backfill_model() -> str:
    return os.environ.get("FIXER_BACKFILL_MODEL") or "claude-haiku-5-5"


def build_backfill_prompt(row: ListingAnalysis) -> str:
    """Text only: the stored analysis of a car, for the job questions it was
    analysed before being asked."""
    d, listing = row.result, row.listing
    repairs = "\n".join(_repair_line(r) for r in d.get("repairs") or []
                        if isinstance(r, dict))
    return f"""An earlier analysis of a car for sale is below. Classify the work it needs.

{JOB_RULES}

THE CAR: {listing.year or ""} {make_of(listing) or ""} {listing.model or ""} ({listing.title or "untitled"}), transmission {listing.transmission or "not stated"}
Fault: {d.get("fault_summary") or "not stated"}
Repairs:
{repairs or "none listed"}
Summary: {d.get("summary") or ""}"""


def _stored_score(row: ListingAnalysis) -> tuple[float, dict]:
    return _score(row.result, row.listing, row.kind == AUCTION_KIND)


def rescore_row(row: ListingAnalysis) -> None:
    data = row.result
    computed = data.setdefault("_computed", {})
    if "score_parts" not in computed:          # first time under these rules
        computed["score_before_rules"] = row.score
    _refresh_costs(data, row.listing, row.kind == AUCTION_KIND)
    row.score, parts = _score(data, row.listing, row.kind == AUCTION_KIND)
    data["_computed"]["score_parts"] = parts
    row.result_json = json.dumps(data, separators=(",", ":"))


def backfill_and_rescore(limit: int | None = None) -> dict:
    """Ask the cheap model the job questions for stored matches that predate
    them (live listings only, text only, no photos), then re-score every stored
    fixer analysis with the current rules. No new photo analysis. Needs the
    scrape lock (runner job 'fixer-rescore'); stops at a usage limit."""
    stats = {"backfilled": 0, "backfill_errors": 0, "rescored": 0, "cost_usd": 0.0}
    rows = (ListingAnalysis.query.join(Listing, Listing.fb_id == ListingAnalysis.listing_id)
            .filter(ListingAnalysis.kind.in_([KIND, AUCTION_KIND]),
                    ListingAnalysis.status == "ok")
            .all())
    todo = [r for r in rows if r.is_match and r.listing.is_active and not r.listing.is_sold
            and not (r.result or {}).get("job_type")]
    if limit is not None:
        todo = todo[:limit]
    stats["to_backfill"] = len(todo)
    if not claude_pause.start_of_run(stats):
        for i, row in enumerate(todo, 1):
            outcome = claude_cli.analyse(build_backfill_prompt(row), [], BACKFILL_SCHEMA,
                                         model=backfill_model())
            stats["cost_usd"] += outcome.get("cost_usd") or 0.0
            if claude_pause.handle_outcome(outcome, stats):
                break
            if outcome.get("ok"):
                data = row.result
                data.update(outcome["data"])
                data["_job_backfilled"] = True
                row.result_json = json.dumps(data, separators=(",", ":"))
                stats["backfilled"] += 1
            else:
                stats["backfill_errors"] += 1
            if i % 25 == 0:
                db.session.commit()
                logger.info("Job backfill: %d of %d", i, len(todo))
        db.session.commit()
    for row in rows:
        rescore_row(row)
        stats["rescored"] += 1
    db.session.commit()
    logger.info("Fixer re-score: %s", stats)
    return stats


def preview(limit: int = 30) -> dict:
    """What the report WOULD send if every live prospect were new: the best
    ``limit`` Facebook cars and auction lots at or above FIXER_MIN_SCORE, as a
    dry-run email in the outbox (never sent), plus the ranked rows with their
    score before these rules. For judging a scoring change."""
    def live(kind, cond):
        return (ListingAnalysis.query.join(Listing, Listing.fb_id == ListingAnalysis.listing_id)
                .filter(ListingAnalysis.kind == kind, ListingAnalysis.status == "ok",
                        ListingAnalysis.is_match.is_(True), cond,
                        ListingAnalysis.score >= min_score())
                .order_by(ListingAnalysis.score.desc()))
    new = [r for r in live(KIND, db.and_(Listing.is_active.is_(True),
                                         Listing.is_sold.is_(False))).all()
           if not has_fake_price(r.listing)][:limit]
    lots = [r for r in live(AUCTION_KIND, _live_lot()).all()
            if not resale_over_cap(r) and not bid_over_cap(r)][:limit]
    images: dict = {}
    subject, body_html, body_text = build_digest(new, [], lots, [], images)
    paths = mailer._write_outbox("PREVIEW " + subject, body_html, body_text, images)["paths"]
    rows = [(r.score, (r.result.get("_computed") or {}).get("score_before_rules"),
             r.listing.title, r.listing.price_amount, score_line(r)) for r in (*new, *lots)]
    return {"facebook": len(new), "auction": len(lots), "paths": paths, "rows": rows}


# ── The job ───────────────────────────────────────────────────────────────────
def _log_failure(listing: Listing, row: ListingAnalysis, what: str) -> None:
    logger.warning("%s analysis failed for %s (attempt %d): %s",
                   what, listing.fb_id, row.attempts, row.error)


# How many candidates without real prices a run walks past, per analysis it
# may make, before giving up: each costs a pricing lookup (and maybe a search).
NO_PRICES_FACTOR = 5

# When this run stops starting analyses (set by main). systemd kills the report
# at 2 hours (TimeoutStartSec) and a killed run emails nothing; the 07:00 MX-5
# report also gives up after waiting an hour for the lock.
_deadline: datetime | None = None


def run_minutes() -> float:
    """FIXER_RUN_MINUTES (75): after this many minutes the report starts no new
    analysis and sends what it has. The rest wait for the next run."""
    try:
        return max(1.0, float(os.environ.get("FIXER_RUN_MINUTES", 75)))
    except (TypeError, ValueError):
        return 75.0


def _out_of_time(stats: dict) -> bool:
    if _deadline is not None and utcnow() >= _deadline:
        stats["out_of_time"] = True
        return True
    return False


def _analyse_facebook(candidates: list[Listing], stats: dict) -> bool:
    """Facebook prospects, best pre-score first: the first FIXER_MAX_PER_RUN on
    the primary model, then up to FIXER_OVERFLOW_MAX_PER_RUN more on the
    overflow model when candidates are still waiting. Returns True if a usage
    limit / logged-out CLI / overload stopped the run."""
    primary = max_per_run()
    cap = primary + overflow_max_per_run()
    # A prospect can turn out unsuitable only AFTER enrichment (no make, say), so
    # walk down the ranking until the cap of real analyses is met, bounding the
    # extra page fetches this can cost.
    attempts_left = cap * 3
    for listing in candidates:
        done = stats["analysed"] + stats["errors"]
        if (done >= cap or attempts_left <= 0 or stats["no_prices"] >= cap * NO_PRICES_FACTOR
                or _out_of_time(stats)):
            break
        # No real prices, no analysis: the resale would be the model's guess and
        # the car is never a prospect (fixer_rules.unpriced). It stays a
        # candidate, for a later run once its model has been searched.
        est = get_comps(listing)
        if est is None:
            stats["no_prices"] += 1
            continue
        attempts_left -= 1
        # Enrich first and re-check the shape: a make or description only known
        # after the page fetch can show this isn't a car, before we pay to
        # download its gallery or call the model.
        if not galleries.enrich(listing) or not is_prospect_shape(listing):
            stats["skipped"] += 1
            continue
        photos = galleries.prepare_photos(listing, max_photos())
        if not listing.is_active:
            stats["skipped"] += 1
            continue
        auction = get_auction_sold(listing)
        last_bids = get_last_bids(listing)
        model = model_for(done, primary)
        outcome = claude_cli.analyse(build_prompt(listing, est, auction, last_bids), photos,
                                     FB_SCHEMA, model=model)
        stats["cost_usd"] += outcome.get("cost_usd") or 0.0
        # A usage limit / logged-out CLI / overload is not this listing's fault:
        # leave its row untouched (no attempt, no error) and stop the run.
        if claude_pause.handle_outcome(outcome, stats):
            return True
        row = record_analysis(listing, outcome, len(photos), est, auction,
                              last_bids=last_bids, model=model)
        if row.status == "ok":
            stats["analysed"] += 1
            stats["overflow_analysed"] += int(done >= primary)
            stats["new_matches"] += int(row.is_match)
        else:
            stats["errors"] += 1
            _log_failure(listing, row, "Fixer")
    return False


def _analyse_auctions(candidates: list[Listing], stats: dict) -> bool:
    """QLD auction lots, ending soonest first: FIXER_AUCTION_MAX_PER_RUN on the
    primary model, then FIXER_AUCTION_OVERFLOW_MAX_PER_RUN more on the overflow
    model. Same pause rule as :func:`_analyse_facebook`."""
    a = stats["auction"]
    primary = auction_max_per_run()
    cap = primary + auction_overflow_cap(candidates)
    a["cap"] = cap
    for listing in candidates:
        done = a["analysed"] + a["errors"]
        if done >= cap or _out_of_time(stats):
            break
        # Comparables searched for just now can show a lot is out of reach that
        # the candidate filter had no data on: find out before paying for a call.
        est = get_comps(listing)
        if est is None:                      # no real prices: see _analyse_facebook
            a["no_prices"] += 1
            if a["no_prices"] >= cap * NO_PRICES_FACTOR:
                break
            continue
        if _too_valuable(listing, lambda _: est.get("median")):
            a["skipped"] += 1
            continue
        photos = galleries.prepare_photos(listing, max_photos())
        if not listing.is_active:
            a["skipped"] += 1
            continue
        auction = get_auction_sold(listing)
        last_bids = get_last_bids(listing)
        model = model_for(done, primary)
        outcome = claude_cli.analyse(build_auction_prompt(listing, est, auction, last_bids),
                                     photos, SCHEMA, model=model)
        stats["cost_usd"] += outcome.get("cost_usd") or 0.0
        if claude_pause.handle_outcome(outcome, stats):
            return True
        row = record_analysis(listing, outcome, len(photos), est, auction,
                              last_bids=last_bids, kind=AUCTION_KIND, model=model)
        if row.status == "ok":
            a["analysed"] += 1
            a["overflow_analysed"] += int(done >= primary)
            a["new_matches"] += int(row.is_match)
        else:
            a["errors"] += 1
            _log_failure(listing, row, "Auction fixer")
    return False


def refresh_searches() -> dict:
    """Before the report: search the Fixer Cars terms now, from the category's
    own anchor, so the report judges listings found minutes ago rather than
    whenever the rotation last reached them. Outside the sweep's daily
    allowance; logged out, with a logged-in look deeper only where a first page
    was full of new listings (search.refresh). Skipped while the fixer report is
    switched off. Called by runner.py as the 'fixers_refresh' step."""
    from .. import report_toggles
    from ..scrapers import search as fb_search
    cat = _fixer_category()
    if not report_toggles.enabled("fixers") or cat is None or not cat.enabled:
        return {"pairs": 0, "seen": 0, "new": 0}
    anchors = fb_search._category_locations(cat, [])
    triples = [(cat, term, anchor) for anchor in anchors for term in cat.searchable_terms]
    return fb_search.refresh([], triples)


def main() -> dict:
    """One report run. Called by runner.py as the 'fixers_report' step, so it
    holds the scrape lock for every Facebook request it makes."""
    stats = {"candidates": 0, "analysed": 0, "errors": 0, "skipped": 0, "no_prices": 0,
             "new_matches": 0,
             "overflow_analysed": 0, "cost_usd": 0.0,
             "auction": {"candidates": 0, "analysed": 0, "errors": 0, "skipped": 0, "no_prices": 0,
                         "new_matches": 0, "overflow_analysed": 0}}
    from .. import report_toggles
    if not report_toggles.enabled("fixers"):
        # Switched off: only the Skyline/MX-5 auction watch list (no CLI calls).
        stats["switched_off"] = True
        stats["watch_added"] = record_watch_lots()
        mail = notify_pending(watch_only=True)
        stats["emailed_watch"] = mail.get("watch", 0) if mail["emailed"] else 0
        stats["email_paths"] = mail["paths"]
        if mail["error"]:
            stats["email_error"] = mail["error"]
        logger.info("Fixer report switched off: watch list only, +%d, %d emailed",
                    stats["watch_added"], stats["emailed_watch"])
        return stats
    started = utcnow()
    # Quiet hours (pacing.py): no Facebook request, so this run does auction
    # lots only; Facebook prospects wait for the next run.
    facebook = not pacing.quiet_now()
    stats["recheck"] = (recheck_shortlist() if facebook
                        else {"checked": 0, "gone": 0, "sold": 0, "price_changes": 0})
    if not facebook:
        stats["quiet"] = True

    # Paused (usage limit, logged out, overloaded): no CLI calls at all this
    # run, but the recheck above, the watch list and the digest below need no
    # CLI, so they run.
    paused = claude_pause.start_of_run(stats)

    global _deadline
    _deadline = started + timedelta(minutes=run_minutes())
    pricing = _load_pricing()
    try:
        # One comparables pool for the whole run, reloaded only after a search
        # adds listings: loading it takes seconds and every car needs it.
        with (pricing.cached_pool() if pricing is not None else contextlib.nullcontext()):
            candidates = [] if (paused or not facebook) else find_candidates()
            stats["candidates"] = len(candidates)
            stopped = paused or _analyse_facebook(candidates, stats)

            auction_candidates = [] if stopped else find_auction_candidates()
            stats["auction"]["candidates"] = len(auction_candidates)
            if not stopped:
                _analyse_auctions(auction_candidates, stats)
                a = stats["auction"]
                a["left_waiting"] = max(0, len(auction_candidates) - a["analysed"] - a["errors"]
                                        - a["skipped"])
    finally:
        _deadline = None
    if stats.get("out_of_time"):
        logger.warning("Fixer report: stopped analysing after %.0f minutes; the rest wait "
                       "for the next run", run_minutes())

    stats["watch_added"] = record_watch_lots()

    mail = notify_pending(facebook=facebook)
    stats["emailed_new"] = mail["new"] if mail["emailed"] else 0
    stats["emailed_auction"] = mail.get("auction", 0) if mail["emailed"] else 0
    stats["emailed_watch"] = mail.get("watch", 0) if mail["emailed"] else 0
    stats["email_paths"] = mail["paths"]
    if mail["error"]:
        stats["email_error"] = mail["error"]
    a = stats["auction"]
    logger.info("Fixer report: %d candidate(s), %d analysed (%d on %s), %d error(s), %d skipped, "
                "%d new prospect(s); auctions: %d candidate(s), %d analysed (%d on %s), "
                "%d new, %d left waiting; watch +%d; emailed %d/%d/%d; "
                "rechecked %d (%d gone, %d sold), $%.2f",
                stats["candidates"], stats["analysed"], stats["overflow_analysed"],
                overflow_model(), stats["errors"], stats["skipped"], stats["new_matches"],
                a["candidates"], a["analysed"], a["overflow_analysed"], overflow_model(),
                a["new_matches"], a.get("left_waiting", 0), stats["watch_added"],
                stats["emailed_new"],
                stats["emailed_auction"], stats["emailed_watch"], stats["recheck"]["checked"],
                stats["recheck"]["gone"], stats["recheck"]["sold"], stats["cost_usd"])
    return stats
