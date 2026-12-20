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

from .. import pacing
from ..db_instance import db
from ..logging_setup import logger
from ..models import (SOURCE_FACEBOOK, Listing, ListingPhoto, PriceHistory,
                      WatchedListing, listing_categories, utcnow)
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
    return _env_int("FB_DETAIL_BUDGET", 15)


def report_fill_budget() -> int:
    """Listings enriched right before a report, after its searches."""
    return _env_int("FB_REPORT_FILL_BUDGET", 40)


def recheck_budget() -> int:
    """Classified listings whose item page is re-fetched per run to confirm they
    are still for sale. 0 disables rechecks."""
    return _env_int("FB_RECHECK_BUDGET", 8)


def recheck_min_age_hours() -> int:
    """A listing is rechecked only once this long has passed since it was last
    checked AND since a search last saw it (a search sighting is as good as a
    check: the listing was live and its price came with it)."""
    return _env_int("FB_RECHECK_MIN_AGE_HOURS", 48)


def watched_min_age_hours() -> int:
    """The same for a car on the watchlist, which goes to the front of the queue."""
    return _env_int("FB_WATCHED_MIN_AGE_HOURS", 3)


# ── Removed listings ──────────────────────────────────────────────────────────
# Logged out, Facebook doesn't say a removed listing is gone: it redirects the
# item page to its login page. Live listings load fine logged out, so a login
# redirect for a listing no search has seen for WALL_UNSEEN_DAYS, seen again at
# least WALL_REPEAT_HOURS after the first one, is taken as gone. If a listing a
# search saw in the last day is redirected too, Facebook is walling everything,
# and nothing is marked gone for the rest of the process.
WALL_UNSEEN_DAYS = 3
WALL_REPEAT_HOURS = 20
_walls_unreliable = False


def _login_wall(fb_id: str) -> bool:
    """A login redirect for this listing: returns whether it now counts as
    gone. Records the first redirect; the caller commits."""
    global _walls_unreliable
    from datetime import timedelta
    listing = db.session.get(Listing, str(fb_id))
    if listing is None:
        return False
    now = utcnow()
    if listing.last_seen_at is not None and listing.last_seen_at > now - timedelta(days=1):
        if not _walls_unreliable:
            logger.warning("Listing %s, seen by a search in the last day, redirected to the "
                           "login page: not marking any listing gone this run", fb_id)
        _walls_unreliable = True
        return False
    if _walls_unreliable:
        return False
    first = listing.login_wall_at
    if first is None:
        listing.login_wall_at = now
        return False
    unseen = (listing.last_seen_at is None
              or listing.last_seen_at < now - timedelta(days=WALL_UNSEEN_DAYS))
    return unseen and now - first >= timedelta(hours=WALL_REPEAT_HOURS)


def confirm_max_age_hours() -> int:
    """Before an email, a Facebook listing in it whose item page was last
    checked longer ago than this is checked again. 0 disables it."""
    return _env_int("FB_CONFIRM_MAX_AGE_HOURS", 2)


def max_gallery() -> int:
    return _env_int("FB_MAX_GALLERY", 12)


def min_interval() -> float:
    return pacing.min_interval()

ITEM_URL = "https://www.facebook.com/marketplace/item/{}/"
_JSON_BLOB = re.compile(r'<script type="application/json"[^>]*>(.*?)</script>', re.S)


def _throttle() -> None:
    pacing.wait()


