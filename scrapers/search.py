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

import json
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


def searches_per_day() -> float:
    """Facebook search requests (one per results page) the rotation may make per
    day, spread evenly over the runs. 0 = no daily allowance: every run scans
    FB_SWEEP_BUDGET + FB_CATEGORY_BUDGET pairs, as it used to.

    Searching the whole grid every half hour (~3,000 searches a day) got the
    scraper's account blocked from search on 2026-12-03, so this is on by
    default. The refresh before the MX-5 report is outside it."""
    try:
        return max(0.0, float(os.environ.get("FB_SEARCHES_PER_DAY", 80)))
    except (TypeError, ValueError):
        return 80.0


def search_burst() -> float:
    """Most searches that can build up, e.g. after the server has been off: it
    restarts with this many, not with a day's worth at once."""
    try:
        return max(1.0, float(os.environ.get("FB_SEARCH_BURST", 4)))
    except (TypeError, ValueError):
        return 4.0


def sold_budget() -> int:
    """How many (model, location) pairs one run may search for SOLD listings.
    0 turns the sold pass off."""
    return _env_int("FB_SOLD_BUDGET", 8)


def sold_hours() -> int:
    """A pair's sold search is redone at most this often. Sold listings pile up
    slowly, so once a day is plenty and keeps the extra volume small."""
    return _env_int("FB_SOLD_HOURS", 24)


def sold_pages() -> int:
    """Pages per sold search (24 listings each), newest first."""
    return max(1, _env_int("FB_SOLD_PAGES", 2))


def min_interval() -> float:
    """Minimum seconds between requests. Low volume is the whole safety argument."""
    try:
        return float(os.environ.get("FB_MIN_INTERVAL", 1.5))
    except (TypeError, ValueError):
        return 1.5


_last_request_at = 0.0
# Search requests made by this process; the daily allowance is spent from it.
_requests = 0


def _throttle() -> None:
    global _last_request_at
    wait = min_interval() - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    _last_request_at = time.monotonic()


# ── The daily search allowance ────────────────────────────────────────────────
# A token bucket in a small JSON file: it fills at searches_per_day() / 24 h,
# up to search_burst(), and each search request takes one. A pair is always
# finished once started (its later pages are what catch a busy day), so the
# balance can dip below zero; the next runs wait it off. Called under the
# scrape lock, so the file needs no lock of its own.
BUDGET_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "instance", "search_budget.json")


def _read_budget() -> dict:
    try:
        with open(BUDGET_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def available_searches(now: datetime | None = None) -> float:
    """The allowance right now (may be negative after an overdraft)."""
    now = now or utcnow()
    burst = search_burst()
    state = _read_budget()
    try:
        tokens = float(state["tokens"])
        last = datetime.fromisoformat(state["at"])
    except (KeyError, TypeError, ValueError):
        return burst
    hours = max(0.0, (now - last).total_seconds() / 3600.0)
    return min(burst, tokens + hours * searches_per_day() / 24.0)


def _save_budget(tokens: float, now: datetime) -> None:
    try:
        os.makedirs(os.path.dirname(BUDGET_PATH), exist_ok=True)
        tmp = BUDGET_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"tokens": round(tokens, 3), "at": now.isoformat()}, fh)
        os.replace(tmp, BUDGET_PATH)
    except OSError as exc:
        logger.warning("Couldn't save the search allowance: %s", exc)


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
    return [(m, loc) for _, m, loc in _scored_model_pairs()[:budget]]


