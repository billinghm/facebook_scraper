"""Collect Slattery's SOLD prices (the only real sold prices any source shows).

Slattery keeps an ended lot's public page ``/assets/{id}`` and shows its
``salePrice``. This module fetches those pages and records the outcome in
``AuctionSale``. It only reads public page HTML (no API, no tokens, nothing
robots.txt disallows) and is strictly sequential and polite (2-4 s between
requests, a per-run cap).

Two routes find ended lots:

* **Lots we already know** (the normal, timer-driven route): Listing rows with
  ``source='slattery'`` whose ``auction_end`` passed at least the grace period
  ago and which have no ``AuctionSale`` yet. One page fetch each, once.
* **Backfill** (opt-in, ``tasks.py slattery-sold --backfill N``): lot ids from
  the public sitemap that we never saw. The sitemap offers no way to tell a car
  from a pallet of tools (no category, slug or useful lastmod, and many of its
  pages are already gone), so every candidate costs a page fetch; hence a hard
  cap and no place in the timer. Non-cars are recorded as ``not_vehicle`` so they
  are never fetched twice.

An auction hammer price is a WHOLESALE price (damaged, fleet and repo stock,
trade buyers, before the buyer's premium). It is stored and reported separately
and is never an input to the resale estimate in pricing.py.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta

from ...db_instance import db
from ...logging_setup import logger
from ...models import AuctionSale, Listing, PriceHistory, auction_price_text, utcnow
from ...pricing import model_tokens, norm_make, parse_title_identity
from . import slattery
from .base import ID_SEPARATOR, AuctionSourceError

SOURCE = slattery.SOURCE
MAX_CONSECUTIVE_ERRORS = 3
_PREFIX = f"{SOURCE}{ID_SEPARATOR}"

# Sitemap ids are cached so repeated backfills don't re-read ~26 sitemap files.
CACHE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "instance", "slattery_sitemap.json")
CACHE_MAX_AGE = timedelta(days=7)
DRAFT_RETRY = timedelta(days=7)      # a backfill id with no end time: look again later

# Dropped from the stored raw JSON: bulky and of no use for pricing.
_RAW_DROP = {"mediaUrls", "reportImageUrls", "documents", "siteMaster", "auctionAssetBids",
             "salesNotes", "buyersPremiumNotes", "paymentNotes", "deliveryNotes",
             "inspectionNotes", "chargePrices", "spyneUrl"}


def sold_budget() -> int:
    """Page fetches one run of the timer-driven step may make. 0 disables."""
    try:
        return max(0, int(os.environ.get("SLATTERY_SOLD_BUDGET", 30)))
    except (TypeError, ValueError):
        return 30


def sold_grace() -> timedelta:
    try:
        return timedelta(hours=float(os.environ.get("SLATTERY_SOLD_GRACE_HOURS", 2)))
    except (TypeError, ValueError):
        return slattery.SOLD_GRACE


# ── Recording ─────────────────────────────────────────────────────────────────
def _slim(asset: dict) -> str:
    keep = {k: v for k, v in asset.items() if k not in _RAW_DROP}
    if isinstance(keep.get("description"), str):
        keep["description"] = keep["description"][:500]
    return json.dumps(keep, separators=(",", ":"), default=str)


def _identity(lot, asset: dict) -> tuple[str | None, str | None]:
    make_key = norm_make(lot.make if lot else asset.get("make"))
    toks = model_tokens(lot.model, make_key) if (lot and lot.model and make_key) else []
    if not make_key or not toks:
        mk, toks2 = parse_title_identity(asset.get("name"))
        make_key, toks = mk or make_key, toks2 or toks
    return make_key, (" ".join(toks) or None)


def _sale_row(source_id: str) -> AuctionSale | None:
    return AuctionSale.query.filter_by(source=SOURCE, source_id=source_id).first()


def _bookkeeping(source_id: str, outcome: str, now: datetime,
                 listing_id: str | None = None) -> AuctionSale:
    row = _sale_row(source_id) or AuctionSale(source=SOURCE, source_id=source_id)
    row.outcome, row.fetched_at, row.listing_id = outcome, now, listing_id
    row.url = slattery.ASSET_URL.format(id=source_id)
    db.session.add(row)
    return row


def _update_listing(listing: Listing, outcome: str, price: int | None, now: datetime) -> None:
    """Apply the result to the matching Listing: sold lots become sold and
    inactive at their sale price (one PriceHistory entry if the price changed);
    a no-sale simply ends the lot."""
    listing.is_active = False
    if outcome == "sold" and price:
        previous = listing.price_amount
        listing.is_sold = True
        listing.price_amount = price
        listing.price_currency = "AUD"
        listing.price_kind = "sold"
        listing.formatted_price = auction_price_text("sold", price)
        listing.price_is_placeholder = False
        if previous != price:
            db.session.add(PriceHistory(listing_id=listing.fb_id, seen_at=now,
                                        price_amount=price))
    elif outcome == "passed_in":
        listing.is_sold = False


def record_result(asset: dict, *, listing: Listing | None = None,
                  now: datetime | None = None, grace: timedelta | None = None) -> str | None:
    """Judge one fetched lot page and store it. Returns the outcome stored, or
    None when the lot is not final yet (nothing is written). Idempotent: an
    existing row for the lot is updated, never duplicated."""
    now = now or utcnow()
    grace = sold_grace() if grace is None else grace
    source_id = str(asset.get("id"))
    outcome, price = slattery.sale_outcome(asset, now, grace)
    if outcome is None:
        return None
    lot = slattery.build_lot(asset, now=now)
    make_key, tokens = _identity(lot, asset)
    row = _sale_row(source_id) or AuctionSale(source=SOURCE, source_id=source_id)
    row.listing_id = listing.fb_id if listing else row.listing_id
    row.outcome, row.sold_price = outcome, price
    row.ended_at = slattery._naive_utc(asset.get("closesAt"))
    row.fetched_at = now
    row.url = slattery.ASSET_URL.format(id=source_id)
    row.make = (lot.make if lot else asset.get("make")) or None
    row.model = (lot.model if lot else asset.get("model")) or None
    row.make_key, row.model_tokens = make_key, tokens
    if lot:
        row.variant, row.year, row.odometer_km = lot.variant, lot.year, lot.odometer_km
        row.body_style, row.state, row.location_text = lot.body_style, lot.state, lot.location_text
        row.damage, row.wovr, row.driveable = lot.damage, lot.wovr, lot.driveable
    row.raw_json = _slim(asset)
    db.session.add(row)
    if listing is not None:
        _update_listing(listing, outcome, price, now)
    return outcome


# ── Candidates ────────────────────────────────────────────────────────────────
def known_candidates(limit: int, now: datetime | None = None,
                     grace: timedelta | None = None) -> list[Listing]:
    """Slattery listings that ended at least ``grace`` ago with no result stored,
    most recently ended first."""
    now = now or utcnow()
    grace = sold_grace() if grace is None else grace
    done = {r[0] for r in db.session.query(AuctionSale.source_id)
            .filter(AuctionSale.source == SOURCE).all()}
    rows = (Listing.query
            .filter(Listing.source == SOURCE, Listing.auction_end.isnot(None),
                    Listing.auction_end <= now - grace)
            .order_by(Listing.auction_end.desc()).all())
    out = [l for l in rows if l.fb_id.removeprefix(_PREFIX) not in done]
    return out[:max(0, limit)]


def _load_cache(now: datetime) -> dict:
    try:
        with open(CACHE_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        fetched = datetime.fromisoformat(data["fetched"])
        if now - fetched <= CACHE_MAX_AGE and isinstance(data.get("ids"), list):
            data.setdefault("pending", {})
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}


def _save_cache(data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
        tmp = f"{CACHE_PATH}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, CACHE_PATH)
    except OSError:
        logger.warning("Couldn't write the Slattery sitemap cache", exc_info=True)


def _backfill_ids(count: int, now: datetime, cache: dict) -> list[int]:
    """Up to ``count`` sitemap ids we hold no result for and aren't waiting on,
    newest first."""
    known = {r[0] for r in db.session.query(AuctionSale.source_id)
             .filter(AuctionSale.source == SOURCE).all()}
    known |= {r[0].removeprefix(_PREFIX) for r in db.session.query(Listing.fb_id)
              .filter(Listing.source == SOURCE).all()}
    pending = cache.get("pending", {})
    out = []
    for i in cache["ids"]:
        if str(i) in known:
            continue
        retry = pending.get(str(i))
        if retry and datetime.fromisoformat(retry) > now:
            continue
        out.append(int(i))
        if len(out) >= count:
            break
    return out


# ── The run ───────────────────────────────────────────────────────────────────
def _fetch(asset_id) -> dict | None:
    return slattery.fetch_asset(asset_id)


def run(limit: int | None = None, backfill: int = 0, now: datetime | None = None) -> dict:
    """One polite pass. ``limit`` caps page fetches for known lots (default
    ``SLATTERY_SOLD_BUDGET``); ``backfill`` caps extra sitemap ids (default 0:
    off). Needs the scrape lock (it writes the DB)."""
    now = now or utcnow()
    limit = sold_budget() if limit is None else max(0, limit)
    stats = {"known_checked": 0, "backfill_checked": 0, "sold": 0, "passed_in": 0,
             "unknown": 0, "not_vehicle": 0, "gone": 0, "pending": 0, "errors": 0,
             "requests": 0}
    start_requests = slattery.request_count
    state = {"streak": 0, "first": True}

    def fetch_one(asset_id):
        """The lot's asset dict (or None); raises AuctionSourceError. Paces itself."""
        if not state["first"]:
            slattery._sleep_between()
        state["first"] = False
        asset = _fetch(asset_id)
        state["streak"] = 0
        return asset

    def failed(asset_id, exc) -> bool:
        """Count a failure; True when the site looks blocked and we should stop."""
        stats["errors"] += 1
        state["streak"] += 1
        logger.warning("slattery sold: lot %s skipped: %s", asset_id, exc)
        return state["streak"] >= MAX_CONSECUTIVE_ERRORS

    stopped = False
    for listing in known_candidates(limit, now):
        source_id = listing.fb_id.removeprefix(_PREFIX)
        try:
            asset = fetch_one(source_id)
        except AuctionSourceError as exc:
            if failed(source_id, exc):
                stopped = True
                break
            continue
        stats["known_checked"] += 1
        if asset is None:
            _bookkeeping(source_id, "gone", now, listing.fb_id)
            stats["gone"] += 1
        else:
            outcome = record_result(asset, listing=listing, now=now)
            stats["pending" if outcome is None else outcome] += 1
        db.session.commit()

    if backfill > 0 and not stopped:
        stopped = _run_backfill(backfill, now, stats, fetch_one, failed)

    stats["requests"] = slattery.request_count - start_requests
    if stopped:
        stats["stopped_early"] = "repeated request failures"
    logger.info("Slattery sold results: %s", stats)
    return stats


