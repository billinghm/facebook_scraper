"""Logged-out Marketplace search: the fallback while the account is blocked.

When Facebook blocks search for the scraper's account (health's
``fb_search_throttled``), the same search still works with no cookies at all:
the public search page is rendered server-side with the first page of results
(24 listings) embedded as JSON, in the same shape the GraphQL search returns, so
``parse_search_payload`` reads it unchanged. Measured 2026-12-03:

* radius (``radius``), price (``minPrice``/``maxPrice``, dollars) and the Sold
  filter (``availability=out of stock``) are honoured;
* the category filter cannot be set, so non-vehicles come back too (the matcher
  and the pricing pool already filter on ``fb_category_id``);
* the location is ONLY the city in the path. Coordinates in the query string
  are ignored, and a city NAME Facebook doesn't know (``townsville``,
  ``canberra``, ``hobart``...) silently becomes San Francisco. Facebook's
  numeric city-page id works for every anchor, so that is what is used
  (``CITY_IDS``, or for a new anchor the id found in stored listings from that
  town), and the location the page actually used is checked against the anchor
  before anything is kept;
* there is no second page: past the first 24, Facebook asks for a login.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlencode

from curl_cffi import requests

from ..logging_setup import logger
from .gql_client import DEFAULT_TIMEOUT, GraphQLError
from .parse import parse_search_payload

BASE = "https://www.facebook.com/marketplace"
# Anchor name (lower case) -> Facebook's city-page id, the path the logged-out
# search page resolves. Read from listings' reverse_geocode.city_page and each
# checked logged out on 2026-12-03 (all searched at the right coordinates).
CITY_IDS = {
    "brisbane": "102146663160831",
    "sydney": "110884905606108",
    "melbourne": "116190411724975",
    "perth": "108252552529332",
    "adelaide": "115970731750761",
    "canberra": "106270089409734",
    "hobart": "108811925809277",
    "darwin": "108143959213846",
    "cairns": "106224222749402",
    "townsville": "109177059102294",
    "alice springs": "107929299235881",
    "kalgoorlie": "111839838837172",
}
_learned: dict[str, str | None] = {}
# How far (degrees) the page's own location may sit from the anchor's.
MAX_OFFSET_DEG = 1.0

_SCRIPT_RE = re.compile(r'<script type="application/json"[^>]*>(.*?)</script>', re.S)
_LAT_RE = re.compile(r'"filter_location_latitude":\s*(-?[\d.]+)')
_LNG_RE = re.compile(r'"filter_location_longitude":\s*(-?[\d.]+)')
_AVAILABLE_RE = re.compile(r'"commerce_search_and_rp_available":\s*(true|false)')


class PublicSearchError(GraphQLError):
    """The logged-out page couldn't be used for this search."""


def city_slug(location_name: str | None) -> str | None:
    """The logged-out city path (Facebook's city-page id) for an anchor, or None
    if it isn't known and no stored listing from that town carries one."""
    key = (location_name or "").strip().lower()
    if not key:
        return None
    if key in CITY_IDS:
        return CITY_IDS[key]
    if key not in _learned:
        _learned[key] = _city_id_from_listings(location_name.strip())
    return _learned[key]


def _city_id_from_listings(city: str) -> str | None:
    """The city-page id stored search results give for ``city``, if any."""
    try:
        from ..models import Listing
        pattern = re.compile(r'"city":"%s","state":"[A-Z]+","city_page":\{"display_name":'
                             r'"[^"]*","id":"(\d+)"' % re.escape(city), re.I)
        rows = (Listing.query.with_entities(Listing.raw_search_json)
                .filter(Listing.location_text.ilike(f"{city},%"),
                        Listing.raw_search_json.like('%city_page%'))
                .limit(30).all())
        for (raw,) in rows:
            m = pattern.search(raw or "")
            if m:
                return m.group(1)
    except Exception as exc:
        logger.debug("city id lookup for %r failed: %s", city, exc)
    return None


def build_url(slug: str, *, query: str, radius_km: int | None = None,
              price_min: int | None = None, price_max: int | None = None,
              available: bool = True) -> str:
    params = {"query": query, "exact": "false"}
    if price_min:
        params["minPrice"] = int(price_min)
    if price_max:
        params["maxPrice"] = int(price_max)
    if radius_km:
        params["radius"] = int(radius_km)
    if not available:
        params["availability"] = "out of stock"
    return f"{BASE}/{slug}/search?{urlencode(params)}"


def parse_page(html: str, *, latitude: float, longitude: float,
               available: bool = True) -> list[dict]:
    """The listings embedded in a logged-out search page, after checking the
    page searched where (and for what) it was asked to."""
    lat, lng = _LAT_RE.search(html), _LNG_RE.search(html)
    if not lat or not lng:
        raise PublicSearchError("the logged-out search page carried no search location")
    got = (float(lat.group(1)), float(lng.group(1)))
    if abs(got[0] - latitude) > MAX_OFFSET_DEG or abs(got[1] - longitude) > MAX_OFFSET_DEG:
        raise PublicSearchError(f"Facebook searched at {got[0]:.2f},{got[1]:.2f}, not the "
                                f"anchor at {latitude:.2f},{longitude:.2f}")
    avail = _AVAILABLE_RE.search(html)
    if avail and (avail.group(1) == "true") != bool(available):
        raise PublicSearchError("the page ignored the availability (Sold) filter")
    found: dict[str, dict] = {}
    for match in _SCRIPT_RE.finditer(html):
        text = match.group(1)
        if "marketplace_search" not in text:
            continue
        try:
            blob = json.loads(text)
        except ValueError:
            continue
        for row in parse_search_payload(blob)[0]:
            found.setdefault(row["fb_id"], row)
    return list(found.values())


def search(*, query: str, location_name: str, latitude: float, longitude: float,
           radius_km: int | None = None, price_min: int | None = None,
           price_max: int | None = None, available: bool = True) -> list[dict]:
    """One logged-out search: the first page of results, as listing dicts.

    Raises PublicSearchError when the anchor has no known city path, the
    request fails, or the page searched somewhere else."""
    slug = city_slug(location_name)
    if slug is None:
        raise PublicSearchError(f"no logged-out city page for {location_name!r}")
    url = build_url(slug, query=query, radius_km=radius_km, price_min=price_min,
                    price_max=price_max, available=available)
    try:
        # No cookies: this must never carry the blocked account's session.
        resp = requests.get(url, impersonate="chrome", timeout=DEFAULT_TIMEOUT)
    except Exception as exc:
        raise PublicSearchError(f"logged-out search request failed: {exc}") from exc
    if resp.status_code != 200:
        raise PublicSearchError(f"logged-out search returned HTTP {resp.status_code}")
    rows = parse_page(resp.text, latitude=latitude, longitude=longitude, available=available)
    logger.debug("Logged-out search %r @ %s: %d listings", query, slug, len(rows))
    return rows
