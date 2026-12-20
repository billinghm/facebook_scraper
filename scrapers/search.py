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
from datetime import datetime, timedelta

from sqlalchemy.orm import joinedload, selectinload

from .. import pacing
from ..db_instance import db
from ..logging_setup import logger
from ..models import (SOURCE_FACEBOOK, CarModel, CategoryPlace, CategoryScanState,
                      Listing, PriceHistory, ScanState, SearchCategory,
                      SearchLocation, WatchedListing, listing_categories, place_key, utcnow)
from . import images, public_search
from .bootstrap import SessionExpired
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
        return max(0.0, float(os.environ.get("FB_SEARCHES_PER_DAY", 40)))
    except (TypeError, ValueError):
        return 40.0


def search_burst() -> float:
    """Most searches that can build up, e.g. after the server has been off: it
    restarts with this many, not with a day's worth at once."""
    try:
        return max(1.0, float(os.environ.get("FB_SEARCH_BURST", 4)))
    except (TypeError, ValueError):
        return 4.0


def sold_pages() -> int:
    """Pages per sold search when the caller doesn't say (24 listings each)."""
    return max(1, _env_int("FB_SOLD_PAGES", 1))


def min_interval() -> float:
    """Minimum seconds between requests (pacing.py: a random gap from here up
    to FB_MAX_INTERVAL). Low volume is the whole safety argument."""
    return pacing.min_interval()


def sweep_logged_in() -> bool:
    """FB_SWEEP_LOGGED_IN=1: the sweep searches with the login. Off by default:
    the sweep runs logged out (first pages) and the login is kept for the
    report refreshes' deeper pages (see :func:`refresh`)."""
    return os.environ.get("FB_SWEEP_LOGGED_IN", "0").strip().lower() in ("1", "true", "yes", "on")


def topup_pages() -> int:
    """Most logged-in pages one top-up may fetch (its first repeats the
    logged-out page, the rest are what logged out can't reach)."""
    return max(2, _env_int("FB_TOPUP_PAGES", 4))


# Search requests made by this process; the daily allowance is spent from it.
_requests = 0
# While set (the sweep, a refresh's first pass), a search that doesn't say
# otherwise runs logged out.
_force_public = False


