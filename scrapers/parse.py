"""Turn raw GraphQL payloads into flat dicts our models understand.

The single mapping choke point: everything Facebook-shaped stops here, and the
rest of the app deals only in plain keys.

**Parsed by shape, not by path.** The obvious implementation reaches down a
fixed path like ``data.marketplace_search.feed_units.edges[].node.listing`` —
which breaks the first time Facebook reorganises its response, and breaks
*silently*, returning zero listings from a scrape that looked fine. Instead
:func:`iter_listing_nodes` walks the whole payload looking for objects that
*look* like listings (an id plus a marketplace title or a price). Facebook can
move them anywhere in the tree and they're still found.

The raw payload is stored alongside the parsed fields regardless, so anything
this file fails to extract can be recovered later without re-scraping.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Iterator

# Australian states, longest-first so "Western Australia" wins over "Australia".
_AU_STATES = {
    "new south wales": "NSW", "victoria": "VIC", "queensland": "QLD",
    "south australia": "SA", "western australia": "WA", "tasmania": "TAS",
    "northern territory": "NT", "australian capital territory": "ACT",
    "nsw": "NSW", "vic": "VIC", "qld": "QLD", "sa": "SA",
    "wa": "WA", "tas": "TAS", "nt": "NT", "act": "ACT",
}

_ODOMETER = re.compile(r"([\d][\d,\.]*)\s*(?:km|kms|kilometre|kilometer)", re.I)
_YEAR = re.compile(r"\b(19[5-9]\d|20[0-4]\d)\b")
_TRANSMISSION = {"automatic": "Automatic", "auto": "Automatic",
                 "manual": "Manual", "cvt": "Automatic", "tiptronic": "Automatic"}
_FUEL = {"petrol": "Petrol", "gasoline": "Petrol", "diesel": "Diesel",
         "hybrid": "Hybrid", "electric": "Electric", "lpg": "LPG"}


# ── Small safe accessors ──────────────────────────────────────────────────────
def _first(node: dict, *keys: str):
    for k in keys:
        v = node.get(k)
        if v not in (None, "", [], {}):
            return v
    return None


def _deep_get(node: Any, *path: str):
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _to_float(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = re.sub(r"[^\d.\-]", "", str(value))
    try:
        return float(cleaned) if cleaned not in ("", "-", ".") else None
    except ValueError:
        return None


def _to_int(value) -> int | None:
    f = _to_float(value)
    return int(f) if f is not None else None


# ── Shape-based discovery ─────────────────────────────────────────────────────
def _looks_like_listing(node: dict) -> bool:
    if not isinstance(node, dict) or not node.get("id"):
        return False
    return "marketplace_listing_title" in node or "listing_price" in node


def iter_listing_nodes(payload: Any, _seen: set[int] | None = None) -> Iterator[dict]:
    """Yield every listing-shaped object anywhere in the payload, deduped by id."""
    if _seen is None:
        _seen = set()

    if isinstance(payload, dict):
        if _looks_like_listing(payload):
            key = id(payload)
            if key not in _seen:
                _seen.add(key)
                yield payload
        for value in payload.values():
            yield from iter_listing_nodes(value, _seen)
    elif isinstance(payload, list):
        for item in payload:
            yield from iter_listing_nodes(item, _seen)


def find_page_info(payload: Any) -> dict:
    """Locate the pagination cursor, wherever Facebook put it this week."""
    if isinstance(payload, dict):
        if "end_cursor" in payload or "has_next_page" in payload:
            return {
                "end_cursor": payload.get("end_cursor"),
                "has_next_page": bool(payload.get("has_next_page")),
            }
        for value in payload.values():
            found = find_page_info(value)
            if found:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = find_page_info(item)
            if found:
                return found
    return {}


# ── Field extraction ──────────────────────────────────────────────────────────
def _parse_price(node: dict) -> tuple[float | None, str | None, str | None]:
    price = _first(node, "listing_price", "price") or {}
    if not isinstance(price, dict):
        return _to_float(price), None, None
    amount = _to_float(_first(price, "amount", "amount_with_offset"))
    # amount_with_offset is in minor units (cents).
    if amount is not None and price.get("amount") is None and price.get("amount_with_offset"):
        amount /= 100.0
    formatted = _first(price, "formatted_amount", "formatted_amount_zeros_stripped", "text")
    currency = _first(price, "currency", "currency_code")
    return amount, currency, formatted


def _normalize_state(raw: str | None) -> str | None:
    if not raw:
        return None
    return _AU_STATES.get(raw.strip().lower(), raw.strip()[:32])


def _parse_location(node: dict) -> dict:
    geo = _deep_get(node, "location", "reverse_geocode") or {}
    city = _first(geo, "city") if isinstance(geo, dict) else None
    state = _normalize_state(_first(geo, "state", "state_page_name") if isinstance(geo, dict) else None)

    text = None
    if isinstance(geo, dict):
        text = _first(geo, "city_page_long_name", "display_name")
    if not text:
        text = ", ".join(p for p in (city, state) if p) or None
    if not text:
        text = _first(node, "location_text", "custom_location_text")

    coords = _deep_get(node, "location", "latitude_longitude") or {}
    return {
        "location_text": text,
        "location_state": state,
        "location_lat": _to_float(coords.get("latitude") if isinstance(coords, dict) else None),
        "location_lng": _to_float(coords.get("longitude") if isinstance(coords, dict) else None),
    }


def _parse_photo_url(node: dict) -> str | None:
    for path in (("primary_listing_photo", "image", "uri"),
                 ("primary_listing_photo", "listing_image", "uri"),
                 ("listing_photos", 0, "image", "uri")):
        cur: Any = node
        for key in path:
            if isinstance(key, int):
                cur = cur[key] if isinstance(cur, list) and len(cur) > key else None
            else:
                cur = cur.get(key) if isinstance(cur, dict) else None
            if cur is None:
                break
        if isinstance(cur, str):
            return cur
    return None


def _subtitle_text(node: dict) -> str:
    """Vehicle listings carry "128,000 km · Automatic" style subtitles, which is
    often the only structured data present before detail enrichment."""
    parts: list[str] = []
    subs = _first(node, "custom_sub_titles_with_rendering_flags", "custom_sub_titles") or []
    if isinstance(subs, list):
        for s in subs:
            if isinstance(s, dict):
                text = _first(s, "subtitle", "text")
                if text:
                    parts.append(str(text))
            elif isinstance(s, str):
                parts.append(s)
    return " · ".join(parts)


def _extract_vehicle_hints(text: str) -> dict:
    """Best-effort year/odometer/transmission/fuel from free text."""
    out: dict = {}
    lowered = text.lower()

    m = _ODOMETER.search(text)
    if m:
        out["odometer_km"] = _to_int(m.group(1))

    m = _YEAR.search(text)
    if m:
        year = int(m.group(0))
        if 1950 <= year <= datetime.now().year + 1:
            out["year"] = year

    for token, value in _TRANSMISSION.items():
        if re.search(rf"\b{token}\b", lowered):
            out["transmission"] = value
            break
    for token, value in _FUEL.items():
        if re.search(rf"\b{token}\b", lowered):
            out["fuel_type"] = value
            break
    return out


def parse_listing(node: dict) -> dict | None:
    """One search-result node → flat dict keyed like the Listing model."""
    fb_id = str(node.get("id") or "").strip()
    if not fb_id:
        return None

    title = _first(node, "marketplace_listing_title", "custom_title", "title")
    amount, currency, formatted = _parse_price(node)
    seller = _first(node, "marketplace_listing_seller", "seller") or {}

    data = {
        "fb_id": fb_id,
        "url": f"https://www.facebook.com/marketplace/item/{fb_id}/",
        "title": title,
        "price_amount": amount,
        "price_currency": currency,
        "formatted_price": formatted,
        "seller_name": _first(seller, "name") if isinstance(seller, dict) else None,
        "seller_id": str(_first(seller, "id") or "") or None if isinstance(seller, dict) else None,
        "is_sold": bool(_first(node, "is_sold", "is_pending") or False),
        "photo_url": _parse_photo_url(node),
        # Facebook's own category. The only trustworthy car/not-car signal we
        # get for free on every search result.
        "fb_category_id": (str(_first(node, "marketplace_listing_category_id") or "")
                           or None),
    }
    data.update(_parse_location(node))

    # Title and subtitles are the only vehicle signal available pre-enrichment.
    hints = _extract_vehicle_hints(" ".join(filter(None, [title, _subtitle_text(node)])))
    data.update(hints)
    return data


def parse_search_payload(payload: dict) -> tuple[list[dict], dict]:
    """(listings, page_info) for one search response."""
    listings = []
    for node in iter_listing_nodes(payload):
        parsed = parse_listing(node)
        if parsed:
            parsed["_raw"] = node
            listings.append(parsed)
    return listings, find_page_info(payload)


# ── Detail payloads ───────────────────────────────────────────────────────────
_ATTRIBUTE_KEYS = {
    # Make/model/body arrive under several different names depending on the
    # listing type — the plain `vehicle_make` form was absent from every real
    # payload sampled, while the *_name / *_display_name forms are what the
    # vehicle listings actually carry.
    "vehicle_make": "make", "vehicle_make_name": "make",
    "vehicle_make_display_name": "make",
    "vehicle_model": "model", "vehicle_model_name": "model",
    "vehicle_model_display_name": "model",
    "vehicle_trim": "variant", "vehicle_trim_name": "variant",
    "vehicle_trim_display_name": "variant",
    "vehicle_body_style": "body_style", "vehicle_transmission_type": "transmission",
    "vehicle_fuel_type": "fuel_type", "vehicle_odometer_data": "odometer_km",
    "vehicle_exterior_color": "colour_ext", "vehicle_interior_color": "colour_int",
    "vehicle_drivetrain": "drivetrain", "vehicle_engine_type": "engine",
    "vehicle_condition": "condition", "vehicle_year": "year",
}


def _own_photo_urls(payload: Any, fb_id: str) -> list[str]:
    """Photo URLs from the ``listing_photos`` of the node that IS this listing.

    Returns [] when no such node (or no photos on it) exists, so the caller can
    fall back rather than ending up with an empty gallery.
    """
    found: list[str] = []

    def walk(node: Any) -> bool:
        if isinstance(node, dict):
            photos = node.get("listing_photos")
            if str(node.get("id") or "") == fb_id and isinstance(photos, list):
                for photo in photos:
                    uri = _deep_get(photo, "image", "uri") if isinstance(photo, dict) else None
                    if isinstance(uri, str) and uri not in found:
                        found.append(uri)
                if found:
                    return True
            return any(walk(v) for v in node.values())
        if isinstance(node, list):
            return any(walk(v) for v in node)
        return False

    walk(payload)
    return found


def parse_detail_payload(payload: dict, fb_id: str | None = None) -> dict:
    """Extract description, vehicle attributes and the photo gallery.

    With ``fb_id``, also this listing's own price and sold flag. The item page
    carries a dozen listing-shaped nodes ("more like this"), so those two are
    read only from the node whose id is the listing's, and only once.

    Falls back to scanning for the attribute keys anywhere in the tree, for the
    same reason the search parser does.

    Also collects **every** ``vehicle_*`` key it encounters into
    ``_vehicle_raw``, including ones this mapping doesn't know about. Facebook
    names these fields inconsistently between listing types, and storing the
    unmapped ones is what makes a field back-fillable later without re-scraping
    — the whole point of keeping raw data.
    """
    out: dict = {"photo_urls": [], "_vehicle_raw": {}}

    def visit(node: Any):
        if isinstance(node, dict):
            if (fb_id and "is_sold" not in out
                    and str(node.get("id") or "") == fb_id
                    and ("listing_price" in node or "is_sold" in node)):
                amount, currency, formatted = _parse_price(node)
                if amount is not None:
                    out["price_amount"] = amount
                    out["price_currency"] = currency
                    out["formatted_price"] = formatted
                out["is_sold"] = bool(_first(node, "is_sold", "is_pending") or False)

            for key, value in node.items():
                if key.startswith("vehicle_") and key not in out["_vehicle_raw"]:
                    if not isinstance(value, (dict, list)) or isinstance(value, dict):
                        out["_vehicle_raw"][key] = value

            for raw_key, our_key in _ATTRIBUTE_KEYS.items():
                if raw_key in node and our_key not in out:
                    value = node[raw_key]
                    if isinstance(value, dict):
                        value = _first(value, "value", "text", "name", "unit_value",
                                       "display_name", "label")
                    if value not in (None, "", [], {}):
                        out[our_key] = value

            if "description" not in out:
                desc = _first(node, "redacted_description", "description")
                if isinstance(desc, dict):
                    desc = _first(desc, "text")
                if isinstance(desc, str) and len(desc) > 20:
                    out["description"] = desc

            # Seller trust. `join_time` and the ratings block each appear
            # exactly once on an item page — the "more like this" listings
            # carry no seller profile — so the first hit is this seller's.
            if "seller_join_time" not in out:
                joined = node.get("join_time")
                if isinstance(joined, (int, float)) and joined > 1_000_000_000:
                    out["seller_join_time"] = datetime.fromtimestamp(
                        joined, tz=timezone.utc).replace(tzinfo=None)

            if "seller_rating" not in out and "marketplace_ratings_stats_by_role_v2" in node:
                stats = node["marketplace_ratings_stats_by_role_v2"] or {}
                if isinstance(stats, dict):
                    out["seller_ratings_private"] = bool(
                        stats.get("seller_ratings_are_private"))
                    role = stats.get("seller_stats") or stats.get("seller_buyer_combined")
                    if isinstance(role, dict):
                        avg = role.get("five_star_ratings_average")
                        cnt = role.get("five_star_total_rating_count_by_role")
                        if isinstance(avg, (int, float)):
                            out["seller_rating"] = float(avg)
                        if isinstance(cnt, (int, float)):
                            out["seller_rating_count"] = int(cnt)

            if "posted_at" not in out:
                ts = _first(node, "creation_time", "created_time", "listing_creation_time")
                if isinstance(ts, (int, float)) and ts > 1_000_000_000:
                    out["posted_at"] = datetime.fromtimestamp(
                        ts, tz=timezone.utc).replace(tzinfo=None)

            uri = _deep_get(node, "image", "uri")
            if isinstance(uri, str) and uri not in out["photo_urls"]:
                out["photo_urls"].append(uri)

            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for item in node:
                visit(item)

    visit(payload)

    # The visit above gathers every image on the page, which is wrong for the
    # gallery: an item page also embeds the seller's other items and a
    # "more like this" rail, each with its own photo, so a 6-photo listing came
    # back as 26 (a MacBook, a games console, a toy among a Hilux's photos).
    # The listing's own photos sit in ONE place, the `listing_photos` list of the
    # node whose id is the listing's; when that is present it IS the gallery.
    # If the structure isn't there (Facebook reshapes things) the page-wide
    # collection stands, which is polluted but not empty.
    if fb_id:
        own = _own_photo_urls(payload, fb_id)
        if own:
            out["photo_urls"] = own

    # Normalize the numeric/typed fields that arrive as strings.
    if "odometer_km" in out:
        out["odometer_km"] = _to_int(out["odometer_km"])
    if "year" in out:
        out["year"] = _to_int(out["year"])
    for key in ("transmission", "fuel_type", "condition", "body_style", "drivetrain"):
        if isinstance(out.get(key), str):
            out[key] = out[key].replace("_", " ").title()

    return out
