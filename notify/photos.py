"""Cover photos for the emails, embedded in the message itself.

Not links: Gmail fetches remote images through its own proxy, which can't
reach the home server, and Facebook's photo URLs expire within days. So the
listing's first cached photo is attached inline (``cid:``), shrunk to a
sensible width when Pillow is installed (it is on the server).
"""
from __future__ import annotations

import io
import os
import re

from ..logging_setup import logger

WIDTH = 480
MAX_RAW_BYTES = 350_000      # without Pillow, only a photo already this small


def _static_dir() -> str:
    from ..scrapers import images
    return images._STATIC_DIR


def cover_path(listing) -> str | None:
    """The first cached gallery photo, else the search thumbnail, else None."""
    static = _static_dir()
    candidates = [p.local_path for p in (listing.photos or []) if p.local_path]
    if listing.thumbnail_path:
        candidates.append(listing.thumbnail_path)
    for rel in candidates:
        path = os.path.join(static, rel)
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return path
    return None


def cover_bytes(listing, width: int = WIDTH) -> bytes | None:
    """JPEG bytes of the cover photo, at most ``width`` wide. Never raises."""
    path = cover_path(listing)
    if path is None:
        return None
    try:
        try:
            from PIL import Image
        except ImportError:
            return open(path, "rb").read() if os.path.getsize(path) <= MAX_RAW_BYTES else None
        with Image.open(path) as img:
            img = img.convert("RGB")
            if img.width > width:
                img = img.resize((width, round(img.height * width / img.width)))
            out = io.BytesIO()
            img.save(out, "JPEG", quality=80)
            return out.getvalue()
    except Exception:
        logger.debug("Couldn't prepare the cover photo for %s", listing.fb_id, exc_info=True)
        return None


def cid_for(listing) -> str:
    return "car-" + re.sub(r"[^A-Za-z0-9]+", "-", str(listing.fb_id)) + "@scraper"


def attach(images: dict | None, listing) -> str | None:
    """Add the listing's cover photo to ``images`` ({cid: bytes}) and return
    its cid, or None when there is no photo (or no dict to collect into)."""
    if images is None:
        return None
    cid = cid_for(listing)
    if cid not in images:
        data = cover_bytes(listing)
        if data is None:
            return None
        images[cid] = data
    return cid
