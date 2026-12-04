"""R33 Skyline ratings: how good a buy is this R33 for the owner, out of 100.

The owner wants an R33 to BUY AND DRIVE (not to flip, so resale plays no part):
a manual turbo, ideally close to stock, a sunroof a bonus, no engine problems at
all, within $35k (a stretch only for an exceptional car), and not too far away.

Same split as the MX-5 report: the Claude CLI describes the car from its photos
and text (is it really an R33, gearbox, turbo, sunroof, how modified, any engine
trouble, rust and condition), and THIS code turns that description, plus the
listing's price and location, into the rating with fixed, visible rules
(:func:`score`). The model never picks the number. Every deduction is listed
in the email, so a rating can always be traced back to what caused it.

Candidates are Marketplace Skylines anywhere in Australia that could be an R33
(:func:`looks_r33`): the title says R33 or GTS25t, or the year is one an R33
could carry and the title names no other generation. Two CLI calls, so the
expensive model only sees real cars: a cheap screen (R33_SCREEN_MODEL, Haiku)
on the text and a couple of photos asks "is this a whole R33 for sale?" and
drops parts, wrecking, wanted ads and other generations; the rest are rated by
R33_MODEL (Sonnet). Anything not confirmed as an R33 is not emailed.
"""
from __future__ import annotations

import html as _html
import json
import os
import re
from datetime import timedelta

from ..db_instance import db
from ..logging_setup import logger
from ..models import SOURCE_FACEBOOK, VEHICLE_CATEGORY_ID, Listing, ListingAnalysis, utcnow
from . import claude_cli, claude_pause, galleries

KIND = "skyline_r33"
# Bump when the prompt or schema changes enough that stored answers should be
# re-done (once, within the per-run cap).
ANALYSIS_VERSION = 1
VERSION_KEY = "_analysis_version"

YNU = ["yes", "no", "unknown"]
VARIANTS = ["GTS-T", "GTS25", "GTS", "GT-R", "unknown"]
BODIES = ["coupe", "sedan", "unknown"]
TRANSMISSIONS = ["manual", "automatic", "unknown"]
MOD_LEVELS = ["stock", "mild", "moderate", "heavy", "unknown"]
ENGINE = ["none_mentioned", "suspected", "confirmed"]
MECHANICAL = ["none_mentioned", "minor", "major"]
CONDITION = ["excellent", "good", "fair", "poor", "unknown"]
RUST = ["none_seen", "minor", "significant", "unknown"]
CONFIDENCE = ["high", "medium", "low"]

SCHEMA = {
    "type": "object",
    "properties": {
        "is_r33": {"type": "string", "enum": YNU},
        "variant": {"type": "string", "enum": VARIANTS},
        "body": {"type": "string", "enum": BODIES},
        "transmission": {"type": "string", "enum": TRANSMISSIONS},
        "turbo": {"type": "string", "enum": YNU},
        "sunroof": {"type": "string", "enum": YNU},
        "modification_level": {"type": "string", "enum": MOD_LEVELS},
        "modifications": {"type": "array", "items": {"type": "string"}},
        "power_claim": {"type": "string"},
        "engine_issues": {"type": "string", "enum": ENGINE},
        "engine_evidence": {"type": "string"},
        "other_mechanical": {"type": "string", "enum": MECHANICAL},
        "mechanical_evidence": {"type": "string"},
        "driveable": {"type": "string", "enum": YNU},
        "registered": {"type": "string", "enum": YNU},
        "body_condition": {"type": "string", "enum": CONDITION},
        "rust": {"type": "string", "enum": RUST},
        "condition_evidence": {"type": "string"},
        "summary": {"type": "string"},
        "confidence": {"type": "string", "enum": CONFIDENCE},
        "red_flags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["is_r33", "variant", "body", "transmission", "turbo", "sunroof",
                 "modification_level", "modifications", "power_claim", "engine_issues",
                 "engine_evidence", "other_mechanical", "mechanical_evidence", "driveable",
                 "registered", "body_condition", "rust", "condition_evidence", "summary",
                 "confidence", "red_flags"],
    "additionalProperties": False,
}

R33_RE = re.compile(r"\b(?:ec?n?r33|bcnr33|r\s?33)\b|gts-?25\s?-?t|gts-?t\s+r33", re.I)
OTHER_GEN_RE = re.compile(
    r"\b(?:r3[124]|hr31|hcr32|bnr32|er32|er34|bnr34|v35|v36|350\s?gt|370\s?gt|400r)\b", re.I)