def _run_backfill(count: int, now: datetime, stats: dict, fetch_one, failed) -> bool:
    cache = _load_cache(now)
    if not cache:
        try:
            ids = slattery.sitemap_asset_ids()
        except AuctionSourceError as exc:
            logger.warning("slattery sold: sitemap unavailable: %s", exc)
            stats["errors"] += 1
            return False
        cache = {"fetched": now.isoformat(timespec="seconds"), "ids": ids, "pending": {}}
        _save_cache(cache)
    stopped = False
    for asset_id in _backfill_ids(count, now, cache):
        try:
            asset = fetch_one(asset_id)
        except AuctionSourceError as exc:
            if failed(asset_id, exc):
                stopped = True
                break
            continue
        stats["backfill_checked"] += 1
        sid = str(asset_id)
        if asset is None:
            _bookkeeping(sid, "gone", now)
            stats["gone"] += 1
        elif not slattery.is_vehicle_asset(asset):
            _bookkeeping(sid, "not_vehicle", now)
            stats["not_vehicle"] += 1
        else:
            outcome = record_result(asset, now=now)
            if outcome is None:
                stats["pending"] += 1
                closes = slattery._naive_utc(asset.get("closesAt"))
                retry = (closes + sold_grace() + timedelta(hours=1)) if closes else now + DRAFT_RETRY
                cache["pending"][sid] = max(retry, now + timedelta(hours=1)).isoformat(timespec="seconds")
            else:
                stats[outcome] += 1
        db.session.commit()
    _save_cache(cache)
    return stopped


def main() -> dict:
    """Runner step ``slattery_sold``. Never raises: a site outage must not fail
    the auctions job."""
    if sold_budget() <= 0:
        return {"skipped": "SLATTERY_SOLD_BUDGET is 0"}
    try:
        try:
            backfill = max(0, int(os.environ.get("SLATTERY_SOLD_BACKFILL", 0)))
        except ValueError:
            backfill = 0
        return run(backfill=backfill)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Slattery sold collection failed")
        db.session.rollback()
        return {"error": f"{type(exc).__name__}: {exc}"}
