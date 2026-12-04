"""The MX-5 parts report: which listings are selling the panels the owner wants?

The owner drives a blue 1998-2005 (NB) Mazda MX-5 and is hunting four things:
a blue bonnet, a blue driver's-side front guard, a blue driver's-side door, and a
replacement soft top. Facebook's search can find MX-5 listings; it cannot say
whether a wrecker's photo of a door is the right colour or the right side.

So the work is split by who is good at what:

* **Code** does everything deterministic: which listings are candidates, getting
  their photos, the schema the answer must fit, and, importantly, the
  ``is_match`` verdict. The model's job is to *describe* each listing, never to
  decide that the owner should be emailed; the decision is computed here from
  the structured answer, so a chatty or over-optimistic model cannot talk its
  way into an email.
* **The Claude CLI** (analysis/claude_cli.py) is called once per listing, with
  all of its photos, purely for the judgement that needs eyes.

Everything is driven by "what hasn't been analysed yet" (a missing
ListingAnalysis row, or an error row under its retry limit), never by wall-clock
time, because the server running this is not always on. MX5_MAX_PER_RUN caps the
CLI calls per run, since each one spends the owner's weekly usage.
"""
from __future__ import annotations

import html as _html
import json
import os
import re
from datetime import timedelta, timezone

from ..db_instance import db
from ..logging_setup import logger
from ..models import (SOURCE_FACEBOOK, VEHICLE_CATEGORY_ID, CarModel, CategoryTerm, Listing,
                      ListingAnalysis, SearchCategory, SearchLocation, place_key, utcnow)
from ..notify import mailer
from . import claude_cli, claude_pause, galleries, skyline_r33

KIND = "mx5_parts"
# Auction lots are analysed under their own kind: the same schema and verdict, a
# different prompt and email section, and no chance of a Facebook row and an
# auction row ever being confused (retries, notified_at, the digest).
AUCTION_KIND = "mx5_auction"
# Skylines on Marketplace, folded into this email: every new one in these states,
# listed for the owner to see. No CLI call; a row exists only to email it once.
SKYLINE_KIND = "skyline"
SKYLINE_STATES = ("QLD", "NSW", "VIC")
SKYLINE_RE = re.compile(r"\bskyline|\b(?:gts?-?t?)?r3[1-4](?:\b|gt)", re.I)
# The first run finds every Skyline already in the database. Those first seen
# longer ago than this are old news: recorded as sent, not emailed.
SKYLINE_FIRST_RUN_DAYS = 3
# Anchors searched for Skylines before each report. At 500 km these cover
# SKYLINE_STATES (Canberra falls inside Sydney's and Melbourne's circles).
SKYLINE_ANCHORS = ("Brisbane", "Sydney", "Melbourne", "Townsville", "Cairns")
CATEGORY_NAME = "MX-5 Parts"
ANCHOR_NAME = "Brisbane"
RADIUS_KM = 100
STATE = "QLD"

# A listing last seen longer ago than this is a stale row, not a live offer.
FRESH_DAYS = 14

# Facebook search phrases (one query each per rotation, from the one anchor)...
SEARCH_TERMS = ["mx5 wrecking", "mx5 parts", "nb mx5", "mx5 bonnet", "mx5 soft top",
                "mx5 door"]
# ...and the names that only identify. Free: they mine what the searches return.
MATCH_ONLY_TERMS = ["mx-5", "mx5", "miata", "eunos"]

# \b(mx-?5|miata|eunos)\b. The matcher tokenises "MX-5" into "mx" and "5", so a
# fuzzy score treats "MX5" and "MX-5" as different words; a regex does not.
# Newest model year an NB can be. NC (2005-15) and ND (2015+) panels and soft
# tops don't fit one, so a listing KNOWN to be newer isn't worth a CLI call.
MAX_NB_YEAR = 2005

MX5_RE = re.compile(r"\b(mx-?5|miata|eunos)\b", re.I)

LISTING_TYPES = ["wrecking", "parts_listing", "whole_car", "not_mx5", "unclear"]
GENERATIONS = ["NA", "NB", "NC", "ND", "unknown"]
YNU = ["yes", "no", "unknown"]
CONFIDENCE = ["high", "medium", "low"]
RATINGS = ["good", "fair", "poor", "unknown"]
# Bump when the prompt or schema changes in a way that makes older stored answers
# untrustworthy for the verdict. Stored in the result JSON under VERSION_KEY (not
# part of the model's schema); a row without it is version 1. An "ok" row older
# than this is re-analysed once, newest first, within MX5_MAX_PER_RUN.
#   2: per-part condition_rating (the soft top's condition is part of the rule).
ANALYSIS_VERSION = 2
VERSION_KEY = "_analysis_version"
BLUE_PANELS = ("bonnet", "driver_front_guard", "driver_door")

PART_LABELS = {
    "bonnet": "Bonnet",
    "driver_front_guard": "Driver's (right) front guard",
    "driver_door": "Driver's (right) door",
    "soft_top": "Soft top",
}


def _panel_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "available": {"type": "string", "enum": YNU},
            "is_blue": {"type": "boolean"},
            "fits_nb": {"type": "string", "enum": YNU},
            "condition_rating": {"type": "string", "enum": RATINGS},
            "condition": {"type": "string"},
            "evidence": {"type": "string"},
        },
        "required": ["available", "is_blue", "fits_nb", "condition_rating", "condition",
                     "evidence"],
        "additionalProperties": False,
    }


SCHEMA = {
    "type": "object",
    "properties": {
        "listing_type": {"type": "string", "enum": LISTING_TYPES},
        "generation": {"type": "string", "enum": GENERATIONS},
        "body_colour": {"type": "string"},
        "is_blue": {"type": "boolean"},
        "parts": {
            "type": "object",
            "properties": {
                "bonnet": _panel_schema(),
                "driver_front_guard": _panel_schema(),
                "driver_door": _panel_schema(),
                "soft_top": {
                    "type": "object",
                    "properties": {
                        "available": {"type": "string", "enum": YNU},
                        "condition_rating": {"type": "string", "enum": RATINGS},
                        "condition": {"type": "string"},
                        "fits_nb": {"type": "string", "enum": YNU},
                        "evidence": {"type": "string"},
                    },
                    "required": ["available", "condition_rating", "condition", "fits_nb",
                                 "evidence"],
                    "additionalProperties": False,
                },
            },
            "required": ["bonnet", "driver_front_guard", "driver_door", "soft_top"],
            "additionalProperties": False,
        },
        "summary": {"type": "string"},
        "confidence": {"type": "string", "enum": CONFIDENCE},
        "red_flags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["listing_type", "generation", "body_colour", "is_blue", "parts",
                 "summary", "confidence", "red_flags"],
    "additionalProperties": False,
}


