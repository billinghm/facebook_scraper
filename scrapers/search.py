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

from sqlalchemy.orm import joinedload, selectinload

from ..db_instance import db
from ..logging_setup import logger
from ..models import (SOURCE_FACEBOOK, CarModel, CategoryPlace, CategoryScanState,
                      Listing, PriceHistory, ScanState, SearchCategory,
                      SearchLocation, listing_categories, place_key, utcnow)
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
# Category terms are searched on their own rotation, so this is a separate
# dial. Smaller by default: the category grid is terms x anchors and a single
# category can carry a dozen searchable phrases.
DEFAULT_CATEGORY_BUDGET = 24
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


def category_budget() -> int:
    """How many (category term, location) pairs one run may scan. 0 disables
    the category axis entirely without touching the taxonomy."""
    return _env_int("FB_CATEGORY_BUDGET", DEFAULT_CATEGORY_BUDGET)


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
def upsert_listing(data: dict, location_id: int,
                   category_id: int | None = None) -> bool:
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
                  "seller_name", "seller_id", "is_sold", "fb_category_id"):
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
    # First finder wins: this records where the listing came from, and that
    # doesn't change just because another category's search saw it later.
    if category_id is not None and listing.found_via_category_id is None:
        listing.found_via_category_id = category_id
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
        term_seen, term_new = _scan_term(
            term, location, price_min=model.min_price, price_max=model.max_price,
            label=model.display_name,
        )
        seen += term_seen
        new += term_new
    return seen, new


def _scan_term(term: str, location: SearchLocation, *, price_min: int | None = None,
               price_max: int | None = None, label: str = "",
               category: SearchCategory | None = None,
               radius_km: int | None = None,
               category_ids: list[str] | None = None) -> tuple[int, int]:
    """Page through one search term at one location.

    Takes the price bounds directly rather than a CarModel, because both axes
    page identically — only where the bounds come from differs. ``label`` is
    for the log line, so a failure names the model or category it came from.
    ``radius_km`` overrides the anchor's own radius (a local category searches
    a tighter circle than the national grid). For a local ``category``, every
    town the search returns is recorded as one the category covers.
    ``category_ids`` are Facebook's own category ids to filter to; ``None`` is
    vehicles only, which is what the model sweep always wants.
    """
    seen = new = 0
    cursor = None
    forced_pages = lookback_pages()
    # Towns this local category already knows, keyed for comparison, so a page
    # of 24 listings costs no queries to learn from.
    known_places = ({place_key(p.label): p for p in category.places}
                    if category is not None and category.is_local else None)

    for page in range(1, max_pages() + 1):
        _throttle()
        try:
            payload = gql_search(
                query=term,
                latitude=location.latitude, longitude=location.longitude,
                radius_km=radius_km or location.radius_km, cursor=cursor, count=PAGE_SIZE,
                # Filter at the source so junk never reaches the matcher. Year
                # bounds have no equivalent filter, so those stay UI-side.
                price_min=price_min, price_max=price_max,
                category_ids=category_ids,
            )
        except GraphQLError as exc:
            logger.warning("Search failed for %r (%s) @ %s (page %d): %s",
                           term, label, location.name, page, exc)
            break

        listings, page_info = parse_search_payload(payload)
        if not listings:
            break

        page_new = 0
        for data in listings:
            page_new += upsert_listing(data, location.id,
                                       category.id if category is not None else None)
            if known_places is not None:
                _learn_place(category, data.get("location_text"), known_places)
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


def _learn_place(category: SearchCategory, label: str | None,
                 known: dict[str, CategoryPlace]) -> None:
    """Record that a local category's own search returned a listing in ``label``.

    This does NOT mean the label is inside the category's radius: Facebook pads
    thin result sets with listings from further away, so a Brisbane search
    happily returns Port Macquarie and Rockhampton. The place is learned either
    way (the label is all a listing has) and geo.py later geocodes it, measures
    its distance from the anchor and auto-disables it if it is far outside the
    radius. Re-seeing a town bumps its count.
    """
    if not label:
        return
    key = place_key(label)
    place = known.get(key)
    if place is None:
        place = CategoryPlace(category_id=category.id, label=label.strip(), source="learned")
        db.session.add(place)
        known[key] = place
    place.seen_count = (place.seen_count or 0) + 1


def _category_locations(cat: SearchCategory,
                        national: list[SearchLocation]) -> list[SearchLocation]:
    """Where a category is searched from.

    A local category has exactly one anchor and is searched from it whether or
    not that anchor is enabled for the national grid — pinning IS the enabling.
    A local category whose anchor row has gone (deleted underneath it, on a
    database whose migrated column carries no FK) is searched from NOWHERE
    rather than silently becoming a national sweep.
    """
    if cat.is_local:
        if cat.location is None:
            logger.warning("Category %r is pinned to a missing anchor — not searched", cat.name)
            return []
        return [cat.location]
    return national


# ── The category axis ─────────────────────────────────────────────────────────
# Its own rotation, its own budget, its own state table. The two axes grow
# independently: adding a dozen "fixer" phrases must not push the car models you
# are actually hunting to the back of the queue, and vice versa. Sharing one
# budget would make every category term a tax on the model sweep.
def select_category_pairs(budget: int | None = None):
    """The stalest ``budget`` (category, term, location) triples.

    Mirrors :func:`select_pairs`, but the unit of work is a *term* rather than a
    category: each term is its own Facebook query, so each needs its own slot in
    the rotation. Only ``searchable_terms`` count — a match-only term costs
    nothing here, which is the point of the flag. A local category contributes
    one location per term instead of every enabled anchor, so its whole grid is
    small enough to come round every run.
    """
    budget = category_budget() if budget is None else budget
    if budget <= 0:
        return []

    categories = (SearchCategory.query
                  .options(selectinload(SearchCategory.terms),
                           joinedload(SearchCategory.location))
                  .filter(SearchCategory.enabled.is_(True)).all())
    national = SearchLocation.query.filter_by(enabled=True).all()
    if not categories:
        return []

    states = {(s.term_id, s.location_id): s for s in CategoryScanState.query.all()}
    now = utcnow()

    scored = []
    for cat in categories:
        for term in cat.searchable_terms:
            for loc in _category_locations(cat, national):
                scored.append((_pair_staleness(states.get((term.id, loc.id)), cat.priority, now),
                               cat, term, loc))
    scored.sort(key=lambda row: row[0], reverse=True)
    return [(cat, term, loc) for _, cat, term, loc in scored[:budget]]


