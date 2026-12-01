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
from datetime import timedelta

from ..db_instance import db
from ..logging_setup import logger
from ..models import (CarModel, CategoryTerm, Listing, ListingAnalysis, SearchCategory,
                      SearchLocation, utcnow)
from ..notify import mailer
from ..scrapers import detail, images
from . import claude_cli

KIND = "mx5_parts"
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
MX5_RE = re.compile(r"\b(mx-?5|miata|eunos)\b", re.I)

LISTING_TYPES = ["wrecking", "parts_listing", "whole_car", "not_mx5", "unclear"]
GENERATIONS = ["NA", "NB", "NC", "ND", "unknown"]
YNU = ["yes", "no", "unknown"]
CONFIDENCE = ["high", "medium", "low"]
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
            "evidence": {"type": "string"},
        },
        "required": ["available", "is_blue", "fits_nb", "evidence"],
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
                        "condition": {"type": "string"},
                        "fits_nb": {"type": "string", "enum": YNU},
                        "evidence": {"type": "string"},
                    },
                    "required": ["available", "condition", "fits_nb", "evidence"],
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
    return _env_int("MX5_MAX_PER_RUN", 20)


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
        return {"created": False, "id": existing.id, "terms": len(existing.terms)}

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
    return bool(MX5_RE.search(f"{listing.title or ''}\n{listing.description or ''}"))


def needs_analysis(row: ListingAnalysis | None) -> bool:
    """True when this listing still wants a (re)try: never analysed, or its last
    attempt errored and it is under the retry limit."""
    if row is None:
        return True
    return row.status == "error" and (row.attempts or 0) < ListingAnalysis.MAX_ATTEMPTS


def find_candidates(limit: int | None = None) -> list[Listing]:
    """Listings worth spending a CLI call on, newest first, capped at ``limit``."""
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
        ways.append(db.and_(Listing.car_model_id == mx5.id, Listing.location_state == STATE))
    if not ways:
        return []

    rows = (Listing.query
            .filter(Listing.is_active.is_(True), Listing.is_sold.is_(False),
                    Listing.last_seen_at >= cutoff, db.or_(*ways))
            .order_by(Listing.first_seen_at.desc()).all())

    analyses = {a.listing_id: a for a in ListingAnalysis.query.filter_by(kind=KIND).all()}
    out = [l for l in rows if mentions_mx5(l) and needs_analysis(analyses.get(l.fb_id))]
    return out if limit is None else out[:limit]


# ── Part D.3: the prompt ──────────────────────────────────────────────────────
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
4. A replacement SOFT TOP (colour irrelevant).

AUSTRALIAN TERMS: cars here are RIGHT-hand drive, so the DRIVER'S side is the RIGHT-hand side of the car (the right when sitting in the driver's seat facing forward). A "fender" is called a "front guard" in Australia.