R33_YEARS = range(1993, 2000)      # built 1993-98; a later compliance year is common

# Where the owner is happy to drive or ship from. Anything else costs points.
FAR_STATES = ("WA", "SA", "NT")
GLADSTONE_LAT = -23.85             # QLD north of this is "far north"


SCREEN_SCHEMA = {
    "type": "object",
    "properties": {
        "is_whole_r33_for_sale": {"type": "string", "enum": ["yes", "no", "unsure"]},
        "what_it_is": {"type": "string"},
    },
    "required": ["is_whole_r33_for_sale", "what_it_is"],
    "additionalProperties": False,
}
SCREEN_PHOTOS = 2


# ── Knobs ────────────────────────────────────────────────────────────────────
def screen_model() -> str:
    """The cheap first pass: is this a whole R33 for sale at all?"""
    return os.environ.get("R33_SCREEN_MODEL") or "claude-haiku-5-5"


def rating_model() -> str:
    """The full description the rating is computed from."""
    return os.environ.get("R33_MODEL") or "claude-sonnet-5-5"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def max_per_run() -> int:
    """R33 analyses per report run. Each spends the owner's Claude usage."""
    return _env_int("R33_MAX_PER_RUN", 15)


def budget() -> int:
    return _env_int("R33_BUDGET", 35000)


def stretch_max() -> int:
    """The most worth paying for an exceptional car (rated 90+ before price)."""
    return _env_int("R33_STRETCH_MAX", 40000)


def stretch_min_score() -> int:
    return _env_int("R33_STRETCH_MIN_SCORE", 90)


def far_ok_score() -> int:
    """A car this good before price (95: sunroof and next to nothing wrong)
    loses nothing for being somewhere far away."""
    return _env_int("R33_FAR_OK_SCORE", 95)


# ── Which listings ───────────────────────────────────────────────────────────
def looks_r33(listing: Listing) -> bool:
    """Could this Skyline be an R33? Says R33 (or GTS25t) in the title or the
    description; or carries an R33 year (or none) without naming another
    generation in the title. Facebook's own titles often read "Nissan Skyline
    GT-R" whatever the car is, so the year matters more than the badge."""
    title = listing.title or ""
    text = f"{title} {listing.model or ''} {(listing.description or '')[:3000]}"
    if R33_RE.search(text):
        return True
    if OTHER_GEN_RE.search(f"{title} {listing.model or ''}"):
        return False
    return listing.year is None or listing.year in R33_YEARS


def candidates(now=None) -> list[Listing]:
    """Live Marketplace Skylines that could be R33s, newest first."""
    from .mx5_parts import FRESH_DAYS, is_skyline
    now = now or utcnow()
    rows = (Listing.query
            .filter(Listing.source == SOURCE_FACEBOOK,
                    Listing.fb_category_id == VEHICLE_CATEGORY_ID,
                    Listing.is_active.is_(True), Listing.is_sold.is_(False),
                    Listing.is_part.is_(False),
                    Listing.last_seen_at >= now - timedelta(days=FRESH_DAYS))
            .order_by(Listing.first_seen_at.desc()).all())
    return [l for l in rows if is_skyline(l) and looks_r33(l)]


def analysis_version(row: ListingAnalysis) -> int:
    version = row.result.get(VERSION_KEY)
    return version if isinstance(version, int) else 1


def needs_analysis(row: ListingAnalysis | None) -> bool:
    if row is None:
        return True
    if row.status == "error":
        return (row.attempts or 0) < ListingAnalysis.MAX_ATTEMPTS
    return row.status == "ok" and analysis_version(row) < ANALYSIS_VERSION


