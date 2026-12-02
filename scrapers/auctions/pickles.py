"""Pickles (pickles.com.au) auction adapter.

Pickles' site is a SPA over an Azure Cognitive Search index. The public search
endpoint takes a base64-encoded JSON query (header ``x-encode-base64: true``)
with OData ``filter`` / ``orderby`` / ``top`` / ``skip`` / ``count`` / ``facets``
/ ``select``. Cloudflare sits in front, so requests go through ``curl_cffi``
with Chrome impersonation.

Server-side filters (verified live): ``productTypeFilter eq 'Cars'`` (cars
only, no forklifts/boats), ``makeFilter eq '<slug>'``, ``model eq '<Model>'``
(model is case-sensitive, so ``_normalise_make_model`` maps taxonomy spellings
onto Pickles'), ``productLocation/state eq 'QLD'`` and ``price le N``.

Pickles quirks handled here:
  * Auction lots have ``price`` 0 and ``highestBid`` null: no price is known, so
    ``price``/``price_kind`` stay None. Buy-now stock has ``buyNowPrice``.
  * ``productBidEnd`` 2027-06-30T07:00:00Z is a placeholder for buy-now stock.
  * ``wovr`` is the literal "WOVR N/A" for lots that are not write-offs.
  * The index carries no coordinates; ingest falls back to a yard lookup.
"""
from __future__ import annotations

import base64
import json
import random
import re
import time
from datetime import datetime, timezone

from .base import AuctionLot, AuctionQuery, AuctionSourceError

SOURCE = "pickles"

SEARCH_URL = ("https://www.pickles.com.au/api-website/buyer/ms-web-asset-search"
              "/v2/api/product/public/search")
LOT_URL = "https://www.pickles.com.au/used/details/cars/{slug}/{stock}"
PAGE_SIZE = 50
TIMEOUT = 30
DELAY_RANGE = (2.0, 4.0)
PLACEHOLDER_END_PREFIX = "2027-06-30"

# Compact (lowercase alnum) taxonomy spelling -> Pickles model spelling.
_MODEL_ALIASES = {
    "mx5": "MX-5", "mx5miata": "MX-5", "miata": "MX-5", "eunos": "MX-5",
    "rx7": "RX-7", "rx8": "RX-8", "cx5": "CX-5", "cx3": "CX-3", "cx9": "CX-9",
    "cx30": "CX-30", "bt50": "BT-50",
    "gtr": "GT-R", "370z": "370Z", "350z": "350Z", "200sx": "200SX",
    "gt86": "86", "toyota86": "86", "gr86": "GR86",
    # Pickles files every generation under plain "Skyline"; "R33 Skyline" finds nothing.
    "skyline": "Skyline", "r31skyline": "Skyline", "r32skyline": "Skyline",
    "r33skyline": "Skyline", "r34skyline": "Skyline",
}


