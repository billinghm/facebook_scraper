"""Slattery Auctions (slatteryauctions.com.au) adapter.

Slattery is a Next.js (App Router) site. Its public vehicle listing pages are
server-rendered, and the lot objects for the first page of results are in the
React Server Component "flight" payload that the HTML carries
(``self.__next_f.push([1,"..."])`` script tags) -- no API call involved. That
payload holds an ``"assets":[...]`` array (the lots), ``"assetsMetadata"``
(page/total counts) and ``"assetFilters"`` (facets: makes, models, body types).

What the server renders
-----------------------
* ``/category-groups/motor-vehicles`` -- all vehicles. Public URL filters that
  the server honours (repeatable): ``makes``, ``models``, ``subCategories``
  (body type: Hatch, Sedan, SUV ...), ``categoryIds``. ``page`` & friends are
  NOT honoured server-side: further pages are fetched by the browser from an
  internal ``/api/`` route (robots-disallowed, not used here). So every URL
  yields at most 18 lots; to reach more we *shard* by filter (body type, then
  make) -- each shard is one polite request, bounded by ``query.max_pages``.
* ``/assets/{id}`` -- the lot page, with colour, damage, driveable, keys, VIN
  etc. in the same kind of payload; ended lots keep their page and show
  ``salePrice`` (see :func:`fetch_sold_lot`).

Only anonymous, publicly served HTML is read. No tokens, no backend calls.
"""
from __future__ import annotations

import json
import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from .base import AuctionLot, AuctionQuery, AuctionSourceError

log = logging.getLogger(__name__)

SOURCE = "slattery"

BASE_URL = "https://slatteryauctions.com.au"
LISTING_PATH = "/category-groups/motor-vehicles"
ASSET_URL = BASE_URL + "/assets/{id}"

# Body types (the site's own ``subCategories`` facet) that are passenger
# vehicles. Utes, vans, ATVs and motorcycles are deliberately left out.
CAR_BODY_TYPES = ("Hatch", "Sedan", "Wagon", "SUV", "Coupe", "Convertible", "People Mover")

# Lot detail pages fetched per fetch() to fill colour/damage/driveable/keys.
# 0 disables. Each is one polite request.
DETAIL_LIMIT = 20

TIMEOUT = 30
DELAY_RANGE = (2.0, 4.0)
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-AU,en;q=0.9",
}

# Excluded even if they slip through the body-type filter.
_NON_CAR_RE = re.compile(
    r"\b(atv|quad|motor ?cycle|motorbike|scooter|trailer|caravan|truck|bus|coach|"
    r"forklift|tractor|mower|side[- ]by[- ]side|ute tray)\b", re.I)

# Taxonomy make -> Slattery spelling (only where they differ).
_MAKE_ALIASES = {
    "mercedes": "Mercedes-Benz", "mercedes benz": "Mercedes-Benz", "benz": "Mercedes-Benz",
    "vw": "Volkswagen", "land rover": "Land Rover", "landrover": "Land Rover",
    "mini": "MINI", "bmw": "BMW", "mg": "MG", "gwm": "GWM", "byd": "BYD",
    "ssangyong": "KGM SsangYong", "kgm": "KGM SsangYong", "hsv": "HSV", "ldv": "LDV",
}

# Yard / suburb keyword -> (suburb, state). Slattery location strings are free
# text and often lack a state; these are its own yards.
_YARDS = (
    ("yennora", "Yennora", "NSW"), ("hexham", "Hexham", "NSW"), ("villawood", "Villawood", "NSW"),
    ("milperra", "Milperra", "NSW"), ("grafton", "South Grafton", "NSW"),
    ("dandenong", "Dandenong South", "VIC"), ("pinkenba", "Pinkenba", "QLD"),
    ("woree", "Woree", "QLD"), ("mackay", "Paget", "QLD"), ("roma", "Roma", "QLD"),
    ("townsville", "Townsville", "QLD"), ("jandakot", "Jandakot", "WA"),
    ("karratha", "Karratha", "WA"), ("perth", "Perth", "WA"), ("fyshwick", "Fyshwick", "ACT"),
    ("invermay", "Invermay", "TAS"), ("pooraka", "Pooraka", "SA"), ("adelaide", "Pooraka", "SA"),
)
_STATES = ("NSW", "VIC", "QLD", "SA", "WA", "TAS", "NT", "ACT")
_STATE_RE = re.compile(r"\b(NSW|VIC|QLD|SA|WA|TAS|NT|ACT)\b", re.I)
_STATE_NAMES = {"new south wales": "NSW", "victoria": "VIC", "queensland": "QLD",
                "south australia": "SA", "western australia": "WA", "tasmania": "TAS",
                "northern territory": "NT", "australian capital territory": "ACT"}


