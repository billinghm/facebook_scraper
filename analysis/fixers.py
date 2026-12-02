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
import os
import re
from datetime import timedelta

from ..db_instance import db
from ..logging_setup import logger
from ..models import (SOURCE_FACEBOOK, VEHICLE_CATEGORY_ID, Listing, ListingAnalysis,
                      PriceHistory, SearchCategory, utcnow)
from ..notify import mailer
from ..scrapers import detail
from . import claude_cli, claude_pause, galleries

KIND = "fixer"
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

_NUM = {"type": "number"}
_STR = {"type": "string"}
SCHEMA = {
    "type": "object",
    "properties": {
        "fault_summary": _STR,
        "repairs": {"type": "array", "items": {
            "type": "object",
            "properties": {"item": _STR, "parts_cost_low": _NUM, "parts_cost_high": _NUM,
                           "difficulty": {"type": "string", "enum": DIFFICULTY}},
            "required": ["item", "parts_cost_low", "parts_cost_high", "difficulty"],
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
    },
    "required": ["fault_summary", "repairs", "repair_cost_low", "repair_cost_high",
                 "resale_low", "resale_high", "resale_basis", "margin_low", "margin_high",
                 "hidden_damage_risk", "trust_flags", "red_flags", "verdict", "summary",
                 "confidence"],
    "additionalProperties": False,
}


# ── Knobs (read at call time) ─────────────────────────────────────────────────
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def max_price() -> int:
    return _env_int("FIXER_MAX_PRICE", 6000)


def max_per_run() -> int:
    """CLI analyses per run. Every one spends the owner's weekly usage."""
    return _env_int("FIXER_MAX_PER_RUN", 30)


def max_photos() -> int:
    return _env_int("FIXER_MAX_PHOTOS", 10)


def recheck_max() -> int:
    """Shortlisted listings re-fetched per run to confirm they're still for sale."""
    return _env_int("FIXER_RECHECK_MAX", 20)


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
    return not (NOT_A_CAR_RE.search(text) or WRECKING_RE.search(text))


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


def needs_analysis(row: ListingAnalysis | None) -> bool:
    if row is None:
        return True
    return row.status == "error" and (row.attempts or 0) < ListingAnalysis.MAX_ATTEMPTS


def _fixer_category() -> SearchCategory | None:
    return SearchCategory.query.filter(
        db.func.lower(SearchCategory.name) == CATEGORY_NAME.lower()).first()


def find_candidates() -> list[Listing]:
    """Every unanalysed prospect, best pre-score first (callers apply the cap)."""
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
    keep = [l for l in rows if is_prospect_shape(l) and needs_analysis(analyses.get(l.fb_id))]
    keep.sort(key=lambda l: (-pre_score(l, now), l.price_amount or 0))
    return keep


# ── Resale evidence ───────────────────────────────────────────────────────────
def _load_pricing():
    """The pricing module, or None if it isn't available (it is built
    separately; the report still works without it, just with no comparables)."""
    try:
        from .. import pricing
        return pricing
    except ImportError:
        return None


def get_comps(listing: Listing) -> dict | None:
    """Real-market comparables for this car, or None if there are none.

    ensure_comps may run a bounded Facebook search, so this needs the scrape
    lock (the report job already holds it). Any failure counts as "no comps"
    rather than failing the analysis.
    """
    pricing = _load_pricing()
    make, model = make_of(listing), listing.model
    if pricing is None or not make or not model:
        return None
    try:
        # Pass the year. Without it, ensure_comps counts every year of the model
        # as comparables, so eight 2018 Jazzes would read as "enough" and skip
        # the search — leaving a 2009 Jazz with nothing to be priced against.
        pricing.ensure_comps(make, model, listing.year, state=STATE)
        est = pricing.estimate_resale(make, model, listing.year, listing.odometer_km,
                                      state=STATE, exclude_fb_id=listing.fb_id)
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
    make, model = make_of(listing), listing.model
    if pricing is None or not make or not model:
        return None
    try:
        summary = pricing.auction_sold_summary(make, model, listing.year)
    except Exception:
        logger.exception("Auction sold lookup failed for %s", listing.fb_id)
        return None
    return summary if summary and summary.get("n") else None


def auction_block(auction: dict | None) -> str:
    """The prompt paragraph for :func:`get_auction_sold`, or "" when empty."""
    pricing = _load_pricing()
    line = pricing.auction_sold_line(auction) if pricing and auction else None
    if not line:
        return ""
    return ("\nAUCTION SOLD PRICES (context only: auction hammer prices, wholesale, mostly "
            "damaged, fleet or repo stock bought by the trade before the buyer's premium; "
            f"NOT comparable to private resale, so do not anchor resale on them): {line}.\n")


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
    return (f"COMPARABLE LISTINGS (real market data, your PRIMARY evidence for resale; "
            f"asking prices run higher than sold prices): {line}.{national_line} Confidence in this "
            f"estimate: {est.get('confidence')}. Anchor resale_low/resale_high on the Brisbane "
            f"price and set resale_basis to \"comparables\".")


# ── The prompt ────────────────────────────────────────────────────────────────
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


def build_prompt(listing: Listing, est: dict | None, auction: dict | None = None) -> str:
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
2. List the repairs needed, each with a parts-cost range in AUD and a difficulty: diy (hand tools, driveway), needs_tools (specialist tools, a hoist, or a few weekends) or workshop (should be done by a professional). Then give the total repair_cost_low and repair_cost_high.
3. Assess hidden-damage risk (low/medium/high): what could be wrong that the seller hasn't said or the photos don't show (flood, structural or accident damage, a blown engine behind a "minor" fault).
4. Estimate the resale value of the car once repaired and registered, then compute the margin: margin_low = resale_low - price - repair_cost_high, margin_high = resale_high - price - repair_cost_low.
5. Look for too-good-to-be-true signals and put them in trust_flags: a new seller account with no ratings and a price well below comparables; placeholder odometer readings (1,234 / 99,999 / 123,456 and the like); "more description in the last photo" or other attempts to move details off the text; a car that looks parked long-term outside (weathering, moss, flat tyres); stock or mismatched photos; a seller asking you to move off Facebook or pay first.
6. Note any write-off or WOVI (written-off vehicle register) implications if mentioned; a statutory write-off can never be re-registered. Put other concerns in red_flags.
7. Give a verdict: strong_buy (clear profit with manageable risk), consider (possible, with caveats) or pass. Keep "summary" to two sentences for the buyer.

{comps_block(est, listing)}
{auction_block(auction)}
THE LISTING:
Title: {listing.title or "(untitled)"}
Price: {_money(listing.price_amount)} (asking)
Location: {listing.location_text or "unknown"}
Vehicle: {specs}
Listed: {listed}
Seller: {seller_line(listing)}
Description:
{description}"""


# ── Verdict and score, in code ────────────────────────────────────────────────
def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def computed_margin(data: dict, price: float | None) -> tuple[float | None, float | None]:
    """Margin range recomputed from the model's own resale and repair figures
    and the real asking price, so an arithmetic slip can't inflate a score.
    Falls back to the model's margins if a figure is missing."""
    resale_lo, resale_hi = _num(data.get("resale_low")), _num(data.get("resale_high"))
    rep_lo, rep_hi = _num(data.get("repair_cost_low")), _num(data.get("repair_cost_high"))
    if None not in (resale_lo, resale_hi, rep_lo, rep_hi, price):
        return resale_lo - price - rep_hi, resale_hi - price - rep_lo
    return _num(data.get("margin_low")), _num(data.get("margin_high"))


def compute_is_match(data: dict) -> bool:
    """On the shortlist unless the model says to pass."""
    return isinstance(data, dict) and data.get("verdict") in ("strong_buy", "consider")


def compute_score(data: dict, price: float | None = None) -> float:
    """0-100 ranking score, computed here rather than asked of the model.

        margin   0-40   EXPECTED margin (midpoint of the range), clamped to
                        $0-$3,000 and scaled linearly
        verdict  0-45   strong_buy 45, consider 20, pass 0
        risk     0-15   hidden-damage risk low 15, medium 7, high 0
        flags    -2 per red flag, at most -10

    Calibrated against the first real runs, where the original formula scored
    every prospect 0-7 and so ranked nothing. Two of its terms were saturated on
    every car: it scored the WORST-case margin, and a non-runner's worst case is
    nearly always a loss, so margin was 0 every time; and the model lists six to
    eight red flags as a matter of thoroughness, so a -5-each penalty hit its
    -20 floor every time. What was left was verdict + risk, and a $1,500 Jazz
    (-$460 to +$1,920) tied a Civic (-$1,800 to +$4,830) on exactly 7.

    The midpoint keeps the upside that a worst case throws away; downside is
    still priced in, through the verdict and the hidden-damage risk, both of
    which the model sets having already weighed its red flags. That is also why
    flags now cost little: counting them heavily would charge the same problem
    twice. An expected-value loss still earns nothing for margin. Recalibrate
    once a few weeks of real runs exist.

    Trust flags are not counted separately: the model is asked to put anything
    serious in red_flags as well. Never raises; the sum is clamped to 0-100.
    """
    if not isinstance(data, dict):
        return 0.0
    margin_low, margin_high = computed_margin(data, price)
    if margin_low is None and margin_high is None:
        expected = 0.0
    elif margin_low is None or margin_high is None:
        expected = margin_low if margin_high is None else margin_high
    else:
        expected = (margin_low + margin_high) / 2
    margin = 40 * max(0.0, min(3000.0, expected)) / 3000.0
    verdict = {"strong_buy": 45, "consider": 20}.get(data.get("verdict"), 0)
    risk = {"low": 15, "medium": 7}.get(data.get("hidden_damage_risk"), 0)
    flags = data.get("red_flags")
    penalty = min(10, 2 * len(flags)) if isinstance(flags, list) else 0
    return round(max(0.0, min(100.0, margin + verdict + risk - penalty)), 1)


def record_analysis(listing: Listing, outcome: dict, photos_used: int,
                    est: dict | None, auction: dict | None = None) -> ListingAnalysis:
    row = ListingAnalysis.query.filter_by(listing_id=listing.fb_id, kind=KIND).first()
    if row is None:
        row = ListingAnalysis(listing_id=listing.fb_id, kind=KIND, attempts=0)
        db.session.add(row)
    row.attempts = (row.attempts or 0) + 1
    row.analysed_at = utcnow()
    row.model = claude_cli.analysis_model()
    row.photos_used = photos_used
    if outcome.get("ok"):
        data = dict(outcome["data"])
        lo, hi = computed_margin(data, listing.price_amount)
        # Keep what the code worked out, and the evidence it was anchored on,
        # next to the model's own answer.
        data["_computed"] = {"margin_low": lo, "margin_high": hi,
                             "comps_n": (est or {}).get("n", 0),
                             "comps_median": (est or {}).get("median"),
                             "comps_national_median": ((est or {}).get("national") or {}).get("median"),
                             "comps_scope": (est or {}).get("scope"),
                             "comps_confidence": (est or {}).get("confidence", "none")}
        if auction:
            data["_computed"]["auction_sold"] = {
                "n": auction.get("n"), "clean": auction.get("clean"),
                "damaged": auction.get("damaged"), "passed_in": auction.get("passed_in")}
        row.status = "ok"
        row.result_json = json.dumps(data, separators=(",", ":"))
        row.is_match = compute_is_match(data)
        row.score = compute_score(data, listing.price_amount)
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


def build_digest(new: list[ListingAnalysis], still: list[ListingAnalysis]) -> tuple[str, str, str]:
    """(subject, html, text): new prospects ranked, then a short still-available list."""
    esc = _html.escape
    n = len(new)
    subject = f"Fixer prospects: {n} new car{'s' if n != 1 else ''} in Brisbane"
    html_items, text_items = [], []
    for row in new:
        listing, d = row.listing, row.result
        comp = d.get("_computed") or {}
        lo, hi = comp.get("margin_low"), comp.get("margin_high")
        basis = d.get("resale_basis", "model_estimate")
        basis_txt = (f"comparables, n={comp.get('comps_n', 0)}" if basis == "comparables"
                     else f"model estimate, no market data (n={comp.get('comps_n', 0)})")
        market = ""
        if comp.get("comps_median") is not None:
            market = f"Brisbane {_money(comp['comps_median'])}"
            if comp.get("comps_national_median") is not None:
                market += f", national {_money(comp['comps_national_median'])}"
            if comp.get("comps_scope"):
                market += f" ({comp['comps_scope']})"
        auction_line = ""
        sold_ctx = comp.get("auction_sold")
        if sold_ctx:
            pr = _load_pricing()
            auction_line = (pr.auction_sold_line(sold_ctx) if pr else None) or ""
        repairs = "; ".join(
            f"{r.get('item')} ({_range(r.get('parts_cost_low'), r.get('parts_cost_high'))}, "
            f"{str(r.get('difficulty', '')).replace('_', ' ')})" for r in d.get("repairs") or [])
        flags = [str(f) for f in (d.get("red_flags") or []) + (d.get("trust_flags") or [])]
        url = listing_url(listing)
        facts = [("Score", f"{row.score:.0f}/100 ({d.get('verdict', '').replace('_', ' ')})"),
                 ("Fault", d.get("fault_summary") or ""),
                 ("Repairs", repairs or "none listed"),
                 ("Repair cost", _range(d.get("repair_cost_low"), d.get("repair_cost_high"))),
                 ("Resale", f"{_range(d.get('resale_low'), d.get('resale_high'))} ({basis_txt})"),
                 *([("Market price", market)] if market else []),
                 *([("Auction sold (wholesale, not comparable)", auction_line)] if auction_line else []),
                 ("Margin", _range(lo, hi)),
                 ("Hidden damage risk", d.get("hidden_damage_risk") or "unknown"),
                 ("Confidence", d.get("confidence") or "unknown")]
        facts_html = "".join(
            f"<tr><td style='color:#666;padding:1px 12px 1px 0;vertical-align:top'>{esc(k)}</td><td>{esc(str(v))}</td></tr>"
            for k, v in facts)
        flags_html = ("<p style='margin:6px 0 0;color:#a33'><b>Flags:</b> "
                      + esc("; ".join(flags)) + "</p>") if flags else ""
        html_items.append(
            "<div style='border:1px solid #ddd;border-radius:6px;padding:12px;margin:0 0 14px'>"
            f"<div style='font-size:16px;font-weight:bold'><a href='{esc(url, quote=True)}'>{esc(listing.title or '(untitled)')}</a></div>"
            f"<div style='color:#444;margin:2px 0 8px'>{esc(_money(listing.price_amount))} &middot; {esc(listing.location_text or 'unknown location')}</div>"
            f"<table style='font-size:14px;border-collapse:collapse'>{facts_html}</table>"
            f"<p style='margin:8px 0 0'>{esc(d.get('summary') or '')}</p>{flags_html}</div>")
        text_items.append(
            f"{listing.title or '(untitled)'}\n  {_money(listing.price_amount)} - "
            f"{listing.location_text or 'unknown location'}\n  {url}\n"
            + "".join(f"  {k}: {v}\n" for k, v in facts)
            + f"  {d.get('summary') or ''}\n"
            + (f"  Flags: {'; '.join(flags)}\n" if flags else ""))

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
            "<p style='color:#666;margin:0 0 14px'>Ranked best first. Judged from photos and text "
            "by an AI model; resale uses real comparable listings where any exist. Inspect "
            "before you buy.</p>" + "".join(html_items) + still_html + "</body></html>")
    text = subject + "\n\n" + "\n".join(text_items) + still_text + "\nJudged by an AI model; inspect before you buy.\n"
    return subject, body, text


def notify_pending() -> dict:
    """Email new prospects (ranked) plus the earlier ones still on the market.

    Sent only when there is something NEW: re-mailing an unchanged shortlist
    every six hours would train the owner to ignore it. ``notified_at`` is set
    only when the mailer reports a real send or a dry-run write.
    """
    live = (ListingAnalysis.query.join(Listing, Listing.fb_id == ListingAnalysis.listing_id)
            .filter(ListingAnalysis.kind == KIND, ListingAnalysis.status == "ok",
                    ListingAnalysis.is_match.is_(True),
                    Listing.is_active.is_(True), Listing.is_sold.is_(False)))
    new = live.filter(ListingAnalysis.notified_at.is_(None)).order_by(
        ListingAnalysis.score.desc()).all()
    if not new:
        return {"new": 0, "emailed": False, "paths": {}, "error": None}
    still = (live.filter(ListingAnalysis.notified_at.isnot(None))
             .order_by(ListingAnalysis.score.desc()).limit(STILL_AVAILABLE_SHOWN).all())

    subject, body_html, body_text = build_digest(new, still)
    outcome = mailer.send(subject, body_html, body_text)
    delivered = outcome["sent"] or outcome["dry_run"]
    if delivered:
        now = utcnow()
        for row in new:
            row.notified_at = now
        db.session.commit()
    return {"new": len(new), "still": len(still), "emailed": delivered,
            "dry_run": outcome["dry_run"], "paths": outcome["paths"], "error": outcome["error"]}


# ── The job ───────────────────────────────────────────────────────────────────
def main() -> dict:
    """One report run. Called by runner.py as the 'fixers_report' step, so it
    holds the scrape lock for every Facebook request it makes."""
    stats = {"candidates": 0, "analysed": 0, "errors": 0, "skipped": 0, "new_matches": 0,
             "cost_usd": 0.0}
    stats["recheck"] = recheck_shortlist()

    # Paused (usage limit, logged out, overloaded): no CLI calls at all this
    # run, but the recheck above and the digest below need no CLI, so they run.
    paused = claude_pause.start_of_run(stats)

    cap = max_per_run()
    candidates = [] if paused else find_candidates()
    stats["candidates"] = len(candidates)
    # A prospect can turn out unsuitable only AFTER enrichment (no make, say), so
    # walk down the ranking until the cap of real analyses is met, bounding the
    # extra page fetches this can cost.
    attempts_left = cap * 3
    for listing in candidates:
        if stats["analysed"] + stats["errors"] >= cap or attempts_left <= 0:
            break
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
        est = get_comps(listing)
        auction = get_auction_sold(listing)
        outcome = claude_cli.analyse(build_prompt(listing, est, auction), photos, SCHEMA)
        stats["cost_usd"] += outcome.get("cost_usd") or 0.0
        # A usage limit / logged-out CLI / overload is not this listing's fault:
        # leave its row untouched (no attempt, no error) and stop the run.
        if claude_pause.handle_outcome(outcome, stats):
            break
        row = record_analysis(listing, outcome, len(photos), est, auction)
        if row.status == "ok":
            stats["analysed"] += 1
            stats["new_matches"] += int(row.is_match)
        else:
            stats["errors"] += 1
            logger.warning("Fixer analysis failed for %s (attempt %d): %s",
                           listing.fb_id, row.attempts, row.error)

    mail = notify_pending()
    stats["emailed_new"] = mail["new"] if mail["emailed"] else 0
    stats["email_paths"] = mail["paths"]
    if mail["error"]:
        stats["email_error"] = mail["error"]
    logger.info("Fixer report: %d candidate(s), %d analysed, %d error(s), %d skipped, "
                "%d new prospect(s), %d emailed, rechecked %d (%d gone, %d sold), $%.2f",
                stats["candidates"], stats["analysed"], stats["errors"], stats["skipped"],
                stats["new_matches"], stats["emailed_new"], stats["recheck"]["checked"],
                stats["recheck"]["gone"], stats["recheck"]["sold"], stats["cost_usd"])
    return stats
