"""Cheap self-healing data steps that run at the start of the ``all`` job."""
from __future__ import annotations

import json

from .db_instance import db
from .logging_setup import logger
from .models import Listing

BATCH = 1000


def backfill_fb_category_ids(batch: int = BATCH) -> dict:
    """Fill ``Listing.fb_category_id`` from the ``raw_search_json`` payload kept
    for exactly this. Pricing comparables need it. Idempotent and cheap when
    there is nothing to do (one indexed lookup): rows whose payload has no
    category stay NULL and are skipped by walking the primary key, so they are
    not re-read within a run (and cost one pass of json parsing per run later,
    which is fast for tens of thousands of rows).

    Returns ``{"scanned", "filled"}``. Never raises into the caller's run.
    """
    stats = {"scanned": 0, "filled": 0}
    pending = Listing.fb_category_id.is_(None) & Listing.raw_search_json.isnot(None)
    try:
        if db.session.query(Listing.fb_id).filter(pending).first() is None:
            return stats
        last = ""
        while True:
            rows = (db.session.query(Listing.fb_id, Listing.raw_search_json)
                    .filter(pending, Listing.fb_id > last)
                    .order_by(Listing.fb_id).limit(batch).all())
            if not rows:
                break
            updates = []
            for fb_id, raw in rows:
                try:
                    cat = json.loads(raw).get("marketplace_listing_category_id")
                except (ValueError, AttributeError, TypeError):
                    cat = None
                if cat:
                    updates.append({"fb_id": fb_id, "fb_category_id": str(cat)})
            if updates:
                db.session.bulk_update_mappings(Listing, updates)
                db.session.commit()
            stats["scanned"] += len(rows)
            stats["filled"] += len(updates)
            last = rows[-1][0]
    except Exception:
        db.session.rollback()
        logger.exception("fb_category_id backfill failed")
    if stats["filled"]:
        logger.info("Back-filled fb_category_id on %d listing(s) (%d scanned)",
                    stats["filled"], stats["scanned"])
    return stats


def run_backfill() -> dict:
    """The runner step."""
    return backfill_fb_category_ids()