# ── The prompts ──────────────────────────────────────────────────────────────
def build_screen_prompt(listing: Listing) -> str:
    description = (listing.description or "(no description)").strip()[:3000]
    return f"""Is this Facebook Marketplace listing a WHOLE Nissan Skyline R33 (1993-98: ECR33 GTS-T / GTS25t / GTS25, ENR33, or BCNR33 GT-R) offered for sale as a car?

Answer "no" for: parts or a wrecking/parting-out ad, a wanted ad, an R32, R34, R31, V35/V36 350GT/370GT or any other car, a shell with no engine, or a swap/trade-only ad. Facebook titles often say "Nissan Skyline GT-R" for any Skyline, so judge from the text and photos, not that badge. Answer "unsure" if you cannot tell which generation it is. "what_it_is": a few words, e.g. "R33 GTS-T coupe", "R34 GT-T", "R33 parts".

Title: {listing.title or "(untitled)"}
Year (as listed): {listing.year or "not stated"}
Price: {listing.formatted_price or listing.price_amount or "not stated"}
Description:
{description}
"""


def build_prompt(listing: Listing) -> str:
    price = ("price on enquiry (placeholder price)" if listing.price_is_placeholder
             else (listing.formatted_price or (f"${listing.price_amount:,.0f}"
                                                if listing.price_amount is not None else "not stated")))
    description = (listing.description or "(no description)").strip()[:6000]
    facts = "\n".join(f"{k}: {v}" for k, v in (
        ("Title", listing.title or "(untitled)"), ("Price", price),
        ("Location", listing.location_text or "unknown"),
        ("Year (as listed)", listing.year or "not stated"),
        ("Odometer (as listed)", f"{listing.odometer_km:,} km" if listing.odometer_km else "not stated"),
        ("Transmission (Facebook's field, set by the seller)", listing.transmission or "not stated")))
    return f"""You are helping a buyer in Australia who wants to buy a Nissan Skyline R33 to DRIVE (not to fix up or resell). Describe the Facebook Marketplace listing below from its photos and text ONLY. You are not rating it: report the facts and the code that reads your answer does the scoring.

WHAT THE BUYER WANTS: an R33 (1993-98) that is a MANUAL TURBO (GTS-T / GTS25t, or a GT-R), as close to stock as possible, ideally with a factory sunroof, with NO engine problems, ready to drive.

HOW TO ANSWER:
- is_r33: "yes" only if the photos or text show an R33 (R33 front and rear, R33 tail lights and dash, or the text says R33 / ECR33 / ENR33 / BCNR33). Facebook titles often say "Nissan Skyline GT-R" for any Skyline, so do not trust that badge. An R32 (1989-94), R34 (1998-2002) or V35 350GT is "no". "unknown" if you cannot tell.
- variant: GTS-T means the turbo RB25DET (also sold as "GTS25t", "GTS25-t", "GTST"); GTS25 is the non-turbo RB25DE; GTS is the non-turbo 2.0; GT-R is the twin-turbo RB26 BCNR33. "unknown" if not stated or visible.
- transmission: from the text, the photos (a clutch pedal or manual shifter means manual) and Facebook's field above, which sellers sometimes set wrongly; say which you relied on in the summary if they disagree.
- turbo: "yes" for GTS-T / GTS25t / GT-R or a turbo engine shown; "no" for GTS25 / GTS without a turbo conversion; "unknown" otherwise.
- sunroof: "yes" only if one is visible in a photo of the roof or mentioned; "no" if a roof photo shows none; "unknown" if no photo shows the roof.
- modification_level: "stock" = factory, or nothing beyond wheels, tint or a stereo; "mild" = the usual bolt-ons a road car gets: exhaust, intake, pod filter, front-mount intercooler, fuel pump, boost controller, ECU or tune, coilovers or lowered, brake pads, gauges, a mild boost increase on the factory turbo; "moderate" = an upgraded (larger) turbo but still a road car, roughly 250-350 rwkW / under about 450 hp, or significant engine work done well; "heavy" = big turbo or 400+ rwkW / 500+ hp builds, built or stroked engines, engine swaps, drift or track cars, cut or caged shells. List each modification you can see or read in "modifications" and put any stated power figure in power_claim ("" if none).
- engine_issues: "confirmed" if the text or photos show ANY engine problem (blown, knocking, smokes, low or uneven compression, overheating, head gasket, misfire, needs rebuild, "runs but needs work", engine not running, oil burning, a bad turbo); "suspected" for hints only (vague "needs a tune", "some smoke on start-up", sold "as is" without explanation, an engine bay that looks to be mid-repair); "none_mentioned" otherwise. Quote the words or describe the photo in engine_evidence ("" if none).
- other_mechanical: gearbox, clutch, diff, suspension, brakes, electrics that do not work. "minor" for small jobs (a worn clutch, a dash light, a sticky window); "major" for a noisy or crunching gearbox, a slipping clutch, a dead diff, or anything that stops it being driven. Evidence in mechanical_evidence.
- driveable: "no" for a project, shell, roller, non-runner or a car being parted out; "yes" if it is registered, has a roadworthy, or is described as driven daily or running well; "unknown" otherwise. registered: as stated, "unknown" if not stated.
- body_condition: paint, panels, interior: "excellent" (very clean), "good" (tidy with normal wear), "fair" (faded or peeling paint, dents, a worn interior), "poor" (crash damage, missing panels, a trashed interior), "unknown" if the photos do not show enough. rust: R33s rust around the rear wheel arches, sills, strut towers and boot floor; report what you can see or read ("unknown" if those areas are not shown). Put what you saw in condition_evidence.
- Kilometres do not matter much to this buyer (many R33 odometers are not original), so do not let them colour your answers.
- Never guess in the buyer's favour: if the photos or text do not show something, say "unknown".
- red_flags: stock photos, a price far too good to be true, a seller asking to move off Facebook or for a deposit first, a wanted ad, a car that is really a different model, signs of crash repair, a missing or questionable compliance plate, and so on.
- summary: two sentences at most, for the buyer.

THE LISTING:
{facts}
Description:
{description}"""


