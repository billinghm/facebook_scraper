"""Per-listing enrichment: description, vehicle attributes, photo gallery.

Detail comes from the item page's **embedded JSON** rather than a second
GraphQL query. Facebook ships the listing data inline in ``<script
type="application/json">`` blobs, so a plain authenticated GET gets everything
without needing to capture and maintain a second rotating query id. The blobs
feed straight into the same shape-based parser the search path uses.

Enrichment is budgeted (``FB_DETAIL_BUDGET``) because it costs one request per
listing, unlike the search sweep which gets 24 at a time.
"""
from __future__ import annotations

import json
import os
import re
import time

from ..db_instance import db
from ..logging_setup import logger
from ..models import Listing, ListingPhoto, listing_categories, utcnow
from . import images
from .parse import parse_detail_payload
from .session import INSTANCE_DIR, load_gql_session

# One full detail payload, kept for diagnosing extraction gaps.
DETAIL_SAMPLE_PATH = os.path.join(INSTANCE_DIR, "sample_detail_response.json")

try:
    from curl_cffi import requests as _http
    _IMPERSONATE = {"impersonate": "chrome"}
except ImportError:      # pragma: no cover - depends on the environment
    import requests as _http
    _IMPERSONATE = {}

TIMEOUT = 30

# Read at call time, not import time — see the note in search.py. This module is
# imported before tasks.py finishes parsing its arguments.
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def detail_budget() -> int:
    return _env_int("FB_DETAIL_BUDGET", 40)


def max_gallery() -> int:
    return _env_int("FB_MAX_GALLERY", 12)


def min_interval() -> float:
    try:
        return float(os.environ.get("FB_MIN_INTERVAL", 1.5))
    except (TypeError, ValueError):
        return 1.5

ITEM_URL = "https://www.facebook.com/marketplace/item/{}/"
_JSON_BLOB = re.compile(r'<script type="application/json"[^>]*>(.*?)</script>', re.S)

_last_request_at = 0.0


def _throttle() -> None:
    global _last_request_at
    wait = min_interval() - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    _last_request_at = time.monotonic()


def _cookies() -> dict:
    session = load_gql_session()
    return (session or {}).get("cookies") or {}


def extract_json_blobs(html: str) -> list:
    """Every parseable embedded JSON blob on the page.

    Facebook ships dozens per page and most are irrelevant; the parser walks
    them all rather than trying to identify the right one up front.
    """
    blobs = []
    for raw in _JSON_BLOB.findall(html):
        try:
            blobs.append(json.loads(raw))
        except ValueError:
            continue
    return blobs


def fetch_detail(fb_id: str) -> tuple[dict | None, bool]:
    """Fetch and parse one listing page.

    Returns ``(parsed, gone)``. ``gone`` is True only when Facebook explicitly
    says the listing no longer exists — a parse that simply finds nothing is
    treated as a transient miss, not a dead listing, so a shape change can't
    quietly deactivate the whole database.
    """
    _throttle()
    try:
        resp = _http.get(ITEM_URL.format(fb_id), cookies=_cookies(),
                         timeout=TIMEOUT, **_IMPERSONATE)
    except Exception as exc:
        logger.debug("Detail fetch failed for %s: %s", fb_id, exc)
        return None, False

    if resp.status_code == 404:
        return None, True
    if resp.status_code != 200:
        logger.debug("Detail fetch for %s returned HTTP %s", fb_id, resp.status_code)
        return None, False

    html = resp.text
    blobs = extract_json_blobs(html)
    parsed = parse_detail_payload(blobs)

    # Keep one full page payload on disk the first time, so the real field names
    # can be read off rather than guessed at when something doesn't extract.
    if not os.path.exists(DETAIL_SAMPLE_PATH):
        try:
            os.makedirs(os.path.dirname(DETAIL_SAMPLE_PATH), exist_ok=True)
            with open(DETAIL_SAMPLE_PATH, "w", encoding="utf-8") as fh:
                json.dump(blobs, fh, indent=2)
        except Exception:
            logger.debug("Couldn't save the detail sample (non-fatal)", exc_info=True)

    if not parsed.get("description") and not parsed.get("make") and not parsed.get("photo_urls"):
        # Distinguish "removed" from "we couldn't read it".
        if "isn't available" in html or "content isn't available" in html.lower():
            return None, True
        return None, False
    return parsed, False