# ---------------------------------------------------------------- normalising

def _squash(s: str | None) -> str:
    """'MX-5' / 'Mx5' / 'mx 5' -> 'mx5'."""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _normalise_make_model(make: str | None, model: str | None) -> tuple[str | None, str | None]:
    """Map taxonomy names to Slattery's spelling ("Mercedes" -> "Mercedes-Benz").

    Models are left as given -- they are matched against the site's own model
    facet (squashed) at fetch time, because Slattery's model spellings are
    free text ("MX-5" vs "MX5")."""
    mk = None
    if make and make.strip():
        key = re.sub(r"[-_]+", " ", make.strip().lower())
        clean = make.strip()
        mk = _MAKE_ALIASES.get(key) or (clean.upper() if len(clean) <= 3 else clean.title())
    md = model.strip() if model and model.strip() else None
    return mk, md


def _state_of(location: str | None) -> str | None:
    if not location:
        return None
    low = location.lower()
    for kw, _sub, st in _YARDS:
        if kw in low:
            return st
    m = _STATE_RE.search(location)
    if m:
        return m.group(1).upper()
    for name, st in _STATE_NAMES.items():
        if name in low:
            return st
    return None


def _location_text(location: str | None, state: str | None) -> str | None:
    if not location:
        return None
    low = location.lower()
    for kw, sub, st in _YARDS:
        if kw in low:
            return f"{sub}, {st}"
    m = _STATE_RE.search(location)
    if m:
        before = location[:m.start()].strip(" ,")
        seg = before.split(",")[-1].strip()
        seg = re.sub(r"^\d[\d\-/]*\s+", "", seg)
        words = seg.split()
        if "," not in before and len(words) > 2:
            words = words[-1:]            # "13/17 Lorna Court Townsville" -> "Townsville"
        sub = " ".join(words).title()
        if sub:
            return f"{sub}, {m.group(1).upper()}"
    return location.strip()


