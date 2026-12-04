"""Where a "Town, STATE" label is — the gazetteer behind the place gates.

Facebook gives a listing a label and nothing else (location_lat/lng are null),
and it pads a category's radius-limited search with listings from further away,
so the labels a local category learns include towns hundreds of km out. This
module geocodes labels into :class:`PlaceCoord`, then measures every learned
:class:`CategoryPlace` against its category's anchor and switches off the ones
far outside the radius.

Sources, cheapest first: the yard/suburb table in scrapers/auctions/yards.py
(free, offline), then OpenStreetMap Nominatim. Nominatim's usage policy is
respected: one request at a time, at least a second apart, a descriptive
User-Agent, and every answer (including "not found") cached for good.
Environment knobs:

    FB_GEOCODE_BUDGET       network lookups per pipeline run (default 60)
    FB_PLACE_RADIUS_SLACK   a learned place is auto-disabled beyond radius x this (1.25)
"""
from __future__ import annotations

import math
import os
import time
from datetime import timedelta

from .db_instance import db
from .logging_setup import logger
from .models import CategoryPlace, PlaceCoord, SearchCategory, place_key, utcnow
from .scrapers.auctions.yards import YARDS

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "facebook-scraper-place-geocoder/1.0"
MIN_INTERVAL_S = 1.1            # Nominatim policy: max 1 request/second
ERROR_RETRY_AFTER = timedelta(days=7)
MAX_CONSECUTIVE_FAILURES = 3

_STATES = {"QLD": "Queensland", "NSW": "New South Wales", "VIC": "Victoria",
           "SA": "South Australia", "WA": "Western Australia", "TAS": "Tasmania",
           "NT": "Northern Territory", "ACT": "Australian Capital Territory"}


class GeocoderUnavailable(Exception):
    """The service could not be reached or refused us (network down, 429, 5xx).
    Says nothing about the label, so nothing is cached and the run stops."""


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0088 * math.asin(math.sqrt(a))


def split_label(label: str | None) -> tuple[str, str] | None:
    """("Port Macquarie", "NSW") from "Port Macquarie, NSW"; None if unparseable."""
    if not label or "," not in label:
        return None
    town, _, state = label.rpartition(",")
    town, state = town.strip(), state.strip().upper()
    if not town or state not in _STATES:
        return None
    return town, state


def coords_for(label: str | None) -> tuple[float, float] | None:
    """Stored coordinates for a label. DB lookup only — never touches the network."""
    key = place_key(label)
    if not key:
        return None
    row = db.session.get(PlaceCoord, key)
    if row is not None and row.status == "ok" and row.lat is not None:
        return row.lat, row.lng
    return None


def _from_yards(town: str, state: str) -> tuple[float, float] | None:
    hit = YARDS.get(town.lower())
    if hit and hit[2] == state:
        return hit[0], hit[1]
    return None


def nominatim_fetch(town: str, state: str) -> list[dict]:
    """One Nominatim search. Raises GeocoderUnavailable when the service is
    unreachable or throttling us."""
    import requests
    try:
        resp = requests.get(
            NOMINATIM_URL,
            params={"format": "jsonv2", "countrycodes": "au", "limit": 1,
                    "q": f"{town}, {state}, Australia"},
            headers={"User-Agent": USER_AGENT}, timeout=20)
    except requests.RequestException as exc:
        raise GeocoderUnavailable(f"{type(exc).__name__}: {exc}") from exc
    if resp.status_code == 429 or resp.status_code >= 500:
        raise GeocoderUnavailable(f"HTTP {resp.status_code}")
    resp.raise_for_status()
    return resp.json()


_last_lookup = 0.0


def locate(label: str | None, *, now=None, fetch=None) -> tuple[float, float] | None:
    """Coordinates for one "Town, STATE" label: the stored gazetteer first, then
    the auction-yard table, then ONE Nominatim lookup, whose answer (including
    "not found") is stored like geocode_pending's. Never raises; None when the
    town can't be placed or the geocoder is unavailable. Paced to Nominatim's
    one request a second across calls."""
    global _last_lookup
    hit = coords_for(label)
    if hit:
        return hit
    key = place_key(label)
    parts = split_label(label)
    if not key or parts is None:
        return None
    now = now or utcnow()
    row = db.session.get(PlaceCoord, key)
    if row is not None and (row.status == "not_found" or (
            row.status == "error" and row.looked_up_at
            and now - row.looked_up_at < ERROR_RETRY_AFTER)):
        return None
    town, state = parts
    try:
        hit = _from_yards(town, state)
        if hit:
            _store(label, "ok", hit, now)
            return hit
        wait = MIN_INTERVAL_S - (time.monotonic() - _last_lookup)
        if wait > 0:
            time.sleep(wait)
        _last_lookup = time.monotonic()
        results = (fetch or nominatim_fetch)(town, state)
        first = results[0] if results else None
        coords = (float(first["lat"]), float(first["lon"])) if first else None
        _store(label, "ok" if coords else "not_found", coords, now)
        return coords
    except GeocoderUnavailable as exc:
        logger.warning("Geocoder unavailable for %r: %s", label, exc)
        return None
    except Exception as exc:
        logger.warning("Geocoding %r failed: %s: %s", label, type(exc).__name__, exc)
        try:
            _store(label, "error", None, now)
        except Exception:
            db.session.rollback()
        return None