# ── Knobs (read at call time, like the scrapers') ─────────────────────────────
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def max_per_run() -> int:
    """CLI analyses per run. Every one spends the owner's weekly usage."""
    return _env_int("MX5_MAX_PER_RUN", 40)


def max_photos() -> int:
    return _env_int("MX5_MAX_PHOTOS", 10)


# ── Part B: the category ──────────────────────────────────────────────────────
def setup_category() -> dict:
    """Create the "MX-5 Parts" category if it doesn't exist; leave it alone if
    it does (the owner may have tuned it in the UI since).

    The anchor is looked up BY NAME rather than by id, because ids differ
    between the dev and server databases. Returns what happened.
    """
    existing = SearchCategory.query.filter(
        db.func.lower(SearchCategory.name) == CATEGORY_NAME.lower()).first()
    if existing:
        # Donor cars are fine for a parts hunt, statutory write-offs included.
        # (Also done once by ensure_schema when the column first appears.)
        fixed = not existing.allow_statutory_wo
        if fixed:
            existing.allow_statutory_wo = True
            db.session.commit()
        return {"created": False, "id": existing.id, "terms": len(existing.terms),
                "allow_statutory_wo_set": fixed}

    anchor = SearchLocation.query.filter(
        db.func.lower(SearchLocation.name) == ANCHOR_NAME.lower()).first()
    if anchor is None:
        raise RuntimeError(f"No anchor named {ANCHOR_NAME!r}; run seed.py or add it first.")

    cat = SearchCategory(
        name=CATEGORY_NAME,
        notes=("Parts for a blue 1998-2005 (NB) Mazda MX-5: bonnet, driver's front "
               "guard, driver's door and soft top. Searches vehicles AND parts."),
        location_id=anchor.id, radius_km=RADIUS_KM,
        fb_scope="vehicles_parts",
        min_price=None, max_price=None,
        enabled=True,
        # Parts are the whole point; the default would hide exactly them.
        exclude_parts=False,
        # A parts hunt wants the donor car whatever its write-off status.
        allow_statutory_wo=True,
    )
    db.session.add(cat)
    db.session.flush()
    for term in SEARCH_TERMS:
        db.session.add(CategoryTerm(category_id=cat.id, term=term, search=True))
    for term in MATCH_ONLY_TERMS:
        db.session.add(CategoryTerm(category_id=cat.id, term=term, search=False))
    db.session.commit()
    return {"created": True, "id": cat.id, "terms": len(SEARCH_TERMS) + len(MATCH_ONLY_TERMS)}


# ── Part D.1: candidates ──────────────────────────────────────────────────────
def mentions_mx5(listing: Listing) -> bool:
    return bool(MX5_RE.search(
        f"{listing.title or ''}\n{listing.description or ''}\n{listing.model or ''}"))


def year_could_fit_nb(listing: Listing) -> bool:
    """False only when the listing's year is known and later than an NB's.

    Unknown year stays in: parts listings rarely carry one, and an unknown is
    not evidence against. Older years stay in too, since NA parts are
    sometimes NB-compatible and the model is asked to say which.
    """
    return listing.year is None or listing.year <= MAX_NB_YEAR


def needs_analysis(row: ListingAnalysis | None) -> bool:
    """True when this listing still wants a (re)try: never analysed, or its last
    attempt errored and it is under the retry limit."""
    if row is None:
        return True
    if row.status == "error":
        return (row.attempts or 0) < ListingAnalysis.MAX_ATTEMPTS
    # An answer from an older prompt/schema is re-done once. A failed re-analysis
    # keeps the old answer (see record_analysis) and records ``error``; it is
    # retried until it has failed MAX_ATTEMPTS times.
    return (row.status == "ok" and analysis_version(row) < ANALYSIS_VERSION
            and (row.error is None or (row.attempts or 0) < ListingAnalysis.MAX_ATTEMPTS))


def analysis_version(row: ListingAnalysis) -> int:
    """The prompt/schema version a stored answer was made with (1 if unstamped)."""
    version = row.result.get(VERSION_KEY)
    return version if isinstance(version, int) else 1


def mx5_places(cat: SearchCategory | None) -> frozenset[str]:
    """The place keys a Facebook MX-5 listing must be in to count as Brisbane.

    The MX-5 Parts category's own admitted places (learned from its Brisbane
    100 km searches), else the pricing module's home area (the category has not
    learned anything yet, or does not exist)."""
    places = cat.allowed_place_keys if cat is not None else frozenset()
    if places:
        return places
    from .. import pricing
    return pricing.home_places()


def kind_for(listing: Listing) -> str:
    """Which report a listing belongs to: auction lots have their own kind so
    their analyses, retries and emails never mix with Facebook's. (Same schema,
    same verdict code; a different prompt, and a different email section.)"""
    return AUCTION_KIND if listing.is_auction else KIND