# ── The rating ───────────────────────────────────────────────────────────────
def _price(listing: Listing) -> float | None:
    if listing.price_is_placeholder or listing.price_amount is None:
        return None
    amount = float(listing.price_amount)
    return amount if 500 <= amount < 1_000_000 else None


def location_penalty(listing: Listing, locate=None) -> tuple[int, str | None]:
    """(points off, reason) for where the car is. Fine: the coast south of
    Gladstone and anywhere inland in the eastern states. WA, SA and the NT
    cost 15, Tasmania 8 (a ferry), QLD north of Gladstone 10. A QLD town the
    geocoder can't place costs nothing (benefit of the doubt, and it says so)."""
    state = (listing.location_state or "").upper()
    if state in FAR_STATES:
        return 15, f"in {state}, a long way to collect it"
    if state == "TAS":
        return 8, "in Tasmania (ferry to collect it)"
    if state == "QLD":
        if locate is None:
            from .. import geo
            locate = geo.locate
        coords = locate(listing.location_text)
        if coords and coords[0] > GLADSTONE_LAT:
            return 10, "north of Gladstone"
    return 0, None


def score(data: dict, listing: Listing, locate=None) -> dict:
    """The rating, from the model's description and the listing's price and
    place. Returns {"rating", "car_score", "verdict", "deductions": [(points,
    reason)], "dealbreaker": reason or None}. Pure apart from ``locate``."""
    deductions: list[tuple[int, str]] = []

    def take(points, reason):
        if points:
            deductions.append((points, reason))

    dealbreaker = None
    if data.get("transmission") == "automatic":
        dealbreaker = "automatic"
    elif data.get("turbo") == "no" or data.get("variant") in ("GTS25", "GTS"):
        dealbreaker = "not a turbo"
    elif data.get("engine_issues") == "confirmed":
        dealbreaker = "engine problem: " + (str(data.get("engine_evidence") or "").strip()[:120]
                                            or "see the listing")
    elif data.get("driveable") == "no":
        dealbreaker = "not driveable (project, shell or non-runner)"

    if data.get("is_r33") == "unknown":
        take(10, "can't confirm it's an R33")
    if data.get("transmission") == "unknown":
        take(10, "gearbox not stated (check it's a manual)")
    if data.get("turbo") == "unknown" and data.get("variant") not in ("GTS-T", "GT-R"):
        take(10, "can't tell if it's a turbo")
    take({"mild": 5, "moderate": 20, "heavy": 45, "unknown": 5}.get(
        data.get("modification_level"), 0),
        f"{data.get('modification_level')} modifications" if data.get("modification_level")
        in ("mild", "moderate", "heavy") else "modifications unclear")
    if data.get("engine_issues") == "suspected":
        take(30, "possible engine trouble: " + (str(data.get("engine_evidence") or "").strip()[:100]
                                                 or "check it"))
    take({"minor": 8, "major": 25}.get(data.get("other_mechanical"), 0),
         f"{data.get('other_mechanical')} mechanical issue: "
         + str(data.get("mechanical_evidence") or "").strip()[:100])
    take({"good": 3, "fair": 12, "poor": 25, "unknown": 5}.get(data.get("body_condition"), 0),
         f"body/interior {data.get('body_condition')}")
    take({"minor": 8, "significant": 25}.get(data.get("rust"), 0), f"{data.get('rust')} rust")

    car = 90 - sum(p for p, _ in deductions)
    if data.get("sunroof") == "yes":
        car += 10
        deductions.append((-10, "has a sunroof"))
    car = max(0, min(100, car))

    # Searches aren't widened to find far-away cars; one the usual searches
    # pick up there loses points unless it's near perfect.
    loc_points, loc_reason = location_penalty(listing, locate)
    if loc_points and car >= far_ok_score():
        deductions.append((0, f"{loc_reason}, but near perfect so no penalty"))
        loc_points = 0
    elif loc_points:
        deductions.append((loc_points, loc_reason))

    price = _price(listing)
    if price is None:
        price_points, price_reason = 3, "no real price listed"
    elif price <= budget():
        price_points, price_reason = 0, None
    elif price <= stretch_max() and car >= stretch_min_score():
        price_points, price_reason = 0, None
        deductions.append((0, f"over ${budget() // 1000}k, but good enough to stretch for"))
    elif price <= stretch_max():
        price_points, price_reason = 20, f"over ${budget() // 1000}k budget"
    else:
        price_points, price_reason = 40, f"well over budget (${price:,.0f})"
    if price_points:
        deductions.append((price_points, price_reason))

    rating = max(0, min(100, car - loc_points - price_points))
    if dealbreaker:
        rating = min(rating, 15)
    verdict = ("No: " + dealbreaker) if dealbreaker else (
        "Worth a look" if rating >= 70 else "Maybe" if rating >= 50 else "Probably not")
    return {"rating": rating, "car_score": car, "verdict": verdict,
            "deductions": deductions, "dealbreaker": dealbreaker}


