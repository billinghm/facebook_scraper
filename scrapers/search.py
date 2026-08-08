"""The search sweep: budgeted round-robin over (model × location) pairs.

The sweep grid is every enabled model crossed with every enabled anchor, which
grows fast — 30 models over 12 anchors is 360 pairs, several times more than
fits in a 30-minute cadence, and more request volume than a personal account
should be making.

So a run does **not** scan the whole grid. It scans the N stalest pairs and
stamps them, so every pair comes round in rotation. Adding models stretches the
revisit interval smoothly instead of overrunning the schedule; nothing needs
retuning, and there's no cliff. ``CarModel.priority`` weights staleness, so a
hot search comes round sooner than a background one.

Deduplication is structural rather than defensive: ``Listing.fb_id`` is
Facebook's own id and the primary key. The same car legitimately comes back many
times per run (Sydney and Canberra anchors both reach Goulburn; a "toyota camry"
and a "toyota" search both surface it), and every one of those is an upsert.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta

from ..db_instance import db
from ..logging_setup import logger
from ..models import (CarModel, Listing, PriceHistory, ScanState, SearchLocation,
                      utcnow)
from . import images
from .gql_client import GraphQLError, search as gql_search
from .parse import parse_search_payload

# Tuning knobs are read at CALL time, never at import time.
#
# This module gets imported the moment the package is touched (__init__ imports
# routes → refresh → runner → here), which happens before tasks.py has finished
# parsing its arguments. Binding these at import time silently ignored
# `--limit`, so a one-pair smoke test swept the entire grid instead.
DEFAULT_SWEEP_BUDGET = 60
DEFAULT_DETAIL_PAGE_SIZE = 24
PAGE_SIZE = DEFAULT_DETAIL_PAGE_SIZE


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def sweep_budget() -> int:
    """How many (model, location) pairs one run may scan."""
    return _env_int("FB_SWEEP_BUDGET", DEFAULT_SWEEP_BUDGET)


def lookback_pages() -> int:
    """0 = incremental (stop when a page adds nothing new). N = force N pages,
    for a deliberate backfill after adding a model or widening an anchor."""
    return _env_int("FB_LOOKBACK_PAGES", 0)


def max_pages() -> int:
    """Hard ceiling so a pathological search can't paginate forever."""
    return _env_int("FB_MAX_PAGES", 10)


def min_interval() -> float:
    """Minimum seconds between requests. Low volume is the whole safety argument."""
    try:
        return float(os.environ.get("FB_MIN_INTERVAL", 1.5))
    except (TypeError, ValueError):
        return 1.5


_last_request_at = 0.0


def _throttle() -> None:
    global _last_request_at
    wait = min_interval() - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    _last_request_at = time.monotonic()


# ── Choosing what to scan ─────────────────────────────────────────────────────
def _pair_staleness(state: ScanState | None, priority: int, now: datetime) -> float:
    """Higher sorts first. Never-scanned pairs always win."""
    if state is None or state.last_scanned_at is None:
        return float("inf")
    age_minutes = (now - state.last_scanned_at).total_seconds() / 60.0
    return age_minutes * max(priority, 1)


def select_pairs(budget: int | None = None) -> list[tuple[CarModel, SearchLocation]]:
    """The stalest ``budget`` (model, location) pairs, priority-weighted.

    ``budget`` defaults to the env value read *now* — not at import time, so
    `tasks.py --limit N` is honoured.
    """
    budget = sweep_budget() if budget is None else budget
    models = CarModel.query.filter_by(enabled=True).all()
    locations = SearchLocation.query.filter_by(enabled=True).all()
    if not models or not locations:
        return []

    states = {(s.model_id, s.location_id): s for s in ScanState.query.all()}
    now = utcnow()

    scored = [
        (_pair_staleness(states.get((m.id, loc.id)), m.priority, now), m, loc)
        for m in models for loc in locations
    ]
    scored.sort(key=lambda row: row[0], reverse=True)
    return [(m, loc) for _, m, loc in scored[:budget]]


def _stamp(model_id: int, location_id: int, seen: int, new: int) -> None:
    state = db.session.get(ScanState, (model_id, location_id))
    if state is None:
        state = ScanState(model_id=model_id, location_id=location_id)
        db.session.add(state)
    state.last_scanned_at = utcnow()
    state.last_result_count = seen
    state.last_new_count = new


