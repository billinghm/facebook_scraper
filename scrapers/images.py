"""Download-once image cache.

Facebook's CDN URLs are signed and expire within days, so a stored URL is not a
stored image — anything not downloaded now is gone permanently, including for
listings that later sell or get deleted. Files land in the blueprint's static
folder so nginx serves them directly on the server.
"""
from __future__ import annotations

import os
import re

from ..logging_setup import logger

try:
    from curl_cffi import requests as _http
    _IMPERSONATE = {"impersonate": "chrome"}
except ImportError:      # pragma: no cover - depends on the environment
    import requests as _http
    _IMPERSONATE = {}

_STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")
PHOTO_DIR = os.path.join(_STATIC_DIR, "listing_photos")
PHOTO_SUBDIR = "listing_photos"      # what gets stored in the DB, relative to static/

TIMEOUT = 20
_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]")


def _safe_key(key: str) -> str:
    """Listing ids are numeric, but they arrive from the network — never let one
    walk out of the photo directory."""
    return _UNSAFE.sub("_", str(key))[:80]


def delete_images(rel_paths) -> int:
    """Remove cached image files by their static-relative paths.

    Deleting a listing row cascades to its photo rows, but the files on disk are
    not in the database's world — without this they'd accumulate forever as
    orphans. Paths are re-joined through the photo directory and checked, so a
    tampered value can't delete something outside it.
    """
    removed = 0
    for rel in rel_paths:
        if not rel:
            continue
        abs_path = os.path.abspath(os.path.join(_STATIC_DIR, rel))
        if not abs_path.startswith(os.path.abspath(PHOTO_DIR) + os.sep):
            logger.warning("Refusing to delete outside the photo directory: %r", rel)
            continue
        try:
            os.remove(abs_path)
            removed += 1
        except OSError:
            pass
    return removed


def cache_image(key: str, url: str | None) -> str | None:
    """Download ``url`` once to ``listing_photos/<key>.jpg``.

    Returns the static-relative path if a cached file exists afterwards, else
    None. Failures are swallowed — a missing photo must never fail a scrape.
    """
    if not url:
        return None

    filename = f"{_safe_key(key)}.jpg"
    rel_path = f"{PHOTO_SUBDIR}/{filename}"
    abs_path = os.path.join(PHOTO_DIR, filename)

    if os.path.exists(abs_path) and os.path.getsize(abs_path) > 0:
        return rel_path

    try:
        os.makedirs(PHOTO_DIR, exist_ok=True)
        resp = _http.get(str(url), timeout=TIMEOUT, **_IMPERSONATE)
        if resp.status_code == 200 and resp.content:
            tmp = f"{abs_path}.tmp"
            with open(tmp, "wb") as fh:
                fh.write(resp.content)
            os.replace(tmp, abs_path)     # never leave a half-written image
            return rel_path
        logger.debug("Image fetch for %s returned HTTP %s", key, resp.status_code)
    except Exception as exc:
        logger.debug("Image download failed for %s: %s", key, exc)
    return None