# ── Running the analysis ─────────────────────────────────────────────────────
def record_screened_out(listing: Listing, screen: dict, photos_used: int) -> ListingAnalysis:
    """The screen says this is not a whole R33 for sale: stored as an answer
    (so it is never screened again) that is not a match."""
    row = ListingAnalysis.query.filter_by(listing_id=listing.fb_id, kind=KIND).first()
    if row is None:
        row = ListingAnalysis(listing_id=listing.fb_id, kind=KIND, attempts=0)
        db.session.add(row)
    row.attempts = (row.attempts or 0) + 1
    row.analysed_at = utcnow()
    row.model = screen_model()
    row.photos_used = photos_used
    row.status, row.error, row.is_match = "ok", None, False
    row.result_json = json.dumps({"screened_out": True, "is_r33": "no",
                                  "what_it_is": str(screen.get("what_it_is") or "")[:200],
                                  VERSION_KEY: ANALYSIS_VERSION}, separators=(",", ":"))
    db.session.commit()
    return row


def record(listing: Listing, outcome: dict, photos_used: int,
           model: str | None = None) -> ListingAnalysis:
    row = ListingAnalysis.query.filter_by(listing_id=listing.fb_id, kind=KIND).first()
    if row is None:
        row = ListingAnalysis(listing_id=listing.fb_id, kind=KIND, attempts=0)
        db.session.add(row)
    row.attempts = (row.attempts or 0) + 1
    row.analysed_at = utcnow()
    row.model = model or rating_model()
    row.photos_used = photos_used
    if outcome.get("ok"):
        data = dict(outcome["data"])
        data[VERSION_KEY] = ANALYSIS_VERSION
        row.status, row.error = "ok", None
        row.result_json = json.dumps(data, separators=(",", ":"))
        row.is_match = data.get("is_r33") != "no"
    elif row.status != "ok":
        row.status, row.is_match = "error", False
        row.error = outcome.get("error")
    else:
        row.error = outcome.get("error")      # keep the older answer
    db.session.commit()
    return row