def _pending_labels(now) -> list[str]:
    """Distinct category-place labels with no usable gazetteer entry, most
    seen first (the towns that matter get answered first)."""
    done = {key: (status, at) for key, status, at in
            db.session.query(PlaceCoord.place_key, PlaceCoord.status,
                             PlaceCoord.looked_up_at)}
    seen: dict[str, tuple[int, str]] = {}
    for label, count in db.session.query(CategoryPlace.label, CategoryPlace.seen_count):
        key = place_key(label)
        if not key:
            continue
        prev = seen.get(key, (0, label))
        seen[key] = (prev[0] + (count or 0), prev[1])
    out = []
    for key, (count, label) in seen.items():
        hit = done.get(key)
        if hit is not None:
            status, at = hit
            if status != "error" or (at and now - at < ERROR_RETRY_AFTER):
                continue
        out.append((count, label))
    out.sort(key=lambda t: -t[0])
    return [label for _, label in out]


def _store(label: str, status: str, coords, now) -> None:
    key = place_key(label)
    row = db.session.get(PlaceCoord, key)
    if row is None:
        row = PlaceCoord(place_key=key, label=label.strip())
        db.session.add(row)
    row.status, row.looked_up_at = status, now
    row.lat, row.lng = (coords if coords else (None, None))
    db.session.commit()


def geocode_pending(limit: int = 60, *, now=None, fetch=None, sleep=None) -> dict:
    """Geocode up to ``limit`` unknown labels over the network (yard-table hits
    are free and don't count). ``fetch(town, state) -> list[dict]`` and
    ``sleep(seconds)`` are injectable for tests."""
    now = now or utcnow()
    fetch = fetch or nominatim_fetch
    sleep = sleep or time.sleep
    stats = {"pending": 0, "yards": 0, "ok": 0, "not_found": 0, "error": 0,
             "network_lookups": 0, "deferred": 0, "aborted": None}
    labels = _pending_labels(now)
    stats["pending"] = len(labels)
    failures = 0
    for label in labels:
        parts = split_label(label)
        if parts is None:
            _store(label, "not_found", None, now)
            stats["not_found"] += 1
            continue
        town, state = parts
        hit = _from_yards(town, state)
        if hit:
            _store(label, "ok", hit, now)
            stats["yards"] += 1
            continue
        if stats["network_lookups"] >= limit:
            stats["deferred"] += 1         # keep draining the free yard hits
            continue
        if stats["network_lookups"]:
            sleep(MIN_INTERVAL_S)          # Nominatim: at most one request a second
        stats["network_lookups"] += 1
        try:
            results = fetch(town, state)
        except GeocoderUnavailable as exc:
            failures += 1
            logger.warning("Geocoder unavailable for %r: %s", label, exc)
            if failures >= MAX_CONSECUTIVE_FAILURES:
                stats["aborted"] = str(exc)
                break
            continue
        except Exception as exc:
            logger.warning("Geocoding %r failed: %s: %s", label, type(exc).__name__, exc)
            _store(label, "error", None, now)
            stats["error"] += 1
            continue
        failures = 0
        try:
            first = results[0] if results else None
            coords = (float(first["lat"]), float(first["lon"])) if first else None
        except (KeyError, TypeError, ValueError, IndexError):
            _store(label, "error", None, now)
            stats["error"] += 1
            continue
        if coords is None:
            _store(label, "not_found", None, now)
            stats["not_found"] += 1
        else:
            _store(label, "ok", coords, now)
            stats["ok"] += 1
    return stats


def apply_place_distances() -> dict:
    """Measure every category place against its category's anchor, and switch
    off learned places far outside the radius.

    Manual places are measured (for display) but never touched. A place the
    user re-enabled (``user_override``) is never auto-disabled again. Places
    without coordinates are left as they are and counted.
    """
    slack = _env_float("FB_PLACE_RADIUS_SLACK", 1.25)
    coords = {k: (lat, lng) for k, lat, lng in
              db.session.query(PlaceCoord.place_key, PlaceCoord.lat, PlaceCoord.lng)
              .filter(PlaceCoord.status == "ok", PlaceCoord.lat.isnot(None))}
    stats = {"measured": 0, "disabled": 0, "reenabled": 0, "no_coords": 0,
             "disabled_by_category": {}}
    for cat in SearchCategory.query.filter(SearchCategory.location_id.isnot(None)).all():
        loc = cat.location
        if loc is None:
            continue
        limit_km = cat.effective_radius(loc) * slack
        for place in cat.places:
            point = coords.get(place_key(place.label))
            if point is None:
                stats["no_coords"] += 1
                continue
            place.distance_km = round(haversine_km(loc.latitude, loc.longitude, *point), 1)
            stats["measured"] += 1
            if place.source == "manual" or place.user_override:
                continue
            if place.distance_km > limit_km and place.enabled:
                place.enabled, place.auto_disabled = False, True
                stats["disabled"] += 1
                stats["disabled_by_category"][cat.name] = \
                    stats["disabled_by_category"].get(cat.name, 0) + 1
            elif place.distance_km <= limit_km and place.auto_disabled and not place.enabled:
                place.enabled, place.auto_disabled = True, False
                stats["reenabled"] += 1
    db.session.commit()
    return stats


def main(limit: int | None = None) -> dict:
    """Runner step: geocode a budget's worth of labels, then apply distances.
    Never raises — a dead network must not fail (or lose) the rest of the run."""
    limit = _env_int("FB_GEOCODE_BUDGET", 60) if limit is None else limit
    out: dict = {}
    try:
        out["geocode"] = geocode_pending(limit)
    except Exception as exc:
        db.session.rollback()
        logger.exception("Place geocoding failed")
        out["error"] = f"geocode: {exc}"
    try:
        out["places"] = apply_place_distances()
    except Exception as exc:
        db.session.rollback()
        logger.exception("Applying place distances failed")
        out["error"] = f"distances: {exc}"
    logger.info("Place geography: %s", out)
    return out