def apply_detail(listing: Listing, parsed: dict) -> None:
    """Write parsed detail onto the listing. Facebook's own attributes win over
    the guesses the search sweep made from the title."""
    for field in ("description", "posted_at", "year", "make", "model", "variant",
                  "body_style", "transmission", "fuel_type", "odometer_km",
                  "condition", "colour_ext", "colour_int", "drivetrain", "engine"):
        value = parsed.get(field)
        if value not in (None, "", [], {}):
            setattr(listing, field, value)

    urls = parsed.get("photo_urls") or []
    if urls:
        existing = {p.remote_url for p in listing.photos}
        for idx, url in enumerate(urls[:max_gallery()]):
            if url not in existing:
                db.session.add(ListingPhoto(listing_id=listing.fb_id, idx=idx, remote_url=url))

    # Store the raw vehicle fields, not just the ones we mapped. A full page dump
    # would be megabytes per listing; every `vehicle_*` key Facebook sent is the
    # useful subset, and it's what lets an unmapped field be back-filled later
    # by re-parsing instead of re-scraping.
    try:
        listing.raw_detail_json = json.dumps(
            {"mapped": {k: v for k, v in parsed.items()
                        if k not in ("photo_urls", "_vehicle_raw")},
             "vehicle_raw": parsed.get("_vehicle_raw") or {}},
            separators=(",", ":"), default=str,
        )
    except (TypeError, ValueError):
        pass

    listing.detail_fetched_at = utcnow()


def ensure_gallery(listing: Listing) -> int:
    """Download any gallery images not yet cached. Called on first detail view.

    Facebook's photo URLs are signed and short-lived, so stored URLs go stale
    between enrichment and the first view. When every download fails, the page
    is re-fetched once for fresh URLs before giving up — otherwise a listing
    viewed a week after it was found would show an empty gallery forever.
    """
    pending = [p for p in listing.photos if not p.local_path]
    if not pending:
        return 0

    downloaded = 0
    for photo in pending:
        path = images.cache_image(f"{listing.fb_id}_{photo.idx}", photo.remote_url)
        if path:
            photo.local_path = path
            downloaded += 1

    if downloaded == 0:
        logger.info("Gallery URLs for %s look expired — refetching", listing.fb_id)
        parsed, _ = fetch_detail(listing.fb_id)
        for idx, url in enumerate((parsed or {}).get("photo_urls", [])[:max_gallery()]):
            photo = next((p for p in listing.photos if p.idx == idx), None)
            if photo is None or photo.local_path:
                continue
            photo.remote_url = url
            path = images.cache_image(f"{listing.fb_id}_{idx}", url)
            if path:
                photo.local_path = path
                downloaded += 1

    if downloaded:
        db.session.commit()
    return downloaded


def main() -> dict:
    """Enrich the newest un-enriched listings, up to the budget."""
    # Listings you care about first, newest within each group.
    #
    # The queue is dominated by junk the searches dragged in — 4,000 tyre and
    # parts listings against a few hundred actual cars. Spending a 40-request
    # budget on those means the cars you care about wait weeks for their
    # description, odometer and listing date.
    #
    # "Care about" spans both axes, and the third test is the one that isn't
    # obvious: a listing a CATEGORY SEARCH found counts even before it matches
    # anything. Facebook searches descriptions, so "project car" returns
    # listings whose titles never say it — and those only categorise once the
    # description has been fetched. Without this clause they would sit behind
    # every tyre in the queue, waiting for an enrichment that ranks them last
    # precisely because they haven't been enriched.
    in_category = (db.session.query(listing_categories.c.listing_id)
                   .filter(listing_categories.c.listing_id == Listing.fb_id)
                   .exists())
    deprioritised = db.and_(Listing.car_model_id.is_(None),
                            Listing.found_via_category_id.is_(None),
                            db.not_(in_category))
    pending = (Listing.query
               .filter(Listing.detail_fetched_at.is_(None), Listing.is_active.is_(True))
               # False (0) sorts before True (1), so the wanted ones lead.
               .order_by(deprioritised, Listing.first_seen_at.desc())
               .limit(detail_budget()).all())

    stats = {"attempted": len(pending), "enriched": 0, "gone": 0, "missed": 0}
    if not pending:
        return stats

    logger.info("Enriching %d listings (budget %d)", len(pending), detail_budget())
    for listing in pending:
        parsed, gone = fetch_detail(listing.fb_id)
        if gone:
            listing.is_active = False
            listing.detail_fetched_at = utcnow()
            stats["gone"] += 1
        elif parsed:
            apply_detail(listing, parsed)
            stats["enriched"] += 1
        else:
            stats["missed"] += 1
        db.session.commit()

    logger.info("Enrichment complete: %s", stats)
    return stats
