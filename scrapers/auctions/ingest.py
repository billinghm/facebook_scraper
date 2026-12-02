"""Turn auction-site lots into Listing rows.

The adapters (pickles.py, manheim.py, grays.py, slattery.py) only fetch; this is
the one place that touches the database. A lot becomes a ``Listing`` whose
``fb_id`` is ``<source>-<site id>`` and whose ``source`` column says where it
came from, so the existing matcher, grid and category machinery work on it
unchanged. What does NOT apply to it is everything that talks to Facebook
(enrichment, recheck, gallery repair, staleness): those filter on
``Listing.source``.

What gets fetched
-----------------
One query per (source, enabled CarModel), nationwide, by the model's brand and
model names; plus one per (source, enabled LOCAL SearchCategory) with the state
of the category's anchor and the category's price ceiling. The adapter applies
what its site supports and the matcher decides the rest, exactly as for
Facebook results. Queries are rotated by staleness under a per-run budget
(``FB_AUCTION_BUDGET``), so a growing taxonomy stretches the revisit interval
instead of the run, and a server that was off for a week does one run of work,
not seven.

Lifecycle
---------
An auction is over at ``auction_end``. A lot whose end has passed and which the
latest successful fetch of its source did not return is marked inactive (never
deleted). A lot that is seen again, say after a soft-close extension, is
reactivated and its end time updated. A source that failed this run expires
nothing: not seeing a lot because the site was down is not evidence it ended.

Runs sequentially, one request at a time: adapters pace their own pages, and
this loop never parallelises.
"""
from __future__ import annotations

import importlib
import json
import os
import re
from dataclasses import dataclass
from datetime import timedelta

from ...db_instance import db
from ...logging_setup import logger
from ...models import (SOURCE_FACEBOOK, AuctionScanState, CarModel, Listing,
                       ListingPhoto, PriceHistory, SearchCategory, SearchLocation,
                       auction_price_text, is_token_auction_price,
                       listing_categories, utcnow)
from .. import images
from ..detail import max_gallery
from .base import SOURCES, AuctionLot, AuctionQuery, AuctionSourceError
from .yards import locate, nearest_state

# An auction with no end time on record can't be expired by the clock; if its
# source has stopped returning it for this long, it is gone.
NO_END_STALE_DAYS = 21

_STATES = {"QLD", "NSW", "VIC", "SA", "WA", "TAS", "NT", "ACT"}

# Adapter modules by source. Empty in production (adapters are imported lazily
# by name); tests put a fake module here.
_ADAPTERS: dict[str, object] = {}


# ── Knobs, read at call time (see the note in scrapers/search.py) ─────────────
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def auction_budget() -> int:
    """Queries (source x model/category) one run may fetch. 0 disables."""
    return max(0, _env_int("FB_AUCTION_BUDGET", 40))


def auction_max_pages() -> int:
    return max(1, _env_int("FB_AUCTION_MAX_PAGES", 3))


def photo_budget() -> int:
    """Thumbnails downloaded per run, for classified lots only."""
    return max(0, _env_int("FB_AUCTION_PHOTO_BUDGET", 60))


def enabled_sources() -> list[str]:
    """FB_AUCTION_SOURCES, a comma list; unset or empty means all of them."""
    raw = os.environ.get("FB_AUCTION_SOURCES") or ""
    wanted = [s.strip().lower() for s in raw.split(",") if s.strip()]
    if not wanted:
        return list(SOURCES)
    unknown = [s for s in wanted if s not in SOURCES]
    if unknown:
        logger.warning("FB_AUCTION_SOURCES names unknown source(s) %s; known: %s",
                       ", ".join(unknown), ", ".join(SOURCES))
    return [s for s in SOURCES if s in wanted]