def _compact(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _normalise_make_model(make: str | None, model: str | None) -> tuple[str | None, str | None]:
    """Taxonomy names -> (makeFilter slug, Pickles model spelling)."""
    make_out = None
    if make and make.strip():
        make_out = re.sub(r"\s+", "-", make.strip().lower())
    model_out = None
    if model and model.strip():
        model_out = _MODEL_ALIASES.get(_compact(model), model.strip())
    return make_out, model_out


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def build_filter(query: AuctionQuery) -> str:
    make, model = _normalise_make_model(query.make, query.model)
    parts = ["productTypeFilter eq 'Cars'"]
    if make:
        parts.append(f"makeFilter eq {_quote(make)}")
    if model:
        parts.append(f"model eq {_quote(model)}")
    if query.state:
        parts.append(f"productLocation/state eq {_quote(query.state.upper())}")
    if query.max_price is not None:
        # Auction lots carry price 0 (unknown), so "le" keeps them in.
        parts.append(f"price le {int(query.max_price)}")
    return " and ".join(parts)


def build_body(query: AuctionQuery, skip: int = 0, top: int = PAGE_SIZE) -> dict:
    payload = {
        "filter": build_filter(query),
        "orderby": "productBidEnd asc",
        "top": top,
        "skip": skip,
        "count": True,
    }
    encoded = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    return {"data": encoded}


# ---------------------------------------------------------------- parsing

def _int(value) -> int | None:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _parse_end(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    if value.startswith(PLACEHOLDER_END_PREFIX):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _lot_url(doc: dict, stock: str) -> str:
    bits = [str(doc.get("year") or ""), doc.get("make") or "", doc.get("model") or ""]
    slug = _slug(" ".join(b for b in bits if b)) or "vehicle"
    return LOT_URL.format(slug=slug, stock=stock)


def _price(doc: dict) -> tuple[float | None, str | None]:
    buy_now = _int(doc.get("buyNowPrice"))
    if buy_now and buy_now > 0:
        return float(buy_now), "buy_now"
    bid = _int(doc.get("highestBid"))
    if bid and bid > 0:
        return float(bid), "current_bid"
    fixed = _int(doc.get("price"))
    if fixed and fixed > 0 and doc.get("buyMethod") == "Buy Now":
        return float(fixed), "buy_now"
    return None, None


def parse_lot(doc: dict) -> AuctionLot | None:
    """One search document -> AuctionLot, or None when malformed/not a car."""
    if not isinstance(doc, dict):
        return None
    stock = doc.get("stockNumber") or doc.get("id")
    if not stock:
        return None
    stock = str(stock)
    make, model = doc.get("make"), doc.get("model")
    year = _int(doc.get("year"))
    if not (make or model or doc.get("title")):
        return None
    title = " ".join(str(p) for p in (year, doc.get("title") or f"{make or ''} {model or ''}".strip()) if p)

    loc = doc.get("productLocation") or {}
    suburb = loc.get("suburb") or loc.get("city")
    state = (loc.get("state") or loc.get("stateFilter") or "").upper() or None
    location_text = ", ".join(p for p in (suburb, state) if p) or None

    price, kind = _price(doc)
    end = None if doc.get("buyMethod") == "Buy Now" else _parse_end(doc.get("productBidEnd"))

    odo = _int(doc.get("kilometres"))
    if odo is None and "km" in str(doc.get("odometerUnit") or "").lower():
        odo = _int(doc.get("odometer"))

    incidents = doc.get("incidentType")
    damage = ", ".join(str(i) for i in incidents) if isinstance(incidents, list) and incidents else None
    wovr = doc.get("wovr")
    if not wovr or str(wovr).strip().lower() in ("wovr n/a", "none", "n/a"):
        wovr = None

    images = sorted((i for i in doc.get("images") or [] if isinstance(i, dict) and i.get("cdnUrl")),
                    key=lambda i: i.get("sequence") if isinstance(i.get("sequence"), int) else 10**6)
    image_urls = [i["cdnUrl"] for i in images]

    badge = " ".join(str(p) for p in (doc.get("badge"), doc.get("series")) if p) or None

    return AuctionLot(
        source=SOURCE,
        source_id=stock,
        url=_lot_url(doc, stock),
        title=title or stock,
        make=make,
        model=model,
        variant=badge,
        year=year,
        odometer_km=odo,
        colour=doc.get("colour"),
        body_style=doc.get("body"),
        transmission=doc.get("transmission"),
        fuel_type=doc.get("fuelType"),
        location_text=location_text,
        state=state,
        price=price,
        price_kind=kind,
        auction_end=end,
        damage=damage,
        wovr=wovr,
        driveable=doc.get("driveable") if isinstance(doc.get("driveable"), bool) else None,
        starts=doc.get("engineStarts") if isinstance(doc.get("engineStarts"), bool) else None,
        has_keys=doc.get("keys") if isinstance(doc.get("keys"), bool) else None,
        description=doc.get("description"),
        image_urls=image_urls,
        raw=doc,
    )


def parse_response(payload: dict) -> tuple[list[AuctionLot], int | None]:
    """Search response -> (lots, total count). Malformed lots are skipped."""
    if not isinstance(payload, dict) or "error" in payload or not isinstance(payload.get("value"), list):
        raise AuctionSourceError(f"pickles: unexpected search response: {str(payload)[:200]}")
    lots = []
    for doc in payload["value"]:
        try:
            lot = parse_lot(doc)
        except Exception:  # one bad lot must not sink the batch
            lot = None
        if lot is not None:
            lots.append(lot)
    return lots, _int(payload.get("@odata.count"))


# ------------------------------------------------------------------- HTTP

def _new_session():
    from curl_cffi import requests  # imported lazily so parsing tests need no curl_cffi
    return requests.Session(impersonate="chrome")


def fetch(query: AuctionQuery, session=None) -> list[AuctionLot]:
    session = session or _new_session()
    lots: list[AuctionLot] = []
    seen: set[str] = set()
    for page in range(max(1, query.max_pages)):
        if page:
            time.sleep(random.uniform(*DELAY_RANGE))
        try:
            resp = session.post(
                SEARCH_URL,
                headers={"x-encode-base64": "true", "content-type": "application/json",
                         "accept": "application/json"},
                data=json.dumps(build_body(query, skip=page * PAGE_SIZE)),
                timeout=TIMEOUT,
            )
        except Exception as exc:
            raise AuctionSourceError(f"pickles: request failed: {exc}") from exc
        if resp.status_code != 200:
            raise AuctionSourceError(f"pickles: HTTP {resp.status_code}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise AuctionSourceError("pickles: response was not JSON (blocked?)") from exc
        batch, total = parse_response(payload)
        raw_count = len(payload["value"])
        for lot in batch:
            if lot.source_id not in seen:
                seen.add(lot.source_id)
                lots.append(lot)
        if raw_count < PAGE_SIZE or (total is not None and (page + 1) * PAGE_SIZE >= total):
            break
    return lots