def find_facebook_candidates() -> list[Listing]:
    """Facebook listings worth a CLI call, newest first: found by the MX-5 Parts
    category's own searches, or matched to the MX-5 model, and in either case
    inside the Brisbane area (see :func:`mx5_places`). The old "any QLD MX-5"
    rule pulled in Yeppoon, Bundaberg and Cairns, which are not a drive."""
    cutoff = utcnow() - timedelta(days=FRESH_DAYS)
    cat = SearchCategory.query.filter(
        db.func.lower(SearchCategory.name) == CATEGORY_NAME.lower()).first()
    mx5 = (CarModel.query.filter(db.func.lower(CarModel.name) == "mx-5").first())

    # OR of the two ways a listing can be "about" this hunt. Either clause may
    # be unavailable (category not seeded, model not in the taxonomy).
    ways = []
    if cat is not None:
        ways.append(Listing.found_via_category_id == cat.id)
    if mx5 is not None:
        ways.append(Listing.car_model_id == mx5.id)
    if not ways:
        return []

    rows = (Listing.query
            .filter(Listing.is_active.is_(True), Listing.is_sold.is_(False),
                    Listing.source == SOURCE_FACEBOOK,
                    Listing.last_seen_at >= cutoff, db.or_(*ways))
            .order_by(Listing.first_seen_at.desc()).all())

    places = mx5_places(cat)
    analyses = {a.listing_id: a for a in ListingAnalysis.query.filter_by(kind=KIND).all()}
    def in_area(l: Listing) -> bool:
        place = place_key(l.location_text)
        if place in places:
            return True
        # The category's own search is Brisbane 100 km server-side, so a hit
        # with no location at all is still one of its hits. A model-matched
        # listing has no such guarantee and must be placed.
        return not place and cat is not None and l.found_via_category_id == cat.id

    return [l for l in rows
            if in_area(l) and mentions_mx5(l)
            and year_could_fit_nb(l) and needs_analysis(analyses.get(l.fb_id))]


def auction_is_live(listing: Listing, now=None) -> bool:
    """Still bid-able: active, not sold, and the auction has not ended (an
    unknown end time counts as live; ingest expires such lots by age)."""
    now = now or utcnow()
    return (listing.is_active is not False and not listing.is_sold
            and (listing.auction_end is None or listing.auction_end > now))


def find_auction_candidates() -> list[Listing]:
    """Auction MX-5 lots, NATIONALLY (auction houses transport, so a Perth yard
    is as good as a Brisbane one), live, NB-compatible by year, not yet analysed.
    Ordered by auction end, soonest first: a lot ending tonight must be judged
    before one ending next week, and may be the only thing the cap leaves room for."""
    now = utcnow()
    cutoff = now - timedelta(days=FRESH_DAYS)
    mx5 = (CarModel.query.filter(db.func.lower(CarModel.name) == "mx-5").first())
    text = [Listing.title.ilike(f"%{w}%") for w in ("mx5", "mx-5", "miata", "eunos")]
    text += [Listing.model.ilike(f"%{w}%") for w in ("mx5", "mx-5", "miata", "eunos")]
    if mx5 is not None:
        text.append(Listing.car_model_id == mx5.id)
    rows = (Listing.query
            .filter(Listing.source != SOURCE_FACEBOOK,
                    Listing.is_active.is_(True), Listing.is_sold.is_(False),
                    Listing.last_seen_at >= cutoff,
                    db.or_(Listing.auction_end > now, Listing.auction_end.is_(None)),
                    db.or_(*text))
            .order_by(Listing.auction_end.asc().nulls_last(), Listing.first_seen_at.desc())
            .all())
    analyses = {a.listing_id: a for a in ListingAnalysis.query.filter_by(kind=AUCTION_KIND).all()}
    return [l for l in rows
            if mentions_mx5(l) and year_could_fit_nb(l) and needs_analysis(analyses.get(l.fb_id))]