def _stamp_category(term_id: int, location_id: int, seen: int, new: int) -> None:
    state = db.session.get(CategoryScanState, (term_id, location_id))
    if state is None:
        state = CategoryScanState(term_id=term_id, location_id=location_id)
        db.session.add(state)
    state.last_scanned_at = utcnow()
    state.last_result_count = seen
    state.last_new_count = new


def category_pair_total() -> int:
    """Size of the full category grid, for the "N of M" log line. A local
    category contributes one anchor; a national one every enabled anchor."""
    anchors = SearchLocation.query.filter_by(enabled=True).count()
    return sum(len(c.searchable_terms) * (1 if c.is_local else anchors)
               for c in SearchCategory.query.filter_by(enabled=True).all())


def sweep_categories() -> dict:
    """One budgeted pass over the category axis."""
    triples = select_category_pairs()
    if not triples:
        return {"pairs": 0, "seen": 0, "new": 0}

    total_seen = total_new = 0
    logger.info("Sweeping %d of %d category pairs (budget %d)",
                len(triples), category_pair_total(), category_budget())

    for cat, term, location in triples:
        try:
            seen, new = _scan_term(
                term.term, location, price_min=cat.min_price,
                price_max=cat.max_price, label=f"{cat.name}/{term.term}",
                category=cat, radius_km=cat.effective_radius(location),
                category_ids=cat.fb_category_ids,
            )
        except Exception:
            # One bad pair must not abort the sweep — stamp it so the rotation
            # moves on rather than retrying it every run.
            logger.exception("Category pair failed: %s @ %s", term.term, location.name)
            seen = new = 0
        finally:
            _stamp_category(term.id, location.id, seen, new)
            db.session.commit()

        total_seen += seen
        total_new += new
        if new:
            logger.info("  %-28s @ %-14s %3d seen, %3d new",
                        f"{cat.name}/{term.term}"[:28], location.name, seen, new)

    return {"pairs": len(triples), "seen": total_seen, "new": total_new}


def deactivate_stale(days: int = 14) -> int:
    """Flag UNCLASSIFIED listings nothing has seen for a while as inactive.

    Never deleted — a sold car is still evidence of what the market did, and the
    analysis layer will want that history.

    Classified listings (matched to a model, in a category, or awaiting review)
    are exempt, because for them "not seen" is not "gone": the sweep stops
    paginating at the first page with nothing new, so a live three-week-old car
    on page five is never re-seen; and after the server has been off for a
    fortnight a wall-clock cutoff would flip every classified listing at once.
    Their availability comes from re-fetching the item page instead — see
    ``scrapers.detail.recheck``. For the unclassified bulk (tyres, parts, other
    cars) accuracy doesn't matter, and this keeps the "everything available"
    view from filling with ghosts.
    """
    cutoff = utcnow() - timedelta(days=days)
    in_category = (db.session.query(listing_categories.c.listing_id)
                   .filter(listing_categories.c.listing_id == Listing.fb_id)
                   .exists())
    stale = (Listing.query
             .filter(Listing.source == SOURCE_FACEBOOK,   # auction lots expire by auction_end
                     Listing.is_active.is_(True), Listing.last_seen_at < cutoff,
                     Listing.car_model_id.is_(None), db.not_(in_category),
                     db.or_(Listing.review_state.is_(None),
                            Listing.review_state != "pending"))
             .all())
    for listing in stale:
        listing.is_active = False
    if stale:
        db.session.commit()
        logger.info("Marked %d unclassified listings inactive (unseen for %d days)",
                    len(stale), days)
    return len(stale)


def sweep_models() -> dict:
    """One budgeted pass over the model axis."""
    pairs = select_pairs()
    if not pairs:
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

    return {"pairs": len(pairs), "seen": total_seen, "new": total_new}


def main() -> dict:
    """One budgeted sweep across both axes. Called by runner.py as 'search'.

    The axes are swept independently and their budgets never mix, but staleness
    is marked once at the very end — a listing that either axis re-saw this run
    must not be flipped inactive by the other.
    """
    models = sweep_models()
    categories = sweep_categories()

    if not models["pairs"] and not categories["pairs"]:
        logger.warning("Nothing to sweep — check that models, categories and "
                       "locations are enabled.")
        return {"pairs": 0, "seen": 0, "new": 0, "models": models,
                "categories": categories}

    deactivate_stale()
    logger.info("Sweep complete: %d pairs, %d seen, %d new "
                "(models: %d pairs / %d new, categories: %d pairs / %d new)",
                models["pairs"] + categories["pairs"],
                models["seen"] + categories["seen"],
                models["new"] + categories["new"],
                models["pairs"], models["new"],
                categories["pairs"], categories["new"])
    return {
        "pairs": models["pairs"] + categories["pairs"],
        "seen": models["seen"] + categories["seen"],
        "new": models["new"] + categories["new"],
        "models": models,
        "categories": categories,
    }