def _cookies() -> dict:
    """Item pages carry the same data logged out, so they are fetched without
    the login unless FB_DETAIL_LOGGED_IN=1 (and never in logged-out-only mode):
    the account then only ever searches."""
    from ..login_mode import logged_out_only
    on = os.environ.get("FB_DETAIL_LOGGED_IN", "0").strip().lower() in ("1", "true", "yes", "on")
    if logged_out_only() or not on:
        return {}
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

    Only Facebook ids are numeric. An auction lot's id ("pickles-123") has no
    page here, and asking Facebook about it would 404 and read as "gone", so
    refuse it outright: this is the backstop behind the per-caller filters.
    """
    if not str(fb_id).isdigit():
        return None, False
    if pacing.quiet_now():
        logger.debug("Quiet hours: not fetching %s", fb_id)
        return None, False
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

    if "/login" in str(getattr(resp, "url", "") or ""):
        return None, _login_wall(fb_id)

    html = resp.text
    blobs = extract_json_blobs(html)
    parsed = parse_detail_payload(blobs, fb_id=fb_id)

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
    listing.login_wall_at = None          # the page loads: not removed
    for field in ("description", "posted_at", "year", "make", "model", "variant",
                  "body_style", "transmission", "fuel_type", "odometer_km",
                  "condition", "colour_ext", "colour_int", "drivetrain", "engine",
                  "seller_join_time", "seller_rating", "seller_rating_count",
                  "seller_ratings_private"):
        value = parsed.get(field)
        if value not in (None, "", [], {}):
            setattr(listing, field, value)

    urls = parsed.get("photo_urls") or []
    if urls:
        # Keyed by position, not URL: Facebook's photo URLs are signed and
        # rotate, so on a re-fetch every URL is new while the gallery is the
        # same. Refresh the URL of a slot that hasn't been downloaded yet, add
        # slots that don't exist, and never touch a slot already cached.
        by_idx = {p.idx: p for p in listing.photos}
        for idx, url in enumerate(urls[:max_gallery()]):
            photo = by_idx.get(idx)
            if photo is None:
                db.session.add(ListingPhoto(listing_id=listing.fb_id, idx=idx, remote_url=url))
            elif not photo.local_path and photo.remote_url != url:
                photo.remote_url = url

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
    if listing.is_auction:
        # Auction lots keep their image URLs from ingest. They are plain
        # URLs, not signed Facebook ones, and there is no page to refetch.
        downloaded = 0
        for photo in pending:
            path = images.cache_image(f"{listing.fb_id}_{photo.idx}", photo.remote_url)
            if path:
                photo.local_path = path
                downloaded += 1
        if downloaded:
            db.session.commit()
        return downloaded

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


def main(budget: int | None = None) -> dict:
    """Enrich the newest un-enriched listings, up to the budget (FB_DETAIL_BUDGET,
    or ``budget``)."""
    budget = detail_budget() if budget is None else budget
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
    # Three tiers, not two. Category listings first: their faults live in the
    # description, so they cannot even be classified until enriched, and a
    # local hunt is small enough to clear in a run or two. Model matches next:
    # already classified from the title, enrichment adds the listing date and
    # the specs. So are cars marked below market: the description is what says
    # whether one is a bargain or a wreck. Then the bulk, newest first.
    tier = db.case(
        (db.or_(in_category, Listing.found_via_category_id.isnot(None)), 0),
        (db.or_(Listing.car_model_id.isnot(None), Listing.below_market.isnot(None)), 1),
        else_=2,
    )
    pending = (Listing.query
               .filter(Listing.detail_fetched_at.is_(None), Listing.is_active.is_(True),
                       Listing.source == SOURCE_FACEBOOK)
               .order_by(tier, Listing.first_seen_at.desc())
               .limit(budget).all()) if budget > 0 and not pacing.quiet_now() else []

    stats = {"attempted": len(pending), "enriched": 0, "gone": 0, "missed": 0}
    if not pending:
        return stats

    logger.info("Enriching %d listings (budget %d)", len(pending), budget)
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


def report_fill() -> dict:
    """Right before a report, after its searches: enrich what they found, up to
    FB_REPORT_FILL_BUDGET, so the report judges listings with their
    descriptions and specs. Same queue and order as :func:`main`."""
    return main(budget=report_fill_budget())


def confirm_live(listings) -> dict:
    """Just before an email: re-fetch the item page of each Facebook listing
    about to go in it unless it was checked in the last
    FB_CONFIRM_MAX_AGE_HOURS, so a car that sold since it was found (or since
    the last recheck) is left out instead of emailed. The caller drops any
    listing this marks sold or gone. Same rules as :func:`recheck`: a 404 or
    "isn't available" is gone, a sold flag is sold, and a fetch that fails
    changes nothing. Needs the scrape lock (every caller holds it)."""
    stats = {"checked": 0, "sold": 0, "gone": 0, "missed": 0}
    hours = confirm_max_age_hours()
    if hours <= 0:
        return stats
    from datetime import timedelta
    cutoff = utcnow() - timedelta(hours=hours)
    seen = set()
    for listing in listings:
        if (listing.fb_id in seen or listing.source != SOURCE_FACEBOOK
                or not str(listing.fb_id).isdigit()
                or not listing.is_active or listing.is_sold):
            continue
        seen.add(listing.fb_id)
        last = listing.last_checked_at or listing.detail_fetched_at
        if last is not None and last >= cutoff:
            continue
        parsed, gone = fetch_detail(listing.fb_id)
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
                logger.info("Price change on %s (pre-email check): %s -> %s",
                            listing.fb_id, listing.price_amount, price)
                listing.price_amount = price
                if parsed.get("formatted_price"):
                    listing.formatted_price = parsed["formatted_price"]
                db.session.add(PriceHistory(listing_id=listing.fb_id, seen_at=now,
                                            price_amount=price))
        else:
            stats["missed"] += 1
        db.session.commit()
    if stats["checked"]:
        logger.info("Pre-email check: %d listing(s), %d sold, %d gone, %d unreadable",
                    stats["checked"], stats["sold"], stats["gone"], stats["missed"])
    return stats


def still_for_sale(listing: Listing) -> bool:
    return bool(listing.is_active) and not listing.is_sold


def recheck() -> dict:
    """Re-fetch the item pages of classified listings: still for sale, and at
    what price?

    "Not seen by a sweep" is not evidence a car is gone (see
    search.deactivate_stale), and for the listings you actually look at,
    category members and model matches, a stale "available" is what sends you
    to a car that sold last week. The item page is the authority: a 404 or
    Facebook's "isn't available" means gone; a sold flag means sold; otherwise
    the listing is live and its current price comes back with the page, so a
    drop lands in PriceHistory even when no search would have surfaced it.

    Least-recently-checked first, ``FB_RECHECK_BUDGET`` per run: a small local
    hunt is re-verified every few runs while a large model corpus cycles slowly.
    Listings never enriched are left to ``main``; that fetch is their first
    check. Watched ones (watchlist.py) come first, whatever they are, and far
    more often: you asked to be told when the price moves.
    """
    budget = recheck_budget()
    stats = {"checked": 0, "live": 0, "gone": 0, "sold": 0, "price_changes": 0, "missed": 0}
    if budget <= 0 or pacing.quiet_now():
        return stats
    from datetime import timedelta
    cutoff = utcnow() - timedelta(hours=recheck_min_age_hours())

    in_category = (db.session.query(listing_categories.c.listing_id)
                   .filter(listing_categories.c.listing_id == Listing.fb_id)
                   .exists())
    watched = Listing.fb_id.in_(db.session.query(WatchedListing.listing_id))
    looked = db.func.coalesce(Listing.last_checked_at, Listing.detail_fetched_at)
    soon = utcnow() - timedelta(hours=watched_min_age_hours())
    pending = (Listing.query
               .filter(Listing.is_active.is_(True), Listing.is_sold.is_(False),
                       Listing.source == SOURCE_FACEBOOK,
                       db.or_(db.and_(watched, db.or_(looked.is_(None), looked <= soon)),
                              db.and_(Listing.detail_fetched_at.isnot(None), looked <= cutoff,
                                      db.or_(Listing.last_seen_at.is_(None), Listing.last_seen_at <= cutoff),
                                      db.or_(Listing.car_model_id.isnot(None), in_category))))
               .order_by(db.case((watched, 0), else_=1), looked.asc())
               .limit(budget).all())
    stats["checked"] = len(pending)
    if not pending:
        return stats

    logger.info("Rechecking %d listings (budget %d)", len(pending), budget)
    for listing in pending:
        parsed, gone = fetch_detail(listing.fb_id)
        now = utcnow()
        listing.last_checked_at = now
        if gone:
            listing.is_active = False
            stats["gone"] += 1
        elif parsed:
            # The page exists, so the listing is live: this counts as a sighting.
            listing.last_seen_at = now
            listing.is_active = True
            stats["live"] += 1
            if parsed.get("is_sold"):
                listing.is_sold = True
                stats["sold"] += 1
            price = parsed.get("price_amount")
            if price is not None and price != listing.price_amount:
                logger.info("Price change on %s (recheck): %s -> %s",
                            listing.fb_id, listing.price_amount, price)
                listing.price_amount = price
                if parsed.get("formatted_price"):
                    listing.formatted_price = parsed["formatted_price"]
                db.session.add(PriceHistory(listing_id=listing.fb_id, seen_at=now,
                                            price_amount=price))
                stats["price_changes"] += 1
            # Sellers edit descriptions ("price drop", "sale pending") and
            # photos; keep the enriched copy current too.
            apply_detail(listing, parsed)
        else:
            stats["missed"] += 1
        db.session.commit()

    logger.info("Recheck complete: %s", stats)
    return stats