def find_candidates(limit: int | None = None) -> list[Listing]:
    """Listings worth spending a CLI call on: Facebook ones (newest first) and
    auction lots (ending soonest first), capped at ``limit`` TOGETHER.

    Auctions are guaranteed up to half the cap: they are few, time-limited and
    often more valuable (a whole car) than a ninth bonnet listing, but a
    backlog of them must not starve Facebook either. Whichever side has less
    than its share hands the unused room to the other.
    """
    facebook = find_facebook_candidates()
    auctions = find_auction_candidates()
    if limit is None:
        return facebook + auctions
    n_auction = min(len(auctions), max(limit // 2, limit - len(facebook)))
    n_facebook = min(len(facebook), limit - n_auction)
    return facebook[:n_facebook] + auctions[:n_auction]


# ── Part D.3: the prompt ──────────────────────────────────────────────────────
CONDITION_GUIDE = """- Give EVERY part a "condition_rating" (and put the reason in "condition", a few words): "good" = usable as-is; "fair" = usable with minor work (e.g. a cloudy plastic rear window, light wear or fading, a small scuff); "poor" = needs replacing or re-skinning (torn or split fabric, a broken or bent frame, missing latches or major pieces, a dented or creased panel); "unknown" = you cannot tell from the photos. Use "unknown" only when the photos really do not show it, and say what is missing."""

SOFT_TOP_GUIDE = """- THE SOFT TOP: colour does not matter for it, so ANY colour of MX-5 being parted out, wrecked or dismantled is a possible source, not only blue ones. For every such car (and for any listing of a whole MX-5 where the seller is selling the roof), check whether a soft top is fitted and judge it from the photos: is it there at all; is the fabric intact (no tears, splits or holes); is the rear window clear, cloudy or torn; does the frame look straight and complete (latches, header rail)? Count it as "available" unless the listing says the roof is sold, not included, or already removed. NA and NB soft tops largely interchange (the frames are shared; the NB later got a glass rear window), so for an NA or NB set fits_nb "yes" (or "unknown" if the year is unclear); NC and ND soft tops do NOT fit an NB, so fits_nb "no"."""


def build_prompt(listing: Listing) -> str:
    price = ("price on enquiry (placeholder price)" if listing.price_is_placeholder
             else (listing.formatted_price or (f"${listing.price_amount:,.0f}"
                                                if listing.price_amount is not None else "not stated")))
    description = (listing.description or "(no description)").strip()[:6000]
    return f"""You are helping a buyer in Australia find parts for their car. Judge the Facebook Marketplace listing below from its photos and text ONLY.

THE BUYER'S CAR: a blue 1998-2005 Mazda MX-5 (the NB generation). Its paint is believed to be Strato Blue, but treat ANY shade of blue as blue.

WHAT THE BUYER WANTS:
1. A bonnet, in blue.
2. The driver's side FRONT GUARD, in blue.
3. The driver's side DOOR, in blue.
4. A replacement SOFT TOP in decent condition (colour irrelevant; from ANY colour of MX-5).

AUSTRALIAN TERMS: cars here are RIGHT-hand drive, so the DRIVER'S side is the RIGHT-hand side of the car (the right when sitting in the driver's seat facing forward). A "fender" is called a "front guard" in Australia.

HOW TO ANSWER:
- Judge only from the photos and the text. If you cannot tell, say "unknown" rather than guess; never assume a part is present or blue because it would be convenient.
- The buyer wants to hear about EVERY blue NB being wrecked or parted out, any shade of blue (light, Strato, navy, dark), whatever side or panels are listed. Set the top-level "is_blue" true if the car being wrecked or parted out, or ANY body panel offered in the listing, is blue of any shade; set "generation" to the generation of that car or those panels.
- "available" means the listing is actually offering that part for sale separately (a wrecking listing offering the car's panels, or a parts listing). A whole car for sale does NOT make its panels "available" unless the seller says they will sell them separately.
- For each part, report whether it is blue (any shade), and whether it would fit an NB MX-5. Parts from the other generations (NA 1989-97, NC 2005-15, ND 2015+) mostly do NOT fit an NB; say so where you can, and state your uncertainty. Soft tops especially vary by generation.
{CONDITION_GUIDE}
{SOFT_TOP_GUIDE}
- Quote or describe your evidence briefly (what you saw in which photo, or which words in the text).
- List red flags: stock photos, a price that is too good to be true, a seller asking to move off Facebook, a wanted ad, a deposit-first request, a part that looks damaged or the wrong side, a listing that is really a different car, and so on.
- "summary" is two sentences at most, for the buyer.

THE LISTING:
Title: {listing.title or "(untitled)"}
Price: {price}
Location: {listing.location_text or "unknown"}
Year (as listed): {listing.year or "not stated"}
Description:
{description}"""


def build_auction_prompt(listing: Listing) -> str:
    """The prompt for an auction lot. Same buyer, same schema, but the thing for
    sale is the WHOLE CAR, so "available" means something different."""
    description = (listing.description or "(no description)").strip()[:6000]
    ends = brisbane_time(listing.auction_end) if listing.auction_end else "unknown"

    def yn(value):
        return "unknown" if value is None else ("yes" if value else "no")

    price = listing.formatted_price or (
        f"${listing.price_amount:,.0f}" if listing.price_amount is not None else "not stated")
    facts = "\n".join(f"{k}: {v}" for k, v in (
        ("Auction house", listing.source_label), ("Title", listing.title or "(untitled)"),
        ("Year (as listed)", listing.year or "not stated"),
        ("Colour (as listed)", listing.colour_ext or "not stated"),
        ("Odometer", f"{listing.odometer_km:,} km" if listing.odometer_km else "not stated"),
        ("Where the car is", listing.location_text or "unknown"),
        ("Current price", f"{price} (an auction price, not an asking price)"),
        ("Auction ends", f"{ends} Brisbane time"),
        ("Damage (per the auction house)", listing.damage or "not stated"),
        ("Write-off status", listing.wovr or "not stated"),
        ("Driveable", yn(listing.driveable)), ("Starts", yn(listing.starts)),
        ("Keys", yn(listing.has_keys))))
    return f"""You are helping a buyer in Australia find parts for their car. Judge the AUCTION LOT below from its photos and text ONLY. The whole car is being sold at auction; the buyer would win the car and take the parts they want off it.

THE BUYER'S CAR: a blue 1998-2005 Mazda MX-5 (the NB generation). Its paint is believed to be Strato Blue, but treat ANY shade of blue as blue.

WHAT THE BUYER WANTS FROM THE CAR:
1. A bonnet, in blue.
2. The driver's side FRONT GUARD, in blue.
3. The driver's side DOOR, in blue.
4. A SOFT TOP in decent condition (colour irrelevant; the car can be any colour).

AUSTRALIAN TERMS: cars here are RIGHT-hand drive, so the DRIVER'S side is the RIGHT-hand side of the car (the right when sitting in the driver's seat facing forward). A "fender" is called a "front guard" in Australia. This lot is a right-hand-drive Australian-delivered car unless the photos suggest otherwise.

HOW TO ANSWER, FOR AN AUCTION LOT:
- For each part, "available" means: the panel (or soft top) is PRESENT on the car and looks undamaged enough to take off and use. Mark it "no" if it is missing, crushed, creased, torn or visibly in the damage zone, and "unknown" if the photos do not let you tell. A whole car IS the source of its panels, so, unlike a wrecker's listing, you do not need the seller to offer them separately.
- "is_blue" for a panel is the colour of THAT panel in the photos. A blue car can have a repainted or replacement panel in another colour; say so in the evidence.
- A soft top is "available" only if the car has a soft (fabric) roof fitted. A hard top only, or a missing soft top, is "no" or "unknown". A fitted but torn, split or mouldy one is "yes" with condition_rating "poor" (the buyer's rule then ignores it).
{CONDITION_GUIDE}
{SOFT_TOP_GUIDE}
- Say where the damage is, from the photos and the auction's damage field, in each part's "evidence" and in "summary", so the buyer can see which panels the damage spares. A statutory write-off is fine for parts (the car just can't be re-registered); mention it as a fact, not a red flag.
- Report whether each part would fit an NB MX-5. Parts from the other generations (NA 1989-97, NC 2005-15, ND 2015+) mostly do NOT fit an NB; state your uncertainty. Set "generation" from the photos and year.
- "listing_type" is "whole_car" for a complete car; use "wrecking" only if the lot is clearly a stripped or shell car sold for parts.
- If you cannot tell, say "unknown" rather than guess; never assume a part is present or blue because it would be convenient.
- List red flags: stock or mismatched photos, a lot that is really a different car, signs of fire, flood or structural damage that make the car a poor donor, and so on.
- "summary" is two sentences at most, for the buyer.

THE LOT:
{facts}
Description:
{description}"""


# ── Part D.5: the deterministic verdict ───────────────────────────────────────
def condition_rating(part: dict) -> str:
    """A part's condition_rating; missing or unrecognised (an older stored
    analysis) counts as "unknown" so old data neither crashes nor mismatches."""
    rating = part.get("condition_rating")
    return rating if rating in RATINGS else "unknown"


def _parts_of(data) -> dict:
    parts = data.get("parts") if isinstance(data, dict) else None
    return parts if isinstance(parts, dict) else {}


def _part(data, name) -> dict:
    part = _parts_of(data).get(name)
    return part if isinstance(part, dict) else {}


def _wanted(data, name) -> bool:
    """Is this one part something the owner wants? Blue panels: available, blue,
    not judged to not fit, not in poor condition. Soft top: available, not judged
    to not fit, and condition good / fair / unknown (never poor: a torn "bad
    cover" is not a replacement). An unknown rating still counts; the owner checks."""
    part = _part(data, name)
    if part.get("available") != "yes" or part.get("fits_nb") == "no":
        return False
    if condition_rating(part) == "poor":
        return False
    return name == "soft_top" or part.get("is_blue") is True


DONOR_TYPES = ("wrecking", "parts_listing")


def is_blue_nb_donor(data) -> bool:
    """A blue NB being wrecked or parted out: the owner wants to see EVERY one,
    whatever the shade of blue and whichever panels happen to be listed, because
    the seller usually has more than the photos show. "Blue" is the model's
    top-level is_blue (the car, or any body panel offered; any shade). A
    generation the model couldn't tell still counts, flagged in the email: a
    blue wreck missed is worse than one to check."""
    if not isinstance(data, dict):
        return False
    return (data.get("listing_type") in DONOR_TYPES
            and data.get("generation") in ("NB", "unknown")
            and data.get("is_blue") is True)


def compute_is_match(data: dict) -> bool:
    """Does this analysis mean the owner should be told?

    A blue NB being wrecked or parted out (:func:`is_blue_nb_donor`), OR
    ``listing_type != not_mx5`` AND ( any of bonnet / driver's guard / driver's
    door is available, blue and not poor, OR a soft top is available and not
    poor ), and in either case the part must not be judged to NOT fit an NB
    ("unknown" still counts: NA and NB soft tops largely interchange, and the
    owner can check). The first real run emailed a blue NA race bonnet that the
    model itself said would not fit, and a torn NA soft top, which is why fit and
    condition are part of the rule. Computed here, in code, from the structured
    answer; a model-supplied "is this a match" would be a second opinion about
    the buyer's wishes, which is not its job.
    Tolerates missing or malformed keys: anything absent counts as "no".
    """
    if not isinstance(data, dict) or data.get("listing_type") == "not_mx5":
        return False
    return is_blue_nb_donor(data) or any(_wanted(data, n) for n in (*BLUE_PANELS, "soft_top"))


def wanted_parts_found(data: dict) -> list[str]:
    """Human labels of the wanted parts that earned the match, for the email.
    The soft top carries its condition rating and the model's condition text."""
    found = []
    if is_blue_nb_donor(data):
        verb = "wrecked" if data.get("listing_type") == "wrecking" else "parted out"
        gen = "NB" if data.get("generation") == "NB" else "MX-5 (generation unclear - check it's an NB)"
        found.append(f"Blue {gen} being {verb}")
    for name in BLUE_PANELS:
        if _wanted(data, name):
            found.append(f"{PART_LABELS[name]} (blue)")
    if _wanted(data, "soft_top"):
        part = _part(data, "soft_top")
        rating = condition_rating(part)
        note = str(part.get("condition") or "").strip()
        label = f"{PART_LABELS['soft_top']} (condition: {rating}"
        if rating == "unknown":
            label += ", can't tell from the photos - check it"
        if note:
            label += f" - {note}"
        found.append(label + ")")
    return found


# ── Part D.2: photos ──────────────────────────────────────────────────────────
def prepare_photos(listing: Listing) -> list[str]:
    """Up to MX5_MAX_PHOTOS local images for this listing; see
    galleries.prepare_photos for how enrichment and the gallery are handled."""
    return galleries.prepare_photos(listing, max_photos())


# ── Storing a result ──────────────────────────────────────────────────────────
def record_analysis(listing: Listing, outcome: dict, photos_used: int) -> ListingAnalysis:
    """Persist one CLI outcome (success or failure) as the listing's analysis row.

    A retry re-uses the existing error row and bumps ``attempts``, which is what
    makes UNIQUE(listing_id, kind) and the three-strikes rule agree.
    """
    kind = kind_for(listing)
    row = ListingAnalysis.query.filter_by(listing_id=listing.fb_id, kind=kind).first()
    if row is None:
        row = ListingAnalysis(listing_id=listing.fb_id, kind=kind, attempts=0)
        db.session.add(row)
    # A stale ok row (older ANALYSIS_VERSION) being re-done: its notified_at is
    # left alone, so a lot already emailed is never emailed again, while one that
    # was not a match and now is has notified_at NULL and is emailed once.
    stale_ok = row.status == "ok" and bool(row.result_json) and row.id is not None
    row.attempts = (row.attempts or 0) + 1
    if outcome.get("ok"):
        if stale_ok:
            row.attempts = 1
        row.analysed_at = utcnow()
        row.model = claude_cli.analysis_model()
        row.photos_used = photos_used
        data = dict(outcome["data"])
        data[VERSION_KEY] = ANALYSIS_VERSION
        row.status = "ok"
        row.result_json = json.dumps(data, separators=(",", ":"))
        row.is_match = compute_is_match(data)
        row.error = None
    elif stale_ok:
        # Keep the old answer (and its match/notified state); just note the failure.
        row.error = outcome.get("error")
    else:
        row.analysed_at = utcnow()
        row.model = claude_cli.analysis_model()
        row.photos_used = photos_used
        row.status = "error"
        row.is_match = False
        row.error = outcome.get("error")
    db.session.commit()
    return row


# ── Skylines ──────────────────────────────────────────────────────────────────
def is_skyline(listing: Listing) -> bool:
    """A whole Skyline up to the owner's year limit (an unknown year counts).
    "R33 GTS-T" without the word counts when the ad is a Nissan."""
    from .fixers import NOT_A_CAR_RE, WATCH_SKYLINE_MAX_YEAR, WRECKING_RE
    title = listing.title or ""
    text = f"{title} {listing.make or ''} {listing.model or ''}"
    if not SKYLINE_RE.search(text):
        return False
    if not re.search(r"skyline|nissan", text, re.I):
        return False
    if listing.year is not None and listing.year > WATCH_SKYLINE_MAX_YEAR:
        return False
    return not (NOT_A_CAR_RE.search(title) or WRECKING_RE.search(title))


def record_skylines(now=None) -> int:
    """A SKYLINE_KIND row for every Marketplace Skyline on sale in
    SKYLINE_STATES that has none yet. The sweep's R33 searches bring in every
    generation, so this needs no search of its own. Returns how many are to be
    emailed."""
    now = now or utcnow()
    known = {a.listing_id for a in ListingAnalysis.query.filter_by(kind=SKYLINE_KIND).all()}
    first_run = not known
    rows = (Listing.query
            .filter(Listing.source == SOURCE_FACEBOOK,
                    Listing.fb_category_id == VEHICLE_CATEGORY_ID,
                    Listing.is_active.is_(True), Listing.is_sold.is_(False),
                    Listing.is_part.is_(False),
                    Listing.location_state.in_(SKYLINE_STATES),
                    Listing.last_seen_at >= now - timedelta(days=FRESH_DAYS))
            .all())
    returned = skyline_r33.returned_ids()
    added = 0
    for listing in rows:
        if listing.fb_id in known or not is_skyline(listing):
            continue
        # A possible R33 is emailed with its rating (skyline_r33), not here,
        # unless the model said it isn't one or it could not be analysed.
        if skyline_r33.looks_r33(listing) and listing.fb_id not in returned:
            continue
        old_news = first_run and (listing.first_seen_at or now) < now - timedelta(
            days=SKYLINE_FIRST_RUN_DAYS)
        db.session.add(ListingAnalysis(
            listing_id=listing.fb_id, kind=SKYLINE_KIND, status="ok", is_match=True,
            attempts=0, analysed_at=now, notified_at=now if old_news else None,
            result_json="{}"))
        added += int(not old_news)
    db.session.commit()
    return added


def _skyline_item(row: ListingAnalysis) -> tuple[str, str]:
    esc = _html.escape
    listing = row.listing
    price = ("price on enquiry" if listing.price_is_placeholder else listing.formatted_price
             or (f"${listing.price_amount:,.0f}" if listing.price_amount is not None else "price n/a"))
    bits = [price, listing.location_text or "unknown location"]
    if listing.odometer_km:
        bits.append(f"{listing.odometer_km:,} km")
    if listing.transmission:
        bits.append(str(listing.transmission).lower())
    url, title = listing_url(listing), listing.title or "(untitled)"
    html = (f"<li><a href='{esc(url, quote=True)}'>{esc(title)}</a>"
            f" &middot; {esc(' · '.join(bits))}</li>")
    return html, f"  {title} - {' - '.join(bits)}\n    {url}\n"


# ── Part D.6: the email ───────────────────────────────────────────────────────
def listing_url(listing: Listing) -> str:
    if listing.is_auction:
        return listing.url or ""
    return listing.url or f"https://www.facebook.com/marketplace/item/{listing.fb_id}/"


# Brisbane has no daylight saving, so a fixed +10:00 is exactly right and needs
# no tz database (which Windows doesn't ship).
BRISBANE_TZ = timezone(timedelta(hours=10), "AEST")


def brisbane_time(naive_utc) -> str:
    """"Thu 4 Dec, 3:30 pm" in Brisbane time, from the naive UTC the database holds."""
    local = naive_utc.replace(tzinfo=timezone.utc).astimezone(BRISBANE_TZ)
    hour = local.hour % 12 or 12
    return f"{local:%a} {local.day} {local:%b}, {hour}:{local:%M} {'am' if local.hour < 12 else 'pm'}"


def _facts_html(facts) -> str:
    esc = _html.escape
    return "".join(
        f"<tr><td style='color:#666;padding:1px 12px 1px 0;vertical-align:top'>{esc(k)}</td>"
        f"<td>{esc(str(v))}</td></tr>" for k, v in facts)


def _yn(value) -> str:
    return "unknown" if value is None else ("yes" if value else "no")


def _item(row: ListingAnalysis) -> tuple[str, str]:
    """(html, text) for one matching analysis: a Facebook listing or an auction lot."""
    esc = _html.escape
    listing, data = row.listing, row.result
    found = wanted_parts_found(data)
    flags = [str(f) for f in data.get("red_flags") or []]
    common = [("Found", ", ".join(found)),
              ("Body colour", data.get("body_colour") or "unknown"),
              ("Generation", data.get("generation") or "unknown"),
              ("Type", (data.get("listing_type") or "").replace("_", " ")),
              ("Confidence", data.get("confidence") or "unknown")]
    url = listing_url(listing)
    if listing.is_auction:
        price = listing.formatted_price or (
            f"${listing.price_amount:,.0f}" if listing.price_amount is not None else "no price")
        ends = "unknown"
        if listing.auction_end:
            ends = f"{brisbane_time(listing.auction_end)} Brisbane time"
            if listing.auction_ends_in:
                ends += f" ({listing.auction_ends_in})"
        facts = common + [
            ("Auction", f"{listing.source_label}, ends {ends}"),
            ("Yard", listing.location_text or "unknown"),
            ("Price now", price),
            ("Damage", listing.damage or "not stated"),
            ("Write-off status", listing.wovr or "not stated"),
            ("Driveable", _yn(listing.driveable)),
        ]
        sub = f"{price} &middot; {esc(listing.location_text or 'unknown yard')} &middot; ends {esc(ends)}"
        sub_text = f"{price} - {listing.location_text or 'unknown yard'} - ends {ends}"
    else:
        price = listing.formatted_price or (
            f"${listing.price_amount:,.0f}" if listing.price_amount is not None else "price n/a")
        if listing.price_is_placeholder:
            price = "price on enquiry"
        facts = common
        sub = f"{esc(price)} &middot; {esc(listing.location_text or 'unknown location')}"
        sub_text = f"{price} - {listing.location_text or 'unknown location'}"
    flags_html = ("<p style='margin:6px 0 0;color:#a33'><b>Red flags:</b> "
                  + esc("; ".join(flags)) + "</p>") if flags else ""
    html = ("<div style='border:1px solid #ddd;border-radius:6px;padding:12px;margin:0 0 14px'>"
            f"<div style='font-size:16px;font-weight:bold'><a href='{esc(url, quote=True)}'>{esc(listing.title or '(untitled)')}</a></div>"
            f"<div style='color:#444;margin:2px 0 8px'>{sub}</div>"
            f"<table style='font-size:14px;border-collapse:collapse'>{_facts_html(facts)}</table>"
            f"<p style='margin:8px 0 0'>{esc(data.get('summary') or '')}</p>{flags_html}</div>")
    text = (f"{listing.title or '(untitled)'}\n  {sub_text}\n  {url}\n"
            + "".join(f"  {k}: {v}\n" for k, v in facts)
            + f"  {data.get('summary') or ''}\n"
            + (f"  Red flags: {'; '.join(flags)}\n" if flags else ""))
    return html, text


def build_digest(rows: list[ListingAnalysis],
                 skylines: list[ListingAnalysis] | None = None,
                 r33: list[ListingAnalysis] | None = None,
                 locate=None) -> tuple[str, str, str]:
    """(subject, html, text) for a digest of matching analyses: Facebook
    listings, then a separate "At auction" section for auction lots (soonest
    ending first), then the rated R33s (skyline_r33), then other new Skylines
    by state."""
    skylines = skylines or []
    r33 = r33 or []
    esc = _html.escape
    facebook = [r for r in rows if not r.listing.is_auction]
    auctions = sorted((r for r in rows if r.listing.is_auction),
                      key=lambda r: (r.listing.auction_end is None, r.listing.auction_end or 0))
    n, a = len(facebook), len(auctions)
    plural = lambda k: "s" if k != 1 else ""
    if auctions and not facebook:
        subject = f"MX-5 parts: {a} auction lot{plural(a)} with what you want"
    elif auctions:
        subject = (f"MX-5 parts: {n} new listing{plural(n)} with what you want, "
                   f"plus {a} at auction")
    else:
        subject = f"MX-5 parts: {n} new listing{plural(n)} with what you want"
    s = len(skylines)
    if s and not rows:
        subject = f"Skylines: {s} new in {', '.join(SKYLINE_STATES)}"
    elif s:
        subject += f", and {s} new Skyline{plural(s)}"
    r33_html, r33_text = skyline_r33.section(r33, locate)
    if r33:
        best = max(skyline_r33.score(r.result, r.listing, locate)["rating"] for r in r33)
        r33_part = f"{len(r33)} R33{plural(len(r33))} rated (best {best}/100)"
        subject = (f"R33 Skylines: {r33_part}" + (f", {s} other Skyline{plural(s)}" if s else "")
                   if not rows else f"{subject}, {r33_part}")

    html_parts, text_parts = [], []
    for title, group in (("Facebook Marketplace", facebook), ("At auction", auctions)):
        if not group:
            continue
        titled = bool(facebook and auctions) or title == "At auction"
        items = [_item(r) for r in group]
        if titled:
            note = (" Whole cars sold by auction, nationwide; check the end time, the yard "
                    "and what the car would cost to collect." if title == "At auction" else "")
            html_parts.append(f"<h3 style='margin:18px 0 6px'>{esc(title)}</h3>"
                              + (f"<p style='color:#666;margin:0 0 10px'>{esc(note.strip())}</p>"
                                 if note else ""))
            text_parts.append(f"== {title} ==\n" + (note.strip() + "\n" if note else ""))
        html_parts += [h for h, _ in items]
        text_parts.append("\n".join(t for _, t in items))
    if r33_html:
        html_parts.append(r33_html)
        text_parts.append(r33_text)
    for state in SKYLINE_STATES:
        items = [_skyline_item(r) for r in skylines if r.listing.location_state == state]
        if items:
            html_parts.append(f"<h3 style='margin:18px 0 6px'>New Skylines: {state}</h3><ul>"
                              + "".join(h for h, _ in items) + "</ul>")
            text_parts.append(f"== New Skylines: {state} ==\n" + "".join(t for _, t in items))

    judged = ("Judged from the listing photos and text by an AI model, so check the photos "
              "yourself before you drive anywhere." if rows else "")
    if skylines:
        judged = f"{judged} Other Skylines are listed as found, not judged.".strip()
    html = ("<html><body style='font-family:Arial,Helvetica,sans-serif;max-width:640px'>"
            f"<h2 style='margin:0 0 4px'>{esc(subject)}</h2>"
            f"<p style='color:#666;margin:0 0 14px'>{judged}</p>"
            + "".join(html_parts) + "</body></html>")
    text = (subject + "\n\n" + "\n".join(text_parts)
            + f"\n{judged}\n")
    return subject, html, text


def rescore_stored() -> int:
    """Re-apply :func:`compute_is_match` to every stored answer, so a change to
    the owner's rule reaches listings already analysed without paying for a new
    CLI call. Only ever turns a non-match into a match: a row already a match
    (and possibly already emailed) is left alone, so nothing is emailed twice or
    silently dropped. Returns how many rows became matches; they are emailed by
    the :func:`notify_pending` that follows."""
    changed = 0
    rows = (ListingAnalysis.query
            .filter(ListingAnalysis.kind.in_([KIND, AUCTION_KIND]),
                    ListingAnalysis.status == "ok", ListingAnalysis.is_match.isnot(True))
            .all())
    for row in rows:
        if compute_is_match(row.result):
            row.is_match = True
            changed += 1
    if changed:
        db.session.commit()
        logger.info("MX-5 report: %d stored analysis/analyses now match the current rule", changed)
    return changed


def notify_pending() -> dict:
    """Email every matching analysis the owner hasn't been told about yet.

    ``notified_at`` is set only when the mailer reports a real send or a
    dry-run write, so a failed SMTP attempt leaves the matches queued for the
    next run. No matches means no email at all. An auction lot whose auction
    has ended since it was analysed is NOT emailed (and stays queued: it is
    simply never worth sending), and counts in ``ended``. New Skylines go in the
    same email, newest first, and are enough to send one on their own.
    """
    pending = (ListingAnalysis.query
               .filter(ListingAnalysis.kind.in_([KIND, AUCTION_KIND]),
                       ListingAnalysis.status == "ok", ListingAnalysis.is_match.is_(True),
                       ListingAnalysis.notified_at.is_(None))
               .order_by(ListingAnalysis.analysed_at.desc()).all())
    now = utcnow()
    live = [r for r in pending if not r.listing.is_auction or auction_is_live(r.listing, now)]
    ended = len(pending) - len(live)
    skylines = (ListingAnalysis.query.join(Listing, Listing.fb_id == ListingAnalysis.listing_id)
                .filter(ListingAnalysis.kind == SKYLINE_KIND,
                        ListingAnalysis.notified_at.is_(None),
                        Listing.is_active.is_(True), Listing.is_sold.is_(False))
                .order_by(Listing.first_seen_at.desc()).all())
    r33 = skyline_r33.pending_rated()
    if not (live or skylines or r33):
        return {"matches": 0, "skylines": 0, "r33": 0, "emailed": False, "paths": {},
                "error": None, "ended": ended}

    subject, body_html, body_text = build_digest(live, skylines, r33)
    outcome = mailer.send(subject, body_html, body_text)
    delivered = outcome["sent"] or outcome["dry_run"]
    if delivered:
        for row in (*live, *skylines, *r33):
            row.notified_at = now
        db.session.commit()
    return {"matches": len(live), "skylines": len(skylines), "r33": len(r33),
            "emailed": delivered, "dry_run": outcome["dry_run"],
            "paths": outcome["paths"], "error": outcome["error"], "ended": ended}


# ── The job ───────────────────────────────────────────────────────────────────
def refresh_searches() -> dict:
    """Before the report: search, now, everything the report reads, so it never
    works from a rotation that last reached these pairs hours ago.

    * the MX-5 Parts category's search terms, from its own anchor;
    * the MX-5 model from Brisbane (the report only takes MX-5s around there);
    * every enabled model whose search terms say "skyline", from SKYLINE_ANCHORS.

    Outside the daily search allowance, and skipped while Facebook search is
    blocked. Called by runner.py as the 'mx5_refresh' step."""
    from ..scrapers import search as fb_search

    locations = {loc.name.lower(): loc for loc in SearchLocation.query.all()}
    pairs = []
    brisbane = locations.get(ANCHOR_NAME.lower())
    for model in CarModel.query.filter_by(enabled=True).all():
        terms = " ".join(model.search_terms).lower()
        if (model.name or "").lower() == "mx-5" and brisbane is not None:
            pairs.append((model, brisbane))
        elif "skyline" in terms or "skyline" in (model.name or "").lower():
            pairs += [(model, locations[n.lower()]) for n in SKYLINE_ANCHORS
                      if n.lower() in locations]
    triples = []
    cat = SearchCategory.query.filter(
        db.func.lower(SearchCategory.name) == CATEGORY_NAME.lower()).first()
    if cat is not None and cat.enabled:
        anchor = cat.location or brisbane
        if anchor is not None:
            triples = [(cat, term, anchor) for term in cat.searchable_terms]
    return fb_search.refresh(pairs, triples)


def main() -> dict:
    """One report run: analyse unanalysed candidates (Facebook and auction),
    then email new matches. Called by runner.py as the 'mx5_report' step, so it
    holds the scrape lock."""
    stats = {"candidates": 0, "auction_candidates": 0, "analysed": 0, "errors": 0,
             "skipped": 0, "new_matches": 0, "cost_usd": 0.0}
    # Paused (usage limit, logged out, overloaded): no CLI calls at all this
    # run. The digest of already-analysed matches below needs no CLI, so it runs.
    paused = claude_pause.start_of_run(stats)
    candidates = [] if paused else find_candidates(limit=max_per_run())
    stats["candidates"] = len(candidates)
    stats["auction_candidates"] = sum(1 for l in candidates if l.is_auction)

    stopped = False
    for listing in candidates:
        photos = prepare_photos(listing)
        if not listing.is_active:         # turned out to be gone on enrichment
            stats["skipped"] += 1
            continue
        prompt = build_auction_prompt(listing) if listing.is_auction else build_prompt(listing)
        outcome = claude_cli.analyse(prompt, photos, SCHEMA)
        stats["cost_usd"] += outcome.get("cost_usd") or 0.0
        # A usage limit / logged-out CLI / overload is not this listing's fault:
        # leave its row untouched (no attempt, no error) and stop the run.
        if claude_pause.handle_outcome(outcome, stats):
            stopped = True
            break
        row = record_analysis(listing, outcome, len(photos))
        if row.status == "ok":
            stats["analysed"] += 1
            stats["new_matches"] += int(row.is_match)
        else:
            stats["errors"] += 1
            logger.warning("MX-5 analysis failed for %s (attempt %d): %s",
                           listing.fb_id, row.attempts, row.error)

    # R33 Skylines: rate the ones not rated yet (their own per-run cap).
    skyline_r33.analyse_pending(stats, paused or stopped)
    rescored = rescore_stored()
    stats["new_matches"] += rescored
    stats["rescored_matches"] = rescored
    stats["skylines_new"] = record_skylines()
    mail = notify_pending()
    stats["emailed_matches"] = mail["matches"] if mail["emailed"] else 0
    stats["emailed_skylines"] = mail["skylines"] if mail["emailed"] else 0
    stats["emailed_r33"] = mail.get("r33", 0) if mail["emailed"] else 0
    stats["email_paths"] = mail["paths"]
    stats["ended_not_emailed"] = mail["ended"]
    if mail["error"]:
        stats["email_error"] = mail["error"]
    logger.info("MX-5 report: %d candidate(s) (%d at auction), %d analysed, %d error(s), "
                "%d skipped, %d new match(es), %d emailed, %d Skyline(s) emailed, $%.2f",
                stats["candidates"],
                stats["auction_candidates"], stats["analysed"], stats["errors"],
                stats["skipped"], stats["new_matches"], stats["emailed_matches"],
                stats["emailed_skylines"], stats["cost_usd"])
    return stats