def _throttle() -> None:
    pacing.wait()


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
               sold: bool = False, pages: int | None = None,
               public: bool | None = None, fallback: bool = True,
               min_pages: int = 0) -> tuple[int, int]:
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

    ``public`` searches logged out (scrapers.public_search): the first page
    only, from the anchors Facebook has a public city page for. ``None`` (the
    default) means logged out exactly while health's fb_search_throttled or
    fb_session_expired alert is up: the account's search is blocked, or its
    login is dead. A logged-in search that finds the login dead raises that
    alert and, with ``fallback`` (the default), repeats this term logged out,
    so the run carries on instead of failing.

    ``min_pages`` keeps a logged-in search going past pages with nothing new
    until it has fetched that many (a top-up's first page repeats what the
    logged-out search just stored). In quiet hours nothing is searched.
    """
    from .. import health
    from ..login_mode import logged_out_only
    if pacing.quiet_now():
        logger.debug("Quiet hours: not searching %r", term)
        return 0, 0
    if logged_out_only():
        public = True
    elif public is None:
        public = _force_public or health.search_throttled() or health.session_dead()
    # Towns this local category already knows, keyed for comparison, so a page
    # of 24 listings costs no queries to learn from.
    known_places = ({place_key(p.label): p for p in category.places}
                    if category is not None and category.is_local else None)
    if public:
        return _scan_term_public(term, location, price_min=price_min, price_max=price_max,
                                 label=label, category=category, radius_km=radius_km,
                                 sold=sold, known_places=known_places)

    seen = new = 0
    cursor = None
    forced_pages = (pages or sold_pages()) if sold else lookback_pages()
    page_cap = min(max_pages(), pages) if pages else max_pages()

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
        except SessionExpired as exc:
            health.session_failed(str(exc))
            if not fallback:
                raise
            logger.warning("Facebook login is dead (%s); searching logged out from now on",
                           str(exc)[:160])
            if page == 1:
                return _scan_term_public(term, location, price_min=price_min,
                                         price_max=price_max, label=label, category=category,
                                         radius_km=radius_km, sold=sold,
                                         known_places=known_places)
            break

        listings, page_info = parse_search_payload(payload)
        stored = _store_page(listings, term, location, label=label, category=category,
                             sold=sold, known_places=known_places)
        if stored is None:
            break
        page_seen, page_new = stored
        seen += page_seen
        new += page_new

        # Incremental stop: results are newest-first, so a page with nothing new
        # means everything beyond it is older and already stored.
        if forced_pages:
            forced_pages -= 1
            if forced_pages == 0:
                break
        elif page_new == 0 and page >= min_pages:
            break

        cursor = page_info.get("end_cursor")
        if not cursor or not page_info.get("has_next_page"):
            break

    return seen, new


def _store_page(listings: list[dict], term: str, location: SearchLocation, *, label: str,
                category: SearchCategory | None, sold: bool,
                known_places: dict | None) -> tuple[int, int] | None:
    """Upsert one page of search results. Returns (seen, new), or None when
    there is nothing to keep (an empty page, or a Sold page with nothing sold)."""
    if sold and listings:
        marked = [d for d in listings if d.get("is_sold")]
        if not marked:
            # The filter should only return sold (or pending) cars. A page
            # with none flagged means the filter was ignored, and storing
            # these as sold would poison the price comparison.
            logger.warning("Sold search for %r (%s) @ %s returned %d listings, none "
                           "marked sold; ignoring them", term, label, location.name,
                           len(listings))
            return None
        listings = marked
    if not listings:
        return None
    page_new = 0
    for data in listings:
        page_new += upsert_listing(data, location.id,
                                   category.id if category is not None else None,
                                   sold=sold)
        if known_places is not None:
            _learn_place(category, data.get("location_text"), known_places)
    db.session.commit()
    return len(listings), page_new


def _scan_term_public(term: str, location: SearchLocation, *, price_min, price_max,
                      label: str, category: SearchCategory | None, radius_km: int | None,
                      sold: bool, known_places: dict | None) -> tuple[int, int]:
    """One logged-out search: first page only, and only from an anchor that has
    a public city page (others are skipped without a request)."""
    global _requests
    if public_search.city_slug(location.name) is None:
        logger.debug("No logged-out search from %s; skipped %r", location.name, term)
        return 0, 0
    _throttle()
    _requests += 1
    try:
        listings = public_search.search(
            query=term, location_name=location.name, latitude=location.latitude,
            longitude=location.longitude, radius_km=radius_km or location.radius_km,
            price_min=price_min, price_max=price_max, available=not sold)
    except GraphQLError as exc:
        logger.warning("Logged-out search failed for %r (%s) @ %s: %s",
                       term, label, location.name, exc)
        return 0, 0
    stored = _store_page(listings, term, location, label=label, category=category,
                         sold=sold, known_places=known_places)
    return stored or (0, 0)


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
                     Listing.fb_id.notin_(db.session.query(WatchedListing.listing_id)),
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


# What a logged-in probe searches for: common enough that an empty page means
# search is blocked, not that nobody is selling. (The stalest pair it used to
# take could be an R33 near Kalgoorlie, empty on any day, which kept a block
# that had lifted looking like it hadn't.)
PROBE_TERM = "toyota"


def _probe_location() -> SearchLocation | None:
    locations = SearchLocation.query.all()
    return next((l for l in locations if "brisbane" in (l.name or "").lower()),
                locations[0] if locations else None)


def _probe() -> int:
    """One logged-in page of a common search: does search answer at all?
    Raises SessionExpired if the login is dead."""
    location = _probe_location()
    if location is None:
        return 0
    seen, _ = _scan_term(PROBE_TERM, location, label="probe", pages=1, public=False,
                         fallback=False)
    return seen


def refresh(model_pairs: list[tuple[CarModel, SearchLocation]],
            category_triples: list) -> dict:
    """Search these pairs now, whatever the rotation or the daily allowance
    says: for a report that must see the latest listings, run right before it.
    Each pair is stamped, so the rotation then leaves it alone for a while.

    Every pair is searched logged out first (one page). A pair whose page came
    back full and mostly new may have more behind it, which only the login can
    reach, so it is searched again logged in, a few pages deep, while the
    logged-in allowance (pacing.py) lasts: see :func:`_top_up`. Nothing in
    quiet hours."""
    global _force_public
    if pacing.quiet_now():
        logger.info("Quiet hours: report refresh skipped")
        return {"pairs": 0, "seen": 0, "new": 0, "quiet": True}
    seen = new = 0
    full = []
    _force_public = True
    try:
        for model, location in model_pairs:
            s, n = _run_model_pair(model, location)
            seen, new = seen + s, new + n
            if _worth_topping_up(s, n):
                full.append(("model", (model, location)))
        for cat, term, location in category_triples:
            s, n = _run_category_triple(cat, term, location)
            seen, new = seen + s, new + n
            if _worth_topping_up(s, n):
                full.append(("category", (cat, term, location)))
    finally:
        _force_public = False
    topped = _top_up(full)
    seen, new = seen + topped["seen"], new + topped["new"]
    logger.info("Refresh: %d pairs, %d seen, %d new; logged in: %d pair(s), %d request(s)",
                len(model_pairs) + len(category_triples), seen, new,
                topped["pairs"], topped["requests"])
    return {"pairs": len(model_pairs) + len(category_triples), "seen": seen, "new": new,
            "logged_in": topped}


# A logged-out page holds 24; one this full and this new may have more behind it.
TOPUP_MIN_SEEN = 20
TOPUP_NEW_SHARE = 0.75


def _worth_topping_up(seen: int, new: int) -> bool:
    return seen >= TOPUP_MIN_SEEN and new >= TOPUP_NEW_SHARE * seen


def _top_up(pairs: list) -> dict:
    """Search these pairs logged in, past the first page, while the logged-in
    allowance lasts. Not in logged-out-only mode; while the login is dead only
    when health says to try it again; while search is blocked, one pair as a
    probe. A logged-in search that sees nothing where the logged-out one saw a
    full page means search is blocked: the alert goes up and no more are made."""
    from .. import alerts, health
    from ..login_mode import logged_out_only
    stats = {"pairs": 0, "seen": 0, "new": 0, "requests": 0}
    if not pairs or logged_out_only():
        return stats
    if health.session_dead() and not health.should_retry_login():
        return stats
    searches = []
    for axis, item in pairs:
        if axis == "model":
            model, location = item
            searches += [(term, location, dict(price_min=model.min_price,
                                                price_max=model.max_price,
                                                label=f"{model.display_name} (logged in)"))
                         for term in model.search_terms]
        else:
            cat, term, location = item
            searches.append((term.term, location, dict(
                price_min=cat.min_price, price_max=cat.max_price,
                label=f"{cat.name}/{term.term} (logged in)", category=cat,
                radius_km=cat.effective_radius(location), category_ids=cat.fb_category_ids)))
    if health.search_throttled() or health.session_dead():
        searches = searches[:1]
    for term, location, kwargs in searches:
        tokens = int(pacing.logged_in_available())
        if tokens < 2:
            logger.info("Logged-in allowance spent; %d search(es) not taken deeper",
                        len(searches) - stats["pairs"])
            break
        start = _requests
        try:
            s, n = _scan_term(term, location, pages=min(tokens, topup_pages()),
                              public=False, fallback=False, min_pages=2, **kwargs)
        except SessionExpired as exc:            # _scan_term raised the alert
            logger.warning("Facebook login is dead (%s); no logged-in searches",
                           str(exc)[:160])
            break
        finally:
            used = _requests - start
            pacing.spend_logged_in(used)
            stats["requests"] += used
        stats["pairs"] += 1
        stats["seen"] += s
        stats["new"] += n
        if s == 0:
            alerts.raise_alert(health.THROTTLE_KEY, alerts.CRITICAL,
                               "Facebook search returns nothing for this login",
                               "A logged-in search saw nothing where the same search "
                               "logged out saw a full page.", health.THROTTLE_FIX)
            logger.warning("Logged-in search saw nothing: search looks blocked for the "
                           "account; no more logged-in searches this run")
            break
        health.session_recovered()
        alerts.clear_alert(health.THROTTLE_KEY)
        alerts.reset_counter("fb_search_empty_runs")
    return stats


def main() -> dict:
    """One sweep. Called by runner.py as 'search'.

    With a daily allowance (FB_SEARCHES_PER_DAY, the default) a run spends what
    has built up since the last one on the stalest pairs of either axis, so the
    whole grid still comes round, just spread over the day. Without one (0) it
    scans FB_SWEEP_BUDGET model pairs and FB_CATEGORY_BUDGET category pairs.

    The sweep runs logged out unless FB_SWEEP_LOGGED_IN=1; nothing in quiet
    hours. In a logged-in sweep, while search is known to be blocked
    (health.search_throttled), a run first sends one logged-in probe search. If it sees listings the alert is cleared
    and the run sweeps as normal; if not, the run sweeps LOGGED OUT
    (scrapers.public_search: first pages, big-city anchors) and is flagged
    ``throttled`` so health ignores what it saw.

    Staleness is marked once at the very end, so a listing that either axis
    re-saw this run is not flipped inactive by the other.
    """
    from .. import health

    empty = {"pairs": 0, "seen": 0, "new": 0}
    if pacing.quiet_now():
        logger.info("Quiet hours: no search this run")
        return {**empty, "models": empty, "categories": empty, "quiet": True}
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

    global _force_public
    from ..login_mode import logged_out_only
    logged_out = logged_out_only() or not sweep_logged_in()
    if logged_out_only():
        # The account isn't used, so alerts about it don't apply: no probe,
        # no login retry, and every search below runs logged out.
        from .. import alerts
        alerts.clear_alert(health.SESSION_KEY)
        alerts.clear_alert(health.THROTTLE_KEY)
        alerts.reset_counter("fb_empty_runs")
        alerts.reset_counter("fb_search_empty_runs")
        logger.info("Logged-out-only mode: sweeping without the Facebook login")
    _force_public = logged_out

    if not logged_out and health.session_dead() and health.should_retry_login():
        try:
            probe_seen = _probe()
        except SessionExpired as exc:
            logger.warning("Facebook login still dead (%s); sweeping logged out",
                           str(exc)[:160])
        else:
            if probe_seen:
                logger.info("Logged-in probe saw %d listings: the Facebook login works "
                            "again", probe_seen)
                health.session_recovered()

    throttled = False
    if not logged_out and health.search_throttled() and not health.session_dead():
        try:
            probe_seen = _probe()
        except SessionExpired as exc:        # the login died too: logged out below
            logger.warning("Facebook login is dead (%s); sweeping logged out", str(exc)[:160])
            probe_seen = None
        if probe_seen is None:
            pass
        elif not probe_seen:
            # _scan_term goes logged out while the alert is up, so the rotation
            # below still finds listings (first pages, big-city anchors).
            throttled = True
            logger.warning("Facebook search is still blocked for the account (one "
                           "logged-in probe saw nothing); sweeping logged out")
        else:
            logger.info("Probe search saw %d listings; the account can search again",
                        probe_seen)
            from .. import alerts
            alerts.clear_alert(health.THROTTLE_KEY)
            alerts.reset_counter("fb_search_empty_runs")

    try:
        if allowance is not None:
            result = sweep_rotation(allowance - (_requests - start))
            models, categories = result["models"], result["categories"]
        else:
            models = sweep_models()
            categories = sweep_categories()
    finally:
        _force_public = False

    flag = {"throttled": True} if throttled else {}
    if logged_out or health.session_dead():
        flag["logged_out"] = True
    if not models["pairs"] and not categories["pairs"]:
        logger.warning("Nothing to sweep — check that models, categories and "
                       "locations are enabled.")
        return done({**empty, "models": models, "categories": categories, **flag})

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
        **flag,
    })