HOW TO ANSWER:
- Judge only from the photos and the text. If you cannot tell, say "unknown" rather than guess; never assume a part is present or blue because it would be convenient.
- "available" means the listing is actually offering that part for sale separately (a wrecking listing offering the car's panels, or a parts listing). A whole car for sale does NOT make its panels "available" unless the seller says they will sell them separately.
- For each part, report whether it is blue (any shade), and whether it would fit an NB MX-5. Parts from the other generations (NA 1989-97, NC 2005-15, ND 2015+) mostly do NOT fit an NB; say so where you can, and state your uncertainty. Soft tops especially vary by generation.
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


# ── Part D.5: the deterministic verdict ───────────────────────────────────────
def compute_is_match(data: dict) -> bool:
    """Does this analysis mean the owner should be told?

    ``listing_type != not_mx5`` AND ( any of bonnet / driver's guard / driver's
    door is available AND blue, OR a soft top is available ). Computed here, in
    code, from the structured answer; a model-supplied "is this a match" would
    be a second opinion about the buyer's wishes, which is not its job.
    Tolerates missing or malformed keys: anything absent counts as "no".
    """
    if not isinstance(data, dict) or data.get("listing_type") == "not_mx5":
        return False
    parts = data.get("parts")
    if not isinstance(parts, dict):
        return False

    def get(name):
        part = parts.get(name)
        return part if isinstance(part, dict) else {}

    blue_panel = any(get(n).get("available") == "yes" and get(n).get("is_blue") is True
                     for n in BLUE_PANELS)
    soft_top = get("soft_top").get("available") == "yes"
    return blue_panel or soft_top


def wanted_parts_found(data: dict) -> list[str]:
    """Human labels of the wanted parts that earned the match, for the email."""
    parts = data.get("parts") or {}
    found = []
    for name in BLUE_PANELS:
        p = parts.get(name) or {}
        if p.get("available") == "yes" and p.get("is_blue") is True:
            found.append(f"{PART_LABELS[name]} (blue)")
    if (parts.get("soft_top") or {}).get("available") == "yes":
        found.append(PART_LABELS["soft_top"])
    return found


# ── Part D.2: photos ──────────────────────────────────────────────────────────
def prepare_photos(listing: Listing) -> list[str]:
    """Absolute paths of up to MX5_MAX_PHOTOS local images for this listing.

    Enriches first if the page has never been fetched (the gallery URLs come
    from it), then downloads the gallery via the same ensure_gallery the web UI
    uses, which re-fetches fresh URLs itself if the stored ones have expired.
    Falls back to the search thumbnail only when there is no gallery at all.
    Returns [] on a listing that has vanished, which the caller skips.
    """
    if listing.detail_fetched_at is None:
        parsed, gone = detail.fetch_detail(listing.fb_id)
        if gone:
            listing.is_active = False
            listing.detail_fetched_at = utcnow()
            db.session.commit()
            return []
        if parsed:
            detail.apply_detail(listing, parsed)
            db.session.commit()

    detail.ensure_gallery(listing)

    static_dir = images._STATIC_DIR
    paths = []
    for photo in listing.photos:
        if photo.local_path:
            abs_path = os.path.join(static_dir, photo.local_path)
            if os.path.isfile(abs_path) and os.path.getsize(abs_path) > 0:
                paths.append(os.path.abspath(abs_path))
        if len(paths) >= max_photos():
            break
    if not paths and listing.thumbnail_path:
        abs_path = os.path.join(static_dir, listing.thumbnail_path)
        if os.path.isfile(abs_path):
            paths.append(os.path.abspath(abs_path))
    return paths


# ── Storing a result ──────────────────────────────────────────────────────────
def record_analysis(listing: Listing, outcome: dict, photos_used: int) -> ListingAnalysis:
    """Persist one CLI outcome (success or failure) as the listing's analysis row.

    A retry re-uses the existing error row and bumps ``attempts``, which is what
    makes UNIQUE(listing_id, kind) and the three-strikes rule agree.
    """
    row = ListingAnalysis.query.filter_by(listing_id=listing.fb_id, kind=KIND).first()
    if row is None:
        row = ListingAnalysis(listing_id=listing.fb_id, kind=KIND, attempts=0)
        db.session.add(row)
    row.attempts = (row.attempts or 0) + 1
    row.analysed_at = utcnow()
    row.model = claude_cli.analysis_model()
    row.photos_used = photos_used
    if outcome.get("ok"):
        row.status = "ok"
        row.result_json = json.dumps(outcome["data"], separators=(",", ":"))
        row.is_match = compute_is_match(outcome["data"])
        row.error = None
    else:
        row.status = "error"
        row.is_match = False
        row.error = outcome.get("error")
    db.session.commit()
    return row


# ── Part D.6: the email ───────────────────────────────────────────────────────
def listing_url(listing: Listing) -> str:
    return listing.url or f"https://www.facebook.com/marketplace/item/{listing.fb_id}/"


def build_digest(rows: list[ListingAnalysis]) -> tuple[str, str, str]:
    """(subject, html, text) for a digest of matching analyses."""
    esc = _html.escape
    n = len(rows)
    subject = f"MX-5 parts: {n} new listing{'s' if n != 1 else ''} with what you want"

    html_items, text_items = [], []
    for row in rows:
        listing, data = row.listing, row.result
        found = wanted_parts_found(data)
        flags = [str(f) for f in data.get("red_flags") or []]
        price = listing.formatted_price or (
            f"${listing.price_amount:,.0f}" if listing.price_amount is not None else "price n/a")
        if listing.price_is_placeholder:
            price = "price on enquiry"
        facts = [("Found", ", ".join(found)),
                 ("Body colour", data.get("body_colour") or "unknown"),
                 ("Generation", data.get("generation") or "unknown"),
                 ("Type", (data.get("listing_type") or "").replace("_", " ")),
                 ("Confidence", data.get("confidence") or "unknown")]
        url = listing_url(listing)

        facts_html = "".join(
            f"<tr><td style='color:#666;padding:1px 12px 1px 0'>{esc(k)}</td><td>{esc(str(v))}</td></tr>"
            for k, v in facts)
        flags_html = ("<p style='margin:6px 0 0;color:#a33'><b>Red flags:</b> "
                      + esc("; ".join(flags)) + "</p>") if flags else ""
        html_items.append(
            "<div style='border:1px solid #ddd;border-radius:6px;padding:12px;margin:0 0 14px'>"
            f"<div style='font-size:16px;font-weight:bold'><a href='{esc(url, quote=True)}'>{esc(listing.title or '(untitled)')}</a></div>"
            f"<div style='color:#444;margin:2px 0 8px'>{esc(price)} &middot; {esc(listing.location_text or 'unknown location')}</div>"
            f"<table style='font-size:14px;border-collapse:collapse'>{facts_html}</table>"
            f"<p style='margin:8px 0 0'>{esc(data.get('summary') or '')}</p>{flags_html}</div>")

        text_items.append(
            f"{listing.title or '(untitled)'}\n  {price} - {listing.location_text or 'unknown location'}\n"
            f"  {url}\n" + "".join(f"  {k}: {v}\n" for k, v in facts)
            + f"  {data.get('summary') or ''}\n"
            + (f"  Red flags: {'; '.join(flags)}\n" if flags else ""))

    html = ("<html><body style='font-family:Arial,Helvetica,sans-serif;max-width:640px'>"
            f"<h2 style='margin:0 0 4px'>{esc(subject)}</h2>"
            "<p style='color:#666;margin:0 0 14px'>Judged from the listing photos and text by an AI "
            "model, so check the photos yourself before you drive anywhere.</p>"
            + "".join(html_items) + "</body></html>")
    text = (subject + "\n\n" + "\n".join(text_items)
            + "\nJudged from photos and text by an AI model; check before you go.\n")
    return subject, html, text


def notify_pending() -> dict:
    """Email every matching analysis the owner hasn't been told about yet.

    ``notified_at`` is set only when the mailer reports a real send or a
    dry-run write, so a failed SMTP attempt leaves the matches queued for the
    next run. No matches means no email at all.
    """
    pending = (ListingAnalysis.query
               .filter_by(kind=KIND, status="ok", is_match=True)
               .filter(ListingAnalysis.notified_at.is_(None))
               .order_by(ListingAnalysis.analysed_at.desc()).all())
    if not pending:
        return {"matches": 0, "emailed": False, "paths": {}, "error": None}

    subject, body_html, body_text = build_digest(pending)
    outcome = mailer.send(subject, body_html, body_text)
    delivered = outcome["sent"] or outcome["dry_run"]
    if delivered:
        now = utcnow()
        for row in pending:
            row.notified_at = now
        db.session.commit()
    return {"matches": len(pending), "emailed": delivered, "dry_run": outcome["dry_run"],
            "paths": outcome["paths"], "error": outcome["error"]}


# ── The job ───────────────────────────────────────────────────────────────────
def main() -> dict:
    """One report run: analyse unanalysed candidates, then email new matches.
    Called by runner.py as the 'mx5_report' step, so it holds the scrape lock."""
    stats = {"candidates": 0, "analysed": 0, "errors": 0, "skipped": 0,
             "new_matches": 0, "cost_usd": 0.0}
    candidates = find_candidates(limit=max_per_run())
    stats["candidates"] = len(candidates)

    for listing in candidates:
        photos = prepare_photos(listing)
        if not listing.is_active:         # turned out to be gone on enrichment
            stats["skipped"] += 1
            continue
        outcome = claude_cli.analyse(build_prompt(listing), photos, SCHEMA)
        row = record_analysis(listing, outcome, len(photos))
        stats["cost_usd"] += outcome.get("cost_usd") or 0.0
        if row.status == "ok":
            stats["analysed"] += 1
            stats["new_matches"] += int(row.is_match)
        else:
            stats["errors"] += 1
            logger.warning("MX-5 analysis failed for %s (attempt %d): %s",
                           listing.fb_id, row.attempts, row.error)

    mail = notify_pending()
    stats["emailed_matches"] = mail["matches"] if mail["emailed"] else 0
    stats["email_paths"] = mail["paths"]
    if mail["error"]:
        stats["email_error"] = mail["error"]
    logger.info("MX-5 report: %d candidate(s), %d analysed, %d error(s), %d skipped, "
                "%d new match(es), %d emailed, $%.2f", stats["candidates"], stats["analysed"],
                stats["errors"], stats["skipped"], stats["new_matches"],
                stats["emailed_matches"], stats["cost_usd"])
    return stats
