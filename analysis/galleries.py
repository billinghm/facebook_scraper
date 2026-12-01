"""Rebuild galleries that were collected before the gallery-pollution fix.

``parse_detail_payload`` used to take every image on an item page, so a
listing's gallery was padded with the seller's other items and "more like
this" photos. New fetches are right; this repairs the old ones.

``ensure_gallery`` can't do it: it only downloads photo rows that are missing,
and never questions rows that exist. So a polluted listing is rebuilt from
scratch: fetch the page again, drop every photo row and cached file, and let
``apply_detail`` + ``ensure_gallery`` recreate the gallery from the listing's
own photos.

Which listings need it is decided by state, not by clock: anything whose item
page was last fetched before GALLERY_FIXED_AT. Repairing re-fetches the page,
which stamps ``detail_fetched_at`` with now, so each listing is repaired once.
"""
from __future__ import annotations

from datetime import datetime

from ..db_instance import db
from ..logging_setup import logger
from ..models import utcnow
from ..scrapers import detail, images

# When the parser fix landed (UTC). Pages fetched before this carry a polluted
# gallery; pages fetched after do not.
GALLERY_FIXED_AT = datetime(2026, 12, 1, 12, 0, 0)


def needs_repair(listing) -> bool:
    # Auction lots never had a polluted Facebook gallery, and have no Facebook
    # page to rebuild one from.
    return (not listing.is_auction
            and listing.detail_fetched_at is not None
            and listing.detail_fetched_at < GALLERY_FIXED_AT)


def repair_gallery(listing) -> bool:
    """Re-fetch the page and rebuild this listing's gallery. Makes one Facebook
    request, so call it only while holding the scrape lock. Returns True if the
    gallery was rebuilt; on a failed fetch the listing is left untouched (and so
    is retried next time)."""
    parsed, gone = detail.fetch_detail(listing.fb_id)
    if gone:
        listing.is_active = False
        listing.detail_fetched_at = utcnow()
        db.session.commit()
        return False
    if not parsed:
        return False

    images.delete_images([p.local_path for p in listing.photos])
    for photo in list(listing.photos):
        db.session.delete(photo)
    db.session.flush()
    listing.photos = []
    detail.apply_detail(listing, parsed)     # re-adds rows and stamps detail_fetched_at
    db.session.commit()
    logger.info("Rebuilt gallery for %s: %d photo(s)", listing.fb_id, len(listing.photos))
    return True


def enrich(listing) -> bool:
    """Fetch and apply the item page if it has never been fetched. Returns
    False when the listing turns out to be gone (it is marked inactive). One
    Facebook request, so only while holding the scrape lock."""
    if listing.detail_fetched_at is not None or listing.is_auction:
        # An auction lot is complete at ingest and has no Facebook page: never
        # fetched here, whatever its stamp says.
        return listing.is_active
    parsed, gone = detail.fetch_detail(listing.fb_id)
    if gone:
        listing.is_active = False
        listing.detail_fetched_at = utcnow()
        db.session.commit()
        return False
    if parsed:
        detail.apply_detail(listing, parsed)
        db.session.commit()
    return True


def prepare_photos(listing, limit: int) -> list[str]:
    """Absolute paths of up to ``limit`` local images of this listing's own photos.

    Enriches first if the page has never been fetched (the gallery URLs come
    from it); rebuilds a gallery fetched before the pollution fix; downloads
    the gallery via the same ensure_gallery the web UI uses, which re-fetches
    fresh URLs itself if the stored ones have expired. Falls back to the search
    thumbnail only when there is no gallery at all. Returns [] when the listing
    turns out to be gone, which callers skip. Makes Facebook requests, so call
    it only while holding the scrape lock.
    """
    import os
    if not enrich(listing):
        return []
    if needs_repair(listing):
        repair_gallery(listing)
        if not listing.is_active:
            return []

    detail.ensure_gallery(listing)

    static_dir = images._STATIC_DIR
    paths = []
    for photo in listing.photos:
        if photo.local_path:
            abs_path = os.path.join(static_dir, photo.local_path)
            if os.path.isfile(abs_path) and os.path.getsize(abs_path) > 0:
                paths.append(os.path.abspath(abs_path))
        if len(paths) >= limit:
            break
    if not paths and listing.thumbnail_path:
        abs_path = os.path.join(static_dir, listing.thumbnail_path)
        if os.path.isfile(abs_path):
            paths.append(os.path.abspath(abs_path))
    return paths
