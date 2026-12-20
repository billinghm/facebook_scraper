"""Data upkeep: the self-healing steps at the start of the ``all`` job, and the one
bulk delete (``purge``). Both run under the run lock (runner.py)."""
from __future__ import annotations

import json

from .db_instance import db
from .logging_setup import logger
from .models import Listing, ListingAnalysis, ListingPhoto, PriceHistory, WatchedListing, listing_categories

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


# ── The bulk delete ───────────────────────────────────────────────────────────
PURGE_BATCH = 500
PURGE_MAX_SHARE = 0.8


def unassigned_filter(query):
    """Listings that resolved to no model AND aren't waiting on a decision.

    One definition, shared by the grid, the delete job and the CLI, so they
    can never disagree about what's about to be removed.

    Review-pending listings are deliberately excluded: those are queued for
    *your* judgement, and sweeping them up with the junk would throw away work
    you haven't done yet. Dismissed ones are fair game — you already said no.
    Neither is anything on the watchlist, which you saved by hand.
    """
    return query.filter(
        Listing.car_model_id.is_(None),
        db.or_(Listing.review_state.is_(None), Listing.review_state != "pending"),
        Listing.fb_id.notin_(db.session.query(WatchedListing.listing_id)),
    )


def purge_refusal() -> str | None:
    """Why deleting the unmatched listings now looks like a mistake, or None.

    Guard against the taxonomy-collapse footgun. Deleting a brand unassigns every
    listing that matched it, so a mis-click on /cars can turn thousands of perfectly
    good rows "unmatched" — at which point deleting them looks entirely reasonable
    and would destroy the lot. A near-total wipe almost always means the taxonomy
    is broken, not that the data is junk.
    """
    total = db.session.query(Listing.fb_id).count()
    doomed = unassigned_filter(db.session.query(Listing.fb_id)).count()
    if not total or doomed / total <= PURGE_MAX_SHARE:
        return None
    return (f"Refusing to delete {doomed} of {total} listings ({doomed / total:.0%}) in one go. "
            f"That usually means a brand or model was removed from the taxonomy rather than that "
            f"the listings are junk — check the Cars page, re-add anything missing and rematch first.")


def purge_unmatched(force: bool = False) -> dict:
    """Delete every listing that resolved to no model, with its cached images.

    This is the one place the app deletes listings — everywhere else one that
    disappears just flips ``is_active``, because sold history is signal. Here the
    rows are genuinely worthless: cars that aren't in your taxonomy at all.

    In batches by id, so nothing is loaded one listing at a time and an
    interruption leaves whole listings either way. The images are outside the
    database and go once their rows are gone.
    """
    from .scrapers.images import delete_images
    refusal = None if force else purge_refusal()
    if refusal:
        raise RuntimeError(refusal)
    stats = {"deleted": 0, "images": 0}
    while True:
        rows = (unassigned_filter(db.session.query(Listing.fb_id, Listing.thumbnail_path))
                .order_by(Listing.fb_id).limit(PURGE_BATCH).all())
        if not rows:
            break
        ids = [r.fb_id for r in rows]
        paths = [r.thumbnail_path for r in rows]
        paths += [p for (p,) in db.session.query(ListingPhoto.local_path).filter(ListingPhoto.listing_id.in_(ids))]
        for child in (ListingPhoto, PriceHistory, ListingAnalysis):
            db.session.query(child).filter(child.listing_id.in_(ids)).delete(synchronize_session=False)
        db.session.execute(listing_categories.delete().where(listing_categories.c.listing_id.in_(ids)))
        db.session.query(Listing).filter(Listing.fb_id.in_(ids)).delete(synchronize_session=False)
        db.session.commit()
        stats["deleted"] += len(ids)
        stats["images"] += delete_images(paths)
    logger.info("Purged %d unmatched listings and %d cached images", stats["deleted"], stats["images"])
    return stats


def purge_unmatched_anyway() -> dict:
    """The same, once you've been told it looks wrong and said to go ahead."""
    return purge_unmatched(force=True)