# ── Writing results ───────────────────────────────────────────────────────────
def upsert_listing(data: dict, location_id: int) -> bool:
    """Insert or refresh one listing. Returns True if it was new.

    Price changes append to PriceHistory; unchanged prices don't, which is what
    keeps that table small enough to be worth reading in full later.
    """
    import json

    fb_id = data["fb_id"]
    listing = db.session.get(Listing, fb_id)
    is_new = listing is None
    now = utcnow()

    if is_new:
        listing = Listing(fb_id=fb_id, first_seen_at=now, found_via_location_id=location_id)
        db.session.add(listing)

    previous_price = None if is_new else listing.price_amount

    for field in ("url", "title", "price_amount", "price_currency", "formatted_price",
                  "location_text", "location_state", "location_lat", "location_lng",
                  "seller_name", "seller_id", "is_sold"):
        value = data.get(field)
        if value is not None:
            setattr(listing, field, value)

    # Only fill vehicle hints while the authoritative detail payload is absent —
    # a guess from the title must never overwrite Facebook's own attributes.
    if listing.detail_fetched_at is None:
        for field in ("year", "odometer_km", "transmission", "fuel_type"):
            if data.get(field) is not None:
                setattr(listing, field, data[field])

    listing.last_seen_at = now
    listing.is_active = True
    if data.get("_raw") is not None:
        try:
            listing.raw_search_json = json.dumps(data["_raw"], separators=(",", ":"))
        except (TypeError, ValueError):
            pass

    if is_new:
        # Seed the history so a later change has something to compare against.
        db.session.add(PriceHistory(listing_id=fb_id, seen_at=now,
                                    price_amount=data.get("price_amount")))
        if data.get("photo_url"):
            listing.thumbnail_path = images.cache_image(fb_id, data["photo_url"])
    elif data.get("price_amount") is not None and data["price_amount"] != previous_price:
        db.session.add(PriceHistory(listing_id=fb_id, seen_at=now,
                                    price_amount=data["price_amount"]))
        logger.info("Price change on %s: %s -> %s", fb_id, previous_price, data["price_amount"])
        if not listing.thumbnail_path and data.get("photo_url"):
            listing.thumbnail_path = images.cache_image(fb_id, data["photo_url"])

    return is_new


def scan_pair(model: CarModel, location: SearchLocation) -> tuple[int, int]:
    """Scan one (model, location) pair. Returns (seen, new).

    A model may carry several search terms ("mx-5, miata"), since Facebook has
    no OR syntax. All of them are searched within this pair's slot rather than
    becoming separate pairs, so the round-robin rotation and ScanState stay
    keyed on (model, location) — a model with three terms simply costs three
    times as much inside its own turn.
    """
    seen = new = 0
    for term in model.search_terms:
        term_seen, term_new = _scan_term(model, location, term)
        seen += term_seen
        new += term_new
    return seen, new


def _scan_term(model: CarModel, location: SearchLocation, term: str) -> tuple[int, int]:
    """Page through one search term at one location."""
    seen = new = 0
    cursor = None
    forced_pages = lookback_pages()

    for page in range(1, max_pages() + 1):
        _throttle()
        try:
            payload = gql_search(
                query=term,
                latitude=location.latitude, longitude=location.longitude,
                radius_km=location.radius_km, cursor=cursor, count=PAGE_SIZE,
                # Filter at the source so junk never reaches the matcher. Year
                # bounds have no equivalent filter, so those stay UI-side.
                price_min=model.min_price, price_max=model.max_price,
            )
        except GraphQLError as exc:
            logger.warning("Search failed for %r (%s) @ %s (page %d): %s",
                           term, model.display_name, location.name, page, exc)
            break

        listings, page_info = parse_search_payload(payload)
        if not listings:
            break

        page_new = sum(upsert_listing(data, location.id) for data in listings)
        seen += len(listings)
        new += page_new
        db.session.commit()

        # Incremental stop: results are newest-first, so a page with nothing new
        # means everything beyond it is older and already stored.
        if forced_pages:
            forced_pages -= 1
            if forced_pages == 0:
                break
        elif page_new == 0:
            break

        cursor = page_info.get("end_cursor")
        if not cursor or not page_info.get("has_next_page"):
            break

    return seen, new


def deactivate_stale(days: int = 14) -> int:
    """Flag listings nothing has seen for a while as inactive.

    Never deleted — a sold car is still evidence of what the market did, and the
    analysis layer will want that history.
    """
    cutoff = utcnow() - timedelta(days=days)
    stale = (Listing.query
             .filter(Listing.is_active.is_(True), Listing.last_seen_at < cutoff)
             .all())
    for listing in stale:
        listing.is_active = False
    if stale:
        db.session.commit()
        logger.info("Marked %d listings inactive (unseen for %d days)", len(stale), days)
    return len(stale)


def main() -> dict:
    """One budgeted sweep. Called by runner.py as the 'search' step."""
    pairs = select_pairs()
    if not pairs:
        logger.warning("Nothing to sweep — check that models and locations are enabled.")
        return {"pairs": 0, "seen": 0, "new": 0}

    total_seen = total_new = 0
    logger.info("Sweeping %d of %d pairs (budget %d)", len(pairs),
                CarModel.query.filter_by(enabled=True).count()
                * SearchLocation.query.filter_by(enabled=True).count(), sweep_budget())

    for model, location in pairs:
        try:
            seen, new = scan_pair(model, location)
        except Exception:
            # One bad pair must not abort the sweep — stamp it so the rotation
            # moves on rather than retrying it every run.
            logger.exception("Pair failed: %s @ %s", model.display_name, location.name)
            seen = new = 0
        finally:
            _stamp(model.id, location.id, seen, new)
            db.session.commit()

        total_seen += seen
        total_new += new
        if new:
            logger.info("  %-28s @ %-14s %3d seen, %3d new",
                        model.display_name, location.name, seen, new)

    deactivate_stale()
    logger.info("Sweep complete: %d pairs, %d seen, %d new", len(pairs), total_seen, total_new)
    return {"pairs": len(pairs), "seen": total_seen, "new": total_new}