def analyse_pending(stats: dict, paused: bool) -> None:
    """Analyse up to R33_MAX_PER_RUN candidates that need it, newest first.
    Each is screened first by the cheap model; only a possible whole R33 goes
    on to the full description (a failed screen goes on too, rather than lose
    a car). Updates ``stats`` (r33_candidates, r33_screened_out, r33_analysed,
    r33_errors). Stops at a usage limit, logged-out CLI or overload like the
    MX-5 analysis does."""
    stats.setdefault("r33_analysed", 0)
    stats.setdefault("r33_errors", 0)
    stats.setdefault("r33_screened_out", 0)
    if paused:
        return
    rows = {r.listing_id: r for r in ListingAnalysis.query.filter_by(kind=KIND).all()}
    todo = [l for l in candidates() if needs_analysis(rows.get(l.fb_id))][:max_per_run()]
    stats["r33_candidates"] = len(todo)
    for listing in todo:
        photos = galleries.prepare_photos(listing, _env_int("MX5_MAX_PHOTOS", 10))
        if not listing.is_active:
            continue
        screen = claude_cli.analyse(build_screen_prompt(listing), photos[:SCREEN_PHOTOS],
                                    SCREEN_SCHEMA, model=screen_model())
        stats["cost_usd"] = (stats.get("cost_usd") or 0.0) + (screen.get("cost_usd") or 0.0)
        if claude_pause.handle_outcome(screen, stats):
            break
        if screen.get("ok") and (screen.get("data") or {}).get("is_whole_r33_for_sale") == "no":
            record_screened_out(listing, screen["data"], len(photos[:SCREEN_PHOTOS]))
            stats["r33_screened_out"] += 1
            continue
        if not screen.get("ok"):
            logger.warning("R33 screen failed for %s, rating it anyway: %s",
                           listing.fb_id, screen.get("error"))
        model = rating_model()
        outcome = claude_cli.analyse(build_prompt(listing), photos, SCHEMA, model=model)
        stats["cost_usd"] = (stats.get("cost_usd") or 0.0) + (outcome.get("cost_usd") or 0.0)
        if claude_pause.handle_outcome(outcome, stats):
            break
        row = record(listing, outcome, len(photos), model)
        if row.status == "ok" and not row.error:
            stats["r33_analysed"] += 1
        else:
            stats["r33_errors"] += 1
            logger.warning("R33 analysis failed for %s (attempt %d): %s",
                           listing.fb_id, row.attempts, row.error)


def pending_rated() -> list[ListingAnalysis]:
    """Rated R33s not emailed yet (live listings only)."""
    return (ListingAnalysis.query.join(Listing, Listing.fb_id == ListingAnalysis.listing_id)
            .filter(ListingAnalysis.kind == KIND, ListingAnalysis.status == "ok",
                    ListingAnalysis.is_match.is_(True), ListingAnalysis.notified_at.is_(None),
                    Listing.is_active.is_(True), Listing.is_sold.is_(False))
            .all())


# ── The email section ─────────────────────────────────────────────────────────
DETAIL_MIN = 40      # rated below this: one line, not a card


def _yn(value) -> str:
    return {"yes": "yes", "no": "no"}.get(value, "unknown")