def _naive_utc(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _dollars(v) -> int | None:
    try:
        n = int(round(float(v)))
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _to_int(v) -> int | None:
    try:
        return int(float(str(v).replace(",", "")))
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------- flight parsing

_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')


def _flight_text(html: str) -> str:
    """Concatenate the RSC flight chunks embedded in the page."""
    parts = []
    for m in _PUSH_RE.finditer(html or ""):
        try:
            parts.append(json.loads(m.group(1)))
        except ValueError:
            continue
    return "".join(parts)


def _decode_after(text: str, key: str, start: int = 0):
    """Decode the JSON value following ``"key":`` at/after ``start``.
    Returns (value, index_after_key) or (None, -1)."""
    marker = f'"{key}":'
    i = text.find(marker, start)
    if i < 0:
        return None, -1
    try:
        val, _end = json.JSONDecoder().raw_decode(text, i + len(marker))
    except ValueError:
        return None, i
    return val, i


def parse_listing(html: str) -> dict:
    """Parse one listing page -> {"assets": [...], "meta": {...}, "filters": {...}}.

    Raises AuctionSourceError when the page carries none of the expected
    structures (i.e. the site changed or we were served a block page)."""
    text = _flight_text(html)
    meta, _ = _decode_after(text, "assetsMetadata")
    filters, _ = _decode_after(text, "assetFilters")
    assets: list = []
    pos = 0
    found = False
    while True:
        val, i = _decode_after(text, "assets", pos)
        if i < 0:
            break
        pos = i + 8
        if isinstance(val, list):
            found = True
            if val and isinstance(val[0], dict):
                assets = val
                break
    if not isinstance(meta, dict) and not found:
        raise AuctionSourceError("slattery: listing page has no lot data (page layout changed or blocked)")
    return {"assets": assets, "meta": meta if isinstance(meta, dict) else {},
            "filters": filters if isinstance(filters, dict) else {}}


def parse_asset_page(html: str, asset_id: int | str) -> dict | None:
    """Parse a lot page -> the asset dict (or None if absent)."""
    text = _flight_text(html)
    m = re.search(r'"asset":\{"id":%s[,}]' % re.escape(str(asset_id)), text)
    if not m:
        return None
    try:
        val, _ = json.JSONDecoder().raw_decode(text, text.find("{", m.start() + 8))
    except ValueError:
        return None
    return val if isinstance(val, dict) else None


# -------------------------------------------------------------- lot building

_YEAR_RE = re.compile(r"^\s*((?:19|20)\d{2})\b")


def _has_wovr(*texts) -> str | None:
    for t in texts:
        if not t:
            continue
        m = re.search(r"(statutory write[- ]?off|repairable write[- ]?off|write[- ]?off|wovr)", t, re.I)
        if m:
            return m.group(1).strip().capitalize() if m.group(1).lower() != "wovr" else "WOVR"
    return None


def build_lot(a: dict, *, detail: dict | None = None, now: datetime | None = None) -> AuctionLot | None:
    """One asset dict (listing row, optionally merged with its detail page)
    -> AuctionLot. Returns None when the row is malformed."""
    try:
        aid = a["id"]
        name = (a.get("name") or "").strip()
        if aid is None or not name:
            return None
    except (KeyError, TypeError, AttributeError):
        return None
    d = {**a, **{k: v for k, v in (detail or {}).items() if v is not None}}
    summ = d.get("summaryAttributes") or {}
    det = d.get("detailAttributes") or {}
    cond = d.get("conditionAttributes") or {}

    make, model = (d.get("make") or None), (d.get("model") or None)
    ym = _YEAR_RE.match(name)
    year = _to_int(d.get("manufactureYear")) or (int(ym.group(1)) if ym else None)
    variant = name
    if ym:
        variant = variant[ym.end():]
    for token in (make, model):
        if token:
            variant = re.sub(re.escape(token), "", variant, count=1, flags=re.I)
    variant = re.sub(r"\s+", " ", variant).strip() or None

    loc = d.get("pickupLocation") or d.get("inspectionLocation")
    state = _state_of(loc)

    price, kind = None, None
    sale = _dollars(d.get("salePrice"))
    closes = _naive_utc(d.get("closesAt"))
    nowu = now or datetime.now(timezone.utc).replace(tzinfo=None)
    if sale and closes and closes <= nowu:
        price, kind = sale, "sold"
    elif _dollars(d.get("currentBidAmount")):
        price, kind = _dollars(d["currentBidAmount"]), "current_bid"
    elif _dollars(d.get("listedPrice")):
        price, kind = _dollars(d["listedPrice"]), ("guide" if d.get("saleTypeId") == 3 else "buy_now")
    elif _dollars(d.get("startingBidAmount")):
        price, kind = _dollars(d["startingBidAmount"]), "starting"

    def yes(v):
        if v is None:
            return None
        s = str(v).strip().lower()
        return True if s in ("yes", "true", "y") else False if s in ("no", "false", "n") else None

    damage = cond.get("damage") or None
    description = d.get("description") or None
    imgs = [u for u in (d.get("mediaUrls") or []) if isinstance(u, str) and u.startswith("http")]
    if not imgs:
        imgs = [u for u in (d.get("reportImageUrls") or []) if isinstance(u, str) and u.startswith("http")]

    return AuctionLot(
        source=SOURCE,
        source_id=str(aid),
        url=ASSET_URL.format(id=aid),
        title=name,
        make=make, model=model, variant=variant, year=year,
        odometer_km=_to_int(d.get("odometer") or summ.get("odometer") or det.get("odometer")),
        colour=(det.get("colour") or "").title() or None,
        body_style=det.get("bodytype") or None,
        transmission=summ.get("transmission") or det.get("transmission") or None,
        fuel_type=summ.get("fueltype") or det.get("fueltype") or None,
        location_text=_location_text(loc, state), state=state, lat=None, lng=None,
        price=price, price_kind=kind, auction_end=closes,
        damage=damage, wovr=_has_wovr(name, description, damage),
        driveable=yes(cond.get("driveable")),
        starts=None,
        has_keys=yes(det.get("keys")),
        description=description,
        image_urls=imgs,
        raw=dict(a),
    )


def _is_car(a: dict, lot: AuctionLot) -> bool:
    if _NON_CAR_RE.search(lot.title):
        return False
    return True


def _matches(lot: AuctionLot, query: AuctionQuery, make: str | None, model: str | None) -> bool:
    if make and _squash(lot.make) != _squash(make) and _squash(make) not in _squash(lot.title):
        return False
    if model:
        want = _squash(model)
        have = _squash(lot.model)
        if not (have == want or have.startswith(want) or want in _squash(lot.title)):
            return False
    if query.state and lot.state and lot.state != query.state.upper():
        return False
    if query.state and not lot.state:
        return False
    if query.max_price is not None and lot.price is not None and lot.price > query.max_price:
        return False
    return True


# ------------------------------------------------------------------- HTTP

def _sleep_between() -> None:
    time.sleep(random.uniform(*DELAY_RANGE))


request_count = 0       # HTTP requests this process has made (reported by the sold collector)


def _http_get(url: str) -> str:
    """GET ``url`` -> HTML. Plain requests first, curl_cffi on a 403."""
    global request_count
    request_count += 1
    import requests
    try:
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
        if r.status_code == 403:
            r = _cffi_get(url)
    except requests.RequestException as e:
        raise AuctionSourceError(f"slattery: request failed: {e}") from e
    if r.status_code != 200:
        raise AuctionSourceError(f"slattery: HTTP {r.status_code} for {url}")
    return r.text


def _cffi_get(url: str):
    try:
        from curl_cffi import requests as cr
        return cr.get(url, impersonate="chrome", timeout=TIMEOUT)
    except Exception as e:  # noqa: BLE001
        raise AuctionSourceError(f"slattery: request failed: {e}") from e


def _listing_url(params: list[tuple[str, str]]) -> str:
    return BASE_URL + LISTING_PATH + ("?" + urlencode(params) if params else "")


def _pick_models(filters: dict, model: str) -> list[str]:
    """Site model spellings (from the page's facet) matching ``model``."""
    want = _squash(model)
    out = []
    for f in filters.get("models") or []:
        v = f.get("value") if isinstance(f, dict) else None
        if v and (_squash(v) == want or _squash(v).startswith(want)):
            out.append(v)
    return out


# ------------------------------------------------------------------ fetch

def fetch(query: AuctionQuery) -> list[AuctionLot]:
    make, model = _normalise_make_model(query.make, query.model)
    budget = max(1, query.max_pages)
    base: list[tuple[str, str]] = []
    if make:
        base.append(("makes", make))
    for b in CAR_BODY_TYPES:
        base.append(("subCategories", b))

    queue: list[list[tuple[str, str]]] = [base]
    seen_urls: set[str] = set()
    seen_ids: set[str] = set()
    lots: list[AuctionLot] = []
    requests_made = 0

    while queue and requests_made < budget:
        params = queue.pop(0)
        url = _listing_url(params)
        if url in seen_urls:
            continue
        seen_urls.add(url)
        if requests_made:
            _sleep_between()
        html = _http_get(url)
        requests_made += 1
        page = parse_listing(html)
        total = _to_int(page["meta"].get("totalCount")) or 0
        for a in page["assets"]:
            lot = build_lot(a)
            if lot is None or lot.source_id in seen_ids:
                continue
            seen_ids.add(lot.source_id)
            if not _is_car(a, lot):
                continue
            if _matches(lot, query, make, model):
                lots.append(lot)

        # More lots than one page holds -> shard further (budget permitting).
        if total > len(page["assets"]):
            if make and model and not any(k == "models" for k, _ in params):
                models = _pick_models(page["filters"], model)
                if not models:
                    break                        # this make has no such model
                queue.insert(0, params + [("models", m) for m in models])
            else:
                bodies = [v for k, v in params if k == "subCategories"]
                makes = [v for k, v in params if k == "makes"]
                if len(bodies) > 1:
                    rest = [(k, v) for k, v in params if k != "subCategories"]
                    queue.extend(rest + [("subCategories", b)] for b in bodies)
                elif not makes:
                    fm = [f["value"] for f in page["filters"].get("makes") or []
                          if isinstance(f, dict) and f.get("value")]
                    queue.extend(params + [("makes", m)] for m in fm)

    if DETAIL_LIMIT:
        for lot in lots[:DETAIL_LIMIT]:
            try:
                _sleep_between()
                d = parse_asset_page(_http_get(lot.url), lot.source_id)
            except AuctionSourceError as e:
                log.warning("slattery: detail %s skipped: %s", lot.source_id, e)
                continue
            if d:
                full = build_lot(lot.raw, detail=d)
                if full:
                    lots[lots.index(lot)] = full
    return lots


def fetch_sold_lot(asset_id: int | str) -> AuctionLot | None:
    """Fetch one lot page. For an ended lot with a public ``salePrice`` the
    result carries ``price_kind='sold'``; returns None if the page has no
    asset. Ended-lot pages stay live (and are listed in the public sitemap)."""
    html = _http_get(ASSET_URL.format(id=asset_id))
    d = parse_asset_page(html, asset_id)
    return build_lot(d, detail=None) if d else None


# ------------------------------------------------------------ sold results
#
# An ended lot keeps its public page. ``assetStatusId`` as observed on real
# pages: 14 = sold (``salePrice`` set), 11 = closed after bids with no sale, 9 =
# closed with no bids, 7 = open/live, 12 = draft (no ``closesAt``). Only 14 is
# relied on for a price (``salePrice`` itself is what we trust); the rest steer
# how a no-sale is labelled. No page text separates "passed in" from "withdrawn
# by the vendor", so ``withdrawn`` is never produced.

# Page categories that are cars/utes/4WDs (``categoryCode`` on the asset page).
# Used to filter backfill ids from the sitemap, which lists every kind of lot.
VEHICLE_CATEGORY_CODES = ("motor-vehicles", "prestige-cars")

STATUS_OPEN = 7
STATUS_PASSED_IN = (9, 11)

# Results post late: nothing is judged until a lot has been closed this long.
SOLD_GRACE = timedelta(hours=2)
# A lot still showing "open" this long after its end time is given up on.
OPEN_STUCK_AFTER = timedelta(days=3)


def sale_outcome(asset: dict, now: datetime | None = None,
                 grace: timedelta = SOLD_GRACE) -> tuple[str | None, int | None]:
    """(outcome, sold_price) for a lot page's asset dict.

    ``outcome`` is 'sold', 'passed_in' or 'unknown', or None when the lot is not
    yet final: no end time, ended inside the grace period, or still showing as
    open shortly after its end (soft-close extensions, late result posting)."""
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    closes = _naive_utc(asset.get("closesAt"))
    if closes is None or closes > now - grace:
        return None, None
    sale = _dollars(asset.get("salePrice"))
    if sale:
        return "sold", sale
    status = _to_int(asset.get("assetStatusId"))
    if status == STATUS_OPEN and closes > now - OPEN_STUCK_AFTER:
        return None, None
    if status in STATUS_PASSED_IN:
        return "passed_in", None
    return "unknown", None


def is_vehicle_asset(asset: dict) -> bool:
    """True for a car-like lot page (category check + the same non-car title
    filter the listing adapter uses)."""
    if asset.get("categoryCode") not in VEHICLE_CATEGORY_CODES:
        return False
    return not _NON_CAR_RE.search(asset.get("name") or "")


def fetch_asset(asset_id: int | str) -> dict | None:
    """One lot page -> its raw asset dict (None when the page carries no such
    lot: deleted, or not a lot id). Raises AuctionSourceError on HTTP failure."""
    return parse_asset_page(_http_get(ASSET_URL.format(id=asset_id)), asset_id)


SITEMAP_INDEX_PATH = "/sitemap.xml"
_SITEMAP_ASSET_RE = re.compile(r"<loc>\s*[^<]*?/sitemap-asset/sitemap/(\d+)\.xml\s*</loc>")
_SITEMAP_ID_RE = re.compile(r"<loc>\s*[^<]*?/assets/(\d+)\s*</loc>")


def sitemap_asset_ids(max_files: int | None = None) -> list[int]:
    """Every lot id the public sitemap lists, newest (highest id) first.

    One request for the index plus one per asset sitemap (about 26 files of ~50
    ids), each after the usual polite delay. The sitemap carries no category,
    slug or useful ``lastmod``, so these ids still need a page fetch each to
    tell a car from a pallet of tools."""
    index = _http_get(BASE_URL + SITEMAP_INDEX_PATH)
    files = sorted({int(n) for n in _SITEMAP_ASSET_RE.findall(index)})
    if max_files is not None:
        files = files[:max_files]
    ids: set[int] = set()
    for n in files:
        _sleep_between()
        xml = _http_get(f"{BASE_URL}/sitemap-asset/sitemap/{n}.xml")
        ids.update(int(i) for i in _SITEMAP_ID_RE.findall(xml))
    return sorted(ids, reverse=True)