# ── Adapters ──────────────────────────────────────────────────────────────────
def load_adapter(source: str):
    """The adapter module for ``source``, or None if it is missing or broken.

    Imported by name at call time, so one adapter that doesn't exist yet, or
    fails to import (a missing dependency, a syntax error), disables only
    itself.
    """
    if source in _ADAPTERS:
        return _ADAPTERS[source]
    try:
        module = importlib.import_module(f".{source}", package=__package__)
    except Exception as exc:
        logger.warning("Auction adapter %r unavailable: %s: %s",
                       source, type(exc).__name__, exc)
        return None
    if not callable(getattr(module, "fetch", None)):
        logger.warning("Auction adapter %r has no fetch(query); skipped", source)
        return None
    return module


# ── Description facts ─────────────────────────────────────────────────────────
def facts_line(lot) -> str:
    """A short deterministic sentence of what the site says about the car's
    condition: "Damage: Front impact. Repairable write-off. Not driveable. Does
    not start. Non runner."

    Written into the description so the category matcher, which reads title +
    description, can fire on phrases like "does not start" and "write off" that
    the structured fields would otherwise hide from it. One helper, so the
    wording the category terms are written against is defined in one place.
    Takes anything with the AuctionLot condition attributes.
    """
    parts = []
    damage = (getattr(lot, "damage", None) or "").strip()
    wovr = (getattr(lot, "wovr", None) or "").strip()
    if damage:
        parts.append(f"Damage: {damage}.")
    if wovr:
        parts.append(f"{wovr}." if "write" in wovr.lower() else f"Write-off status: {wovr}.")
    driveable = getattr(lot, "driveable", None)
    starts = getattr(lot, "starts", None)
    if driveable is False:
        parts.append("Not driveable.")
    elif driveable is True:
        parts.append("Driveable.")
    if starts is False:
        parts.append("Does not start. Non runner.")
    elif starts is True:
        parts.append("Starts.")
    has_keys = getattr(lot, "has_keys", None)
    if has_keys is False:
        parts.append("No keys.")
    elif has_keys is True:
        parts.append("Keys available.")
    return " ".join(parts)


def compose_description(lot) -> str | None:
    """The site's own description followed by :func:`facts_line`."""
    body = (getattr(lot, "description", None) or "").strip()
    facts = facts_line(lot)
    text = "\n\n".join(p for p in (body, facts) if p)
    return text or None


# ── The query plan ────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class PlannedQuery:
    source: str
    key: str                  # "model:12" / "category:3": the staleness key
    label: str
    query: AuctionQuery
    priority: int = 1


# Cars the owner wants to see at ANY auction, nationwide, whatever the taxonomy
# says: the fixer report's "interesting at auction" section lists every one.
# Searched by the plain model name so every generation is caught: the taxonomy's
# "R33 Skyline" finds nothing at Pickles, whose model is just "Skyline".
WATCH_MODELS = (("Nissan", "Skyline"), ("Mazda", "MX-5"))