def item(row: ListingAnalysis, scored: dict) -> tuple[str, str]:
    from .mx5_parts import listing_url
    esc = _html.escape
    listing, data = row.listing, row.result
    price = _price(listing)
    price_text = f"${price:,.0f}" if price is not None else "no price"
    where = listing.location_text or "unknown location"
    km = f"{listing.odometer_km:,} km" if listing.odometer_km else "km not stated"
    url, title = listing_url(listing), listing.title or "(untitled)"
    head = f"{scored['rating']}/100 · {scored['verdict']}"
    if scored["rating"] < DETAIL_MIN:
        reasons = (scored["verdict"] if scored["dealbreaker"]
                   else "; ".join(r for p, r in scored["deductions"] if p > 0)[:160])
        html = (f"<li><b>{scored['rating']}</b> <a href='{esc(url, quote=True)}'>{esc(title)}</a>"
                f" &middot; {esc(price_text)} &middot; {esc(where)} &middot; {esc(reasons)}</li>")
        return html, f"  {scored['rating']}/100 {title} - {price_text} - {where} - {reasons}\n    {url}\n"
    facts = [("Car", f"{data.get('variant', 'unknown')} {data.get('body', '')}".strip()
              + f", {data.get('transmission', 'unknown')}"),
             ("Sunroof", _yn(data.get("sunroof"))),
             ("Modifications", (data.get("modification_level") or "unknown")
              + (": " + ", ".join(list(map(str, data.get("modifications") or []))[:8])
                 if data.get("modifications") else "")
              + (f" ({data['power_claim']})" if data.get("power_claim") else "")),
             ("Engine", {"none_mentioned": "no problems mentioned", "suspected": "possible problem",
                         "confirmed": "PROBLEM"}.get(data.get("engine_issues"), "unknown")
              + (f": {data['engine_evidence']}" if data.get("engine_evidence") else "")),
             ("Condition", f"{data.get('body_condition', 'unknown')}, rust "
              f"{str(data.get('rust', 'unknown')).replace('_', ' ')}"
              + (f" ({data['condition_evidence']})" if data.get("condition_evidence") else "")),
             ("Registered", _yn(data.get("registered"))),
             ("Odometer", km)]
    marks = [f"−{p} {r}" if p > 0 else (f"+{-p} {r}" if p < 0 else r)
             for p, r in scored["deductions"]]
    flags = [str(f) for f in data.get("red_flags") or []]
    colour = "#1a7f37" if scored["rating"] >= 70 else "#9a6700" if scored["rating"] >= 50 else "#a33"
    rows_html = "".join(
        f"<tr><td style='color:#666;padding:1px 12px 1px 0;vertical-align:top'>{esc(k)}</td>"
        f"<td>{esc(str(v))}</td></tr>" for k, v in facts)
    html = ("<div style='border:1px solid #ddd;border-radius:6px;padding:12px;margin:0 0 14px'>"
            f"<div style='font-size:20px;font-weight:bold;color:{colour}'>{esc(head)}</div>"
            f"<div style='font-size:16px;font-weight:bold;margin-top:2px'>"
            f"<a href='{esc(url, quote=True)}'>{esc(title)}</a></div>"
            f"<div style='color:#444;margin:2px 0 8px'>{esc(price_text)} &middot; {esc(where)}</div>"
            f"<table style='font-size:14px;border-collapse:collapse'>{rows_html}</table>"
            + (f"<p style='margin:8px 0 0;color:#555'><b>Score:</b> {esc('; '.join(marks))}</p>"
               if marks else "")
            + f"<p style='margin:8px 0 0'>{esc(data.get('summary') or '')}</p>"
            + (f"<p style='margin:6px 0 0;color:#a33'><b>Red flags:</b> {esc('; '.join(flags))}</p>"
               if flags else "") + "</div>")
    text = (f"{head}\n{title}\n  {price_text} - {where}\n  {url}\n"
            + "".join(f"  {k}: {v}\n" for k, v in facts)
            + (f"  Score: {'; '.join(marks)}\n" if marks else "")
            + f"  {data.get('summary') or ''}\n"
            + (f"  Red flags: {'; '.join(flags)}\n" if flags else ""))
    return html, text


def section(rows: list[ListingAnalysis], locate=None) -> tuple[str, str]:
    """(html, text) for the rated R33s, best first; low ratings as one-liners."""
    if not rows:
        return "", ""
    scored = sorted(((r, score(r.result, r.listing, locate)) for r in rows),
                    key=lambda t: -t[1]["rating"])
    good = [item(r, s) for r, s in scored if s["rating"] >= DETAIL_MIN]
    low = [item(r, s) for r, s in scored if s["rating"] < DETAIL_MIN]
    note = (f"Rated for you out of 100: manual turbo, close to stock, sunroof a bonus, no engine "
            f"problems, ${budget():,} budget (up to ${stretch_max():,} for a car rated "
            f"{stretch_min_score()}+), and not in WA, SA, NT or north of Gladstone unless it's "
            f"near perfect ({far_ok_score()}+). "
            "The facts come from the photos and text, read by an AI model; check them yourself.")
    html = (f"<h3 style='margin:18px 0 6px'>R33 Skylines, rated</h3>"
            f"<p style='color:#666;margin:0 0 10px'>{_html.escape(note)}</p>"
            + "".join(h for h, _ in good)
            + (("<p style='margin:10px 0 4px'><b>Also listed, rated low:</b></p><ul>"
                + "".join(h for h, _ in low) + "</ul>") if low else ""))
    text = ("== R33 Skylines, rated ==\n" + note + "\n\n" + "\n".join(t for _, t in good)
            + (("\nAlso listed, rated low:\n" + "".join(t for _, t in low)) if low else ""))
    return html, text