def _scored_model_pairs() -> list[tuple[float, CarModel, SearchLocation]]:
    """Every enabled (model, location) pair with its staleness, stalest first."""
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
    return scored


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
                   category_id: int | None = None, *, sold: bool = False) -> bool:
    """Insert or refresh one listing. Returns True if it was new.

    ``sold`` is for rows from a Sold-filtered search: the listing is stored as
    sold and inactive, never revived as available.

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
    listing.is_active = not sold
    if sold:
        listing.is_sold = True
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
               category_ids: list[str] | None = None,
               sold: bool = False, pages: int | None = None) -> tuple[int, int]:
    """Page through one search term at one location.

    Takes the price bounds directly rather than a CarModel, because both axes
    page identically — only where the bounds come from differs. ``label`` is
    for the log line, so a failure names the model or category it came from.
    ``radius_km`` overrides the anchor's own radius (a local category searches
    a tighter circle than the national grid). For a local ``category``, every
    town the search returns is recorded as one the category covers.
    ``category_ids`` are Facebook's own category ids to filter to; ``None`` is
    vehicles only, which is what the model sweep always wants.

    ``sold`` asks Facebook's Sold filter instead (the listings come back with
    their last asking price) and stores them sold and inactive; it pages a
    fixed ``pages`` (default :func:`sold_pages`) rather than stopping at the
    first page with nothing new. ``pages`` also caps a normal search.
    """
    seen = new = 0
    cursor = None
    forced_pages = (pages or sold_pages()) if sold else lookback_pages()
    page_cap = min(max_pages(), pages) if pages else max_pages()
    # Towns this local category already knows, keyed for comparison, so a page
    # of 24 listings costs no queries to learn from.
    known_places = ({place_key(p.label): p for p in category.places}
                    if category is not None and category.is_local else None)

    global _requests
    for page in range(1, page_cap + 1):
        _throttle()
        _requests += 1
        try:
            payload = gql_search(
                query=term,
                latitude=location.latitude, longitude=location.longitude,
                radius_km=radius_km or location.radius_km, cursor=cursor, count=PAGE_SIZE,
                # Filter at the source so junk never reaches the matcher. Year
                # bounds have no equivalent filter, so those stay UI-side.
                price_min=price_min, price_max=price_max,
                category_ids=category_ids,
                available=not sold,
            )
        except GraphQLError as exc:
            logger.warning("Search failed for %r (%s) @ %s (page %d): %s",
                           term, label, location.name, page, exc)
            break

        listings, page_info = parse_search_payload(payload)
        if sold and listings:
            marked = [d for d in listings if d.get("is_sold")]
            if not marked:
                # The filter should only return sold (or pending) cars. A page
                # with none flagged means the filter was ignored, and storing
                # these as sold would poison the price comparison.
                logger.warning("Sold search for %r (%s) @ %s returned %d listings, none "
                               "marked sold; ignoring them", term, label, location.name,
                               len(listings))
                break
            listings = marked
        if not listings:
            break

        page_new = 0
        for data in listings:
            page_new += upsert_listing(data, location.id,
                                       category.id if category is not None else None,
                                       sold=sold)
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
    return [(cat, term, loc) for _, cat, term, loc in _scored_category_triples()[:budget]]


def _scored_category_triples():
    """Every searchable (category, term, location) with its staleness, stalest first."""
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
    return scored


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
        seen, new = _run_category_triple(cat, term, location)
        total_seen += seen
        total_new += new

    return {"pairs": len(triples), "seen": total_seen, "new": total_new}


def _run_category_triple(cat: SearchCategory, term, location: SearchLocation) -> tuple[int, int]:
    """Search one category term at one location, stamp it, log it."""
    seen = new = 0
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
    if new:
        logger.info("  %-28s @ %-14s %3d seen, %3d new",
                    f"{cat.name}/{term.term}"[:28], location.name, seen, new)
    return seen, new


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
        seen, new = _run_model_pair(model, location)
        total_seen += seen
        total_new += new

    return {"pairs": len(pairs), "seen": total_seen, "new": total_new}


def _run_model_pair(model: CarModel, location: SearchLocation) -> tuple[int, int]:
    """Search one (model, location) pair, stamp it, log it."""
    seen = new = 0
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
    if new:
        logger.info("  %-28s @ %-14s %3d seen, %3d new",
                    model.display_name, location.name, seen, new)
    return seen, new


def sweep_rotation(allowance: float) -> dict:
    """Spend ``allowance`` search requests on the stalest pairs of BOTH axes,
    one combined queue ordered by staleness. A pair once started is finished,
    so the spend can run a little past the allowance. Returns the usual
    pairs/seen/new plus per-axis totals and ``spent``."""
    queue = ([(score, "model", (m, loc)) for score, m, loc in _scored_model_pairs()]
             + [(score, "category", (cat, term, loc))
                for score, cat, term, loc in _scored_category_triples()])
    queue.sort(key=lambda row: row[0], reverse=True)
    axes = {"models": {"pairs": 0, "seen": 0, "new": 0},
            "categories": {"pairs": 0, "seen": 0, "new": 0}}
    start = _requests
    for _, axis, item in queue:
        if _requests - start >= allowance:
            break
        if axis == "model":
            seen, new = _run_model_pair(*item)
            totals = axes["models"]
        else:
            seen, new = _run_category_triple(*item)
            totals = axes["categories"]
        totals["pairs"] += 1
        totals["seen"] += seen
        totals["new"] += new
    m, c = axes["models"], axes["categories"]
    return {"pairs": m["pairs"] + c["pairs"], "seen": m["seen"] + c["seen"],
            "new": m["new"] + c["new"], "models": m, "categories": c,
            "spent": _requests - start}


# ── Sold listings ─────────────────────────────────────────────────────────────
# Facebook's Sold filter returns cars that sold (or are pending) with their last
# asking price. Those become gone-confirmed comparables for pricing.sold_proxy,
# which otherwise only learns "sold" from item-page rechecks. Kept to a small
# daily rotation over the hunted models so it adds little request volume.
def select_sold_pairs(budget: int | None = None) -> list[tuple[CarModel, SearchLocation]]:
    """Up to ``budget`` (model, location) pairs whose sold search is due:
    never done, or older than :func:`sold_hours`. Oldest first."""
    budget = sold_budget() if budget is None else budget
    if budget <= 0:
        return []
    models = CarModel.query.filter_by(enabled=True).all()
    locations = SearchLocation.query.filter_by(enabled=True).all()
    if not models or not locations:
        return []
    states = {(s.model_id, s.location_id): s for s in ScanState.query.all()}
    cutoff = utcnow() - timedelta(hours=sold_hours())
    due = []
    for m in models:
        for loc in locations:
            state = states.get((m.id, loc.id))
            last = state.last_sold_scan_at if state is not None else None
            if last is None or last < cutoff:
                due.append((last or datetime.min, -max(m.priority or 1, 1), m, loc))
    due.sort(key=lambda row: (row[0], row[1]))
    return [(m, loc) for _, _, m, loc in due[:budget]]


def _stamp_sold(model_id: int, location_id: int) -> None:
    state = db.session.get(ScanState, (model_id, location_id))
    if state is None:
        state = ScanState(model_id=model_id, location_id=location_id)
        db.session.add(state)
    state.last_sold_scan_at = utcnow()


def sweep_sold(pairs: list[tuple[CarModel, SearchLocation]] | None = None) -> dict:
    """One budgeted pass of Sold-filtered searches over the hunted models, or
    over the given ``pairs`` (those of them that are due)."""
    if pairs is None:
        pairs = select_sold_pairs()
    else:
        budget = sold_budget()
        due = {(m.id, loc.id) for m, loc in select_sold_pairs(budget=10**6)}
        pairs = [(m, loc) for m, loc in pairs if (m.id, loc.id) in due][:max(budget, 0)]
    if not pairs:
        return {"pairs": 0, "seen": 0, "new": 0}
    total_seen = total_new = 0
    logger.info("Sold search over %d pairs", len(pairs))
    for model, location in pairs:
        seen = new = 0
        try:
            for term in model.search_terms:
                s, n = _scan_term(term, location, price_min=model.min_price,
                                  price_max=model.max_price,
                                  label=f"sold/{model.display_name}", sold=True)
                seen += s
                new += n
        except Exception:
            logger.exception("Sold pair failed: %s @ %s", model.display_name, location.name)
        finally:
            _stamp_sold(model.id, location.id)
            db.session.commit()
        total_seen += seen
        total_new += new
        if seen:
            logger.info("  sold %-23s @ %-14s %3d seen, %3d new",
                        model.display_name[:23], location.name, seen, new)
    return {"pairs": len(pairs), "seen": total_seen, "new": total_new}


def _probe() -> int:
    """One page of the stalest model pair: does search answer at all?"""
    pairs = select_pairs(1)
    if not pairs:
        return 0
    model, location = pairs[0]
    term = model.search_terms[0] if model.search_terms else model.display_name
    seen, _ = _scan_term(term, location, price_min=model.min_price,
                         price_max=model.max_price, label=f"probe/{model.display_name}",
                         pages=1)
    return seen


def refresh(model_pairs: list[tuple[CarModel, SearchLocation]],
            category_triples: list, *, sold: bool = True) -> dict:
    """Search these pairs now, whatever the rotation or the daily allowance
    says: for a report that must see the latest listings (the MX-5 report).
    Each pair is stamped, so the rotation then leaves it alone for a while.
    With ``sold``, the model pairs whose sold search is due get one too.
    Skipped while Facebook search is blocked for the account."""
    from .. import health

    empty = {"pairs": 0, "seen": 0, "new": 0}
    if health.search_throttled():
        logger.warning("Facebook search is blocked; skipped the pre-report refresh")
        return {**empty, "skipped": "throttled", "sold": empty}
    seen = new = 0
    for model, location in model_pairs:
        s, n = _run_model_pair(model, location)
        seen, new = seen + s, new + n
    for cat, term, location in category_triples:
        s, n = _run_category_triple(cat, term, location)
        seen, new = seen + s, new + n
    sold_stats = sweep_sold(list(model_pairs)) if sold and seen else empty
    logger.info("Refresh: %d pairs, %d seen, %d new; sold: %d seen",
                len(model_pairs) + len(category_triples), seen, new, sold_stats["seen"])
    return {"pairs": len(model_pairs) + len(category_triples), "seen": seen, "new": new,
            "sold": sold_stats}


def main() -> dict:
    """One sweep. Called by runner.py as 'search'.

    With a daily allowance (FB_SEARCHES_PER_DAY, the default) a run spends what
    has built up since the last one on the stalest pairs of either axis, so the
    whole grid still comes round, just spread over the day. Without one (0) it
    scans FB_SWEEP_BUDGET model pairs and FB_CATEGORY_BUDGET category pairs.

    While search is known to be blocked (health.search_throttled), a run
    sends one probe search instead: piling more searches onto a blocked
    account only prolongs the block. When the probe sees listings the sweep
    resumes.

    Staleness is marked once at the very end, so a listing that either axis
    re-saw this run is not flipped inactive by the other.
    """
    from .. import health

    empty = {"pairs": 0, "seen": 0, "new": 0}
    rate = searches_per_day()
    now = utcnow()
    allowance = available_searches(now) if rate else None
    start = _requests

    def done(result: dict) -> dict:
        if allowance is not None:
            _save_budget(allowance - (_requests - start), now)
        return result

    if allowance is not None and allowance < 1:
        logger.info("Search allowance %.2f of %g a day: nothing to search this run",
                    allowance, rate)
        return done({**empty, "models": empty, "categories": empty, "budget": True})

    if health.search_throttled():
        probe_seen = _probe()
        if not probe_seen:
            logger.warning("Facebook search is still returning nothing; skipped the "
                           "sweep after one probe search (see the fb_search_throttled alert)")
            return done({**empty, "models": empty, "categories": empty, "throttled": True})
        logger.info("Probe search saw %d listings; resuming the sweep", probe_seen)

    if allowance is not None:
        result = sweep_rotation(allowance - (_requests - start))
        models, categories = result["models"], result["categories"]
    else:
        models = sweep_models()
        categories = sweep_categories()

    if not models["pairs"] and not categories["pairs"]:
        logger.warning("Nothing to sweep — check that models, categories and "
                       "locations are enabled.")
        return done({**empty, "models": models, "categories": categories})

    deactivate_stale()
    logger.info("Sweep complete: %d pairs, %d seen, %d new, %d search request(s) "
                "(models: %d pairs / %d new, categories: %d pairs / %d new)",
                models["pairs"] + categories["pairs"],
                models["seen"] + categories["seen"],
                models["new"] + categories["new"], _requests - start,
                models["pairs"], models["new"],
                categories["pairs"], categories["new"])
    return done({
        "pairs": models["pairs"] + categories["pairs"],
        "seen": models["seen"] + categories["seen"],
        "new": models["new"] + categories["new"],
        "models": models,
        "categories": categories,
    })