def _compact(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def build_plan(sources: list[str] | None = None, pages: int | None = None) -> list[PlannedQuery]:
    """Every (source, query) the taxonomy asks for, plus the WATCH_MODELS.
    Requires an app context."""
    sources = enabled_sources() if sources is None else sources
    pages = auction_max_pages() if pages is None else pages

    base: list[tuple[str, str, AuctionQuery, int]] = []
    covered = set()
    for model in CarModel.query.filter_by(enabled=True).all():
        if model.brand is None:
            continue
        covered.add((_compact(model.brand.name), _compact(model.name)))
        base.append((f"model:{model.id}", model.display_name,
                     AuctionQuery(make=model.brand.name, model=model.name,
                                  max_pages=pages), model.priority or 1))
    for make, model_name in WATCH_MODELS:
        if (_compact(make), _compact(model_name)) in covered:
            continue                      # an enabled model already searches exactly this
        base.append((f"watch:{_compact(make)}-{_compact(model_name)}",
                     f"{make} {model_name} (watch)",
                     AuctionQuery(make=make, model=model_name, max_pages=pages), 1))
    for cat in SearchCategory.query.filter_by(enabled=True).all():
        # National categories have no state to narrow by, and "everything for
        # sale at auction" is not a query: only local hunts are planned.
        if not cat.is_local or cat.location is None:
            continue
        state = nearest_state(cat.location.latitude, cat.location.longitude)
        base.append((f"category:{cat.id}", f"{cat.name} ({state or 'any state'})",
                     AuctionQuery(state=state, max_price=cat.max_price,
                                  max_pages=pages), cat.priority or 1))

    return [PlannedQuery(src, key, label, query, prio)
            for src in sources for key, label, query, prio in base]


def _staleness(state: AuctionScanState | None, priority: int, now) -> float:
    if state is None or state.last_scanned_at is None:
        return float("inf")
    return (now - state.last_scanned_at).total_seconds() / 60.0 * max(priority, 1)


def select_queries(plan: list[PlannedQuery], budget: int) -> list[PlannedQuery]:
    """The stalest ``budget`` queries; never-fetched ones first. Ties (a fresh
    install: everything is infinitely stale) keep plan order, so sources and
    models interleave deterministically."""
    if budget <= 0 or not plan:
        return []
    states = {(s.source, s.query_key): s for s in AuctionScanState.query.all()}
    now = utcnow()
    scored = sorted(
        ((_staleness(states.get((p.source, p.key)), p.priority, now), i, p)
         for i, p in enumerate(plan)),
        key=lambda row: (-row[0], row[1]))
    return [p for _, _, p in scored[:budget]]


def _stamp(source: str, key: str, seen: int, new: int, error: str | None) -> None:
    state = db.session.get(AuctionScanState, (source, key))
    if state is None:
        state = AuctionScanState(source=source, query_key=key)
        db.session.add(state)
    state.last_scanned_at = utcnow()
    state.last_result_count = seen
    state.last_new_count = new
    state.last_error = (error or None) and error[:300]


# ── Writing lots ──────────────────────────────────────────────────────────────
def _state_of(lot: AuctionLot) -> str | None:
    if lot.state:
        return lot.state.strip().upper()
    tail = (lot.location_text or "").rsplit(",", 1)[-1].strip().upper()
    return tail if tail in _STATES else None


def _sync_photos(listing: Listing, urls: list[str]) -> None:
    """Gallery rows from the lot's image URLs, keyed by position like
    detail.apply_detail. Rows only: files are downloaded later (thumbnail for
    classified lots by :func:`cache_photos`, the rest on first view)."""
    by_idx = {p.idx: p for p in listing.photos}
    for idx, url in enumerate([u for u in urls if u][:max_gallery()]):
        photo = by_idx.get(idx)
        if photo is None:
            db.session.add(ListingPhoto(listing_id=listing.fb_id, idx=idx, remote_url=url))
        elif not photo.local_path and photo.remote_url != url:
            photo.remote_url = url


def upsert_lot(lot: AuctionLot) -> bool:
    """Insert or refresh one lot. Returns True if it was new.

    The auction site is authoritative and the lot is already complete, so
    ``detail_fetched_at`` is stamped on first sight and nothing later tries to
    "enrich" it. Price changes append to PriceHistory, as for Facebook.
    """
    listing_id = lot.listing_id
    listing = db.session.get(Listing, listing_id)
    is_new = listing is None
    now = utcnow()
    if is_new:
        listing = Listing(fb_id=listing_id, source=lot.source, first_seen_at=now,
                          detail_fetched_at=now)
        db.session.add(listing)
    previous_price = None if is_new else listing.price_amount
    # An opening bid ($1, $1,000 "starting") is where bidding begins, not a
    # price: stored as no price, labelled "starting bid".
    price = None if is_token_auction_price(lot.price_kind, lot.price) else lot.price

    # Always overwritten: these describe the auction right now, and None is a
    # real answer ("no bids", "end time unknown" is handled below).
    listing.url = lot.url
    listing.title = lot.title
    listing.price_amount = price
    listing.price_currency = "AUD"
    listing.price_kind = lot.price_kind
    listing.formatted_price = auction_price_text(lot.price_kind, lot.price)
    listing.price_is_placeholder = False     # a $1 opening bid is not "make an offer"
    # A lot the site reports as sold, or whose end has already passed (Slattery's
    # live listing still returns lots that closed minutes ago, with the sale
    # price), is over however recently it was seen: seeing it again must not
    # bring it back. Only a LATER end time (a soft-close extension) reopens one.
    end = lot.auction_end if lot.auction_end is not None else listing.auction_end
    listing.is_sold = lot.price_kind == "sold"
    listing.is_active = not (listing.is_sold or (end is not None and end <= now))
    listing.damage = lot.damage
    listing.wovr = lot.wovr
    listing.driveable = lot.driveable
    listing.starts = lot.starts
    listing.has_keys = lot.has_keys
    listing.description = compose_description(lot)
    listing.last_seen_at = now
    if lot.auction_end is not None:
        listing.auction_end = lot.auction_end

    # Attributes: only overwrite with something, so a sparse payload on a later
    # fetch never blanks what an earlier one knew.
    state = _state_of(lot)
    coords = (lot.lat, lot.lng) if lot.lat is not None and lot.lng is not None else None
    if coords is None:
        coords = locate(lot.location_text, state)
    for field, value in (
            ("location_text", lot.location_text), ("location_state", state),
            ("location_lat", coords[0] if coords else None),
            ("location_lng", coords[1] if coords else None),
            ("year", lot.year), ("make", lot.make), ("model", lot.model),
            ("variant", lot.variant), ("odometer_km", lot.odometer_km),
            ("colour_ext", lot.colour), ("body_style", lot.body_style),
            ("transmission", lot.transmission), ("fuel_type", lot.fuel_type)):
        if value not in (None, ""):
            setattr(listing, field, value)

    try:
        listing.raw_search_json = json.dumps(lot.raw, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        pass

    if is_new:
        db.session.add(PriceHistory(listing_id=listing_id, seen_at=now,
                                    price_amount=price))
    elif price is not None and price != previous_price:
        # Includes the final sale price of a lot that has just closed.
        db.session.add(PriceHistory(listing_id=listing_id, seen_at=now,
                                    price_amount=price))
        logger.info("Price change on %s: %s -> %s", listing_id, previous_price, price)

    _sync_photos(listing, lot.image_urls)
    return is_new


def _valid(lot, source: str) -> bool:
    return (isinstance(lot, AuctionLot) and lot.source == source
            and bool(str(lot.source_id or "").strip())
            and re.fullmatch(r"[A-Za-z0-9_.-]+", lot.listing_id) is not None)


# ── Lifecycle ─────────────────────────────────────────────────────────────────
def expire_ended(source: str, seen: set[str]) -> int:
    """Mark ended lots of ``source`` inactive when the latest fetch didn't
    return them. Call only after a fetch of that source succeeded."""
    now = utcnow()
    candidates = (Listing.query
                  .filter(Listing.source == source, Listing.is_active.is_(True),
                          db.or_(Listing.auction_end < now,
                                 db.and_(Listing.auction_end.is_(None),
                                         Listing.last_seen_at
                                         < now - timedelta(days=NO_END_STALE_DAYS))))
                  .all())
    gone = [l for l in candidates if l.fb_id not in seen]
    for listing in gone:
        listing.is_active = False
    if gone:
        db.session.commit()
        logger.info("Marked %d ended %s lot(s) inactive", len(gone), source)
    return len(gone)


# ── The run ───────────────────────────────────────────────────────────────────
def run(sources: list[str] | None = None, budget: int | None = None) -> dict:
    """One budgeted pass over the auction sources. Needs the scrape lock."""
    sources = enabled_sources() if sources is None else sources
    budget = auction_budget() if budget is None else budget
    stats = {"queries": 0, "seen": 0, "new": 0, "expired": 0,
             "failed": {}, "unavailable": []}

    adapters = {}
    for src in sources:
        adapter = load_adapter(src)
        if adapter is None:
            stats["unavailable"].append(src)
        else:
            adapters[src] = adapter
    if not adapters:
        logger.warning("No auction adapters available (sources: %s)", ", ".join(sources))
        return stats

    plan = build_plan(list(adapters))
    chosen = select_queries(plan, budget)
    if not chosen:
        logger.info("Nothing to fetch from auction sources — add models or a local category.")
        return stats
    logger.info("Fetching %d of %d auction queries (budget %d)", len(chosen), len(plan), budget)

    seen_by_source: dict[str, set[str]] = {}
    for item in chosen:
        if item.source in stats["failed"]:
            continue            # blocked or down: don't hammer it for the rest of the run
        try:
            lots = adapters[item.source].fetch(item.query)
        except AuctionSourceError as exc:
            logger.warning("Auction source %s failed on %s: %s", item.source, item.label, exc)
            stats["failed"][item.source] = str(exc)
            _stamp(item.source, item.key, 0, 0, str(exc))
            db.session.commit()
            continue
        except Exception as exc:
            # A bug in one adapter must cost only that adapter.
            logger.exception("Auction adapter %s crashed on %s", item.source, item.label)
            stats["failed"][item.source] = f"{type(exc).__name__}: {exc}"
            _stamp(item.source, item.key, 0, 0, f"{type(exc).__name__}: {exc}")
            db.session.commit()
            continue

        seen = new = 0
        ids = seen_by_source.setdefault(item.source, set())
        for lot in lots or []:
            if not _valid(lot, item.source):
                logger.warning("Skipping malformed lot from %s: %r", item.source,
                               getattr(lot, "source_id", lot))
                continue
            if lot.listing_id in ids:
                continue
            try:
                new += upsert_lot(lot)
                seen += 1
                ids.add(lot.listing_id)
            except Exception:
                logger.exception("Couldn't store lot %s", lot.listing_id)
                db.session.rollback()
        _stamp(item.source, item.key, seen, new, None)
        db.session.commit()
        stats["queries"] += 1
        stats["seen"] += seen
        stats["new"] += new
        logger.info("  %-9s %-34s %3d lots, %3d new", item.source, item.label[:34], seen, new)

    for src, ids in seen_by_source.items():
        if src not in stats["failed"]:
            stats["expired"] += expire_ended(src, ids)

    from ... import health
    health.check_auctions(stats, set(seen_by_source))
    logger.info("Auction ingest complete: %s", stats)
    return stats


def cache_photos(limit: int | None = None) -> dict:
    """Download the first photo of CLASSIFIED auction lots (matched to a model or
    in a category) so the grid has a thumbnail. Unclassified lots are skipped:
    a national query returns hundreds of cars nobody asked for, and fetching a
    picture of each would be most of the run's requests. The full gallery is
    fetched on first view, as for Facebook listings."""
    limit = photo_budget() if limit is None else limit
    stats = {"attempted": 0, "cached": 0}
    if limit <= 0:
        return stats
    in_category = (db.session.query(listing_categories.c.listing_id)
                   .filter(listing_categories.c.listing_id == Listing.fb_id).exists())
    rows = (Listing.query
            .filter(Listing.source != SOURCE_FACEBOOK, Listing.is_active.is_(True),
                    Listing.thumbnail_path.is_(None),
                    db.or_(Listing.car_model_id.isnot(None), in_category),
                    Listing.photos.any(ListingPhoto.remote_url.isnot(None)))
            .order_by(Listing.first_seen_at.desc()).limit(limit).all())
    for listing in rows:
        first = next((p for p in listing.photos if p.remote_url), None)
        if first is None:
            continue
        stats["attempted"] += 1
        path = images.cache_image(listing.fb_id, first.remote_url)
        if path:
            listing.thumbnail_path = path
            stats["cached"] += 1
        db.session.commit()
    return stats


def main() -> dict:
    """Runner step ``auctions``."""
    return run()


def main_photos() -> dict:
    """Runner step ``auction_photos``."""
    return cache_photos()
