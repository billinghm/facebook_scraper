"""Manheim Australia (manheim.com.au) auction adapter.

Server-rendered HTML, no bot protection. Flow per fetch:

  1. GET the event index (``/damaged-vehicles/auction-catalogue``) and read the
     current events (codes like ``REP054`` change every week, so they are
     discovered each time, never hard-coded).
  2. For each car event, GET ``/damaged-vehicles/auctions/{EVENT}/page{N}/P
     ?franchiseID={FR}&rowsPerPage=100`` until a page has no ``rel="next"`` link.

Manheim's server-side make filter doesn't work, so make / model / state /
max_price are applied client-side from each card. Every event is therefore read
to the end whatever ``query.max_pages`` says: stopping at 3 pages hid half the
Queensland lots once sales grew to 600-800 (Dec 2026; the site gives at most 100
a page). Every query needs the same pages, so a run reads each of them once.

Now and then the site serves a page without its sales or lots. A page that
should have some is asked for again before it is believed.

The non-damaged catalogue (``/passenger-vehicles/...``: dealer simulcast,
fleet, government and BidNow sales) uses the identical card markup and is
fetched too (see ``DEFAULT_SECTIONS``): the owner wants clean auction cars in
the fixer report and every Skyline/MX-5 at auction, not only salvage. Those
lots usually carry no price. Lots show no coordinates; ingest has a yard
lookup fallback.

Quirks: every lot in an event ends together (the event "End Date"); prices are
"Starting Bid $0" until someone bids, which is treated as "no price".
"""
from __future__ import annotations

import html
import logging
import random
import re
import os
import time
from datetime import datetime, timedelta
from urllib.parse import urljoin

from .base import AuctionLot, AuctionQuery, AuctionSourceError

# The app's logger by name: adapters import nothing from the app itself.
logger = logging.getLogger("facebook_scraper")

SOURCE = "manheim"

BASE = "https://www.manheim.com.au"
# Catalogues fetched: damaged (salvage) and passenger (clean dealer, fleet and
# government stock). Both, so non-salvage cars reach the fixer report's auction
# section and the Skyline/MX-5 watch. FB_MANHEIM_SECTIONS overrides (comma list).
DEFAULT_SECTIONS = ("damaged-vehicles", "passenger-vehicles")


def sections_from_env() -> tuple[str, ...]:
    raw = os.environ.get("FB_MANHEIM_SECTIONS", "")
    picked = tuple(s.strip() for s in raw.split(",") if s.strip())
    return picked or DEFAULT_SECTIONS


SECTIONS = DEFAULT_SECTIONS               # kept for callers/tests that read it
ROWS_PER_PAGE = 100                       # the most the site gives
MAX_PAGES = 30                            # per event: a ceiling, never the normal stop
TRIES = 3
REUSE_S = 30 * 60                         # how long one run's pages serve its other queries
TIMEOUT = 60
DELAY_RANGE = (2.0, 4.0)
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-AU,en;q=0.9",
}

_STATE_CODES = {
    "queensland": "QLD", "new south wales": "NSW", "victoria": "VIC",
    "south australia": "SA", "western australia": "WA", "tasmania": "TAS",
    "northern territory": "NT", "australian capital territory": "ACT",
}
_TZ_OFFSETS = {  # hours east of UTC
    "AEDT": 11, "AEST": 10, "ACDT": 10.5, "ACST": 9.5, "AWST": 8,
}
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_SKIP_EVENT = re.compile(r"bike|motorc|motocy|caravan|marine|boat", re.I)
_MAKES = sorted([
    "Alfa Romeo", "Aston Martin", "Audi", "Austin", "Bentley", "BMW", "BYD", "Chery", "Chevrolet",
    "Chrysler", "Citroen", "Cupra", "Daihatsu", "Datsun", "Dodge", "Ferrari", "Fiat", "Ford",
    "Foton", "Genesis", "Great Wall", "GWM", "Haval", "Holden", "Honda", "Hummer", "Hyundai",
    "Infiniti", "Isuzu", "Iveco", "Jaguar", "Jeep", "Kia", "Lamborghini", "Land Rover", "LDV",
    "Lexus", "Maserati", "Mazda", "McLaren", "Mercedes-Benz", "Mercedes-AMG", "MG", "Mini",
    "Mitsubishi", "Nissan", "Peugeot", "Polestar", "Porsche", "Proton", "Ram", "Renault",
    "Rolls-Royce", "Rover", "Saab", "Skoda", "Smart", "SsangYong", "Subaru", "Suzuki", "Tesla",
    "Toyota", "Triumph", "Volkswagen", "Volvo", "Yamaha",
], key=len, reverse=True)

# Compact (lowercase alnum) taxonomy spelling -> Manheim title spelling.
_MAKE_ALIASES = {"vw": "Volkswagen", "mercedes": "Mercedes-Benz", "merc": "Mercedes-Benz",
                 "landrover": "Land Rover", "alfa": "Alfa Romeo"}
_MODEL_ALIASES = {"mx5": "MX-5", "miata": "MX-5", "rx7": "RX-7", "rx8": "RX-8",
                  "gtr": "GT-R", "gt86": "86", "toyota86": "86"}


def _compact(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _normalise_make_model(make: str | None, model: str | None) -> tuple[str | None, str | None]:
    """Taxonomy names -> Manheim's title spellings (for display and matching)."""
    make_out = None
    if make and make.strip():
        key = _compact(make)
        make_out = _MAKE_ALIASES.get(key) or next(
            (m for m in _MAKES if _compact(m) == key), make.strip())
    model_out = None
    if model and model.strip():
        model_out = _MODEL_ALIASES.get(_compact(model), model.strip())
    return make_out, model_out


# ---------------------------------------------------------------- parsing

def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def parse_events(index_html: str, section: str = "damaged-vehicles") -> list[dict]:
    """Event index page -> [{code, franchise, name, count, state, url_path}]."""
    events, seen = [], set()
    pattern = re.compile(
        r'<a class="name" href="(/%s/auctions/([^/"?]+)/page1\?franchiseID=([^"&]+))">(.*?)</a>'
        % re.escape(section), re.S)
    for m in pattern.finditer(index_html):
        code = m.group(2)
        if code in seen:
            continue
        seen.add(code)
        body = m.group(4)
        count_m = re.search(r'<span class="number">\((\d+)\)</span>', body)
        state_m = re.search(r'<span class="state">\(([A-Z]{2,3})\)</span>', body)
        name = _text(re.sub(r'<span class="(?:city|state|type)[^>]*>.*?</span>', " ", body, flags=re.S))
        name = re.sub(r"\(\d+\)\s*$", "", name).strip()
        events.append({
            "code": code, "franchise": html.unescape(m.group(3)), "name": name,
            "count": int(count_m.group(1)) if count_m else None,
            "state": state_m.group(1) if state_m else None,
            "section": section,
        })
    return events


def _event_end(page_html: str) -> datetime | None:
    """The page's event "End Date" (or simulcast date + start time) as naive UTC."""
    def block(cls):
        m = re.search(r'<div class="%s col-xs-6">.*?<div class="value">(.*?)</div>' % cls,
                      page_html, re.S)
        return _text(m.group(1)) if m else ""
    end, start = block("endDate"), block("startDate")
    dm = re.search(r"(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{4})", end)
    if not dm or dm.group(2).lower() not in _MONTHS:
        return None
    tm = re.search(r"(\d{1,2}):(\d{2})\s*([ap]m)\s*([A-Z]{4})?", end + " " + start, re.I)
    hour, minute, tz = 0, 0, "AEST"
    if tm:
        hour, minute = int(tm.group(1)) % 12, int(tm.group(2))
        if tm.group(3).lower() == "pm":
            hour += 12
        tz = (tm.group(4) or "AEST").upper()
    if tz not in _TZ_OFFSETS:
        return None
    try:
        local = datetime(int(dm.group(3)), _MONTHS[dm.group(2).lower()], int(dm.group(1)), hour, minute)
    except ValueError:
        return None
    return local - timedelta(hours=_TZ_OFFSETS[tz])


def has_next_page(page_html: str) -> bool:
    return bool(re.search(r'<link[^>]+rel="next"', page_html, re.I))


def _split_title(title: str) -> tuple[int | None, str | None, str | None, str | None]:
    """'2012 Nissan Tiida C11 ST Sedan' -> (2012, 'Nissan', 'Tiida', 'C11 ST Sedan')."""
    m = re.match(r"\s*((?:19|20)\d{2})\s+(.*)$", title)
    year = int(m.group(1)) if m else None
    rest = m.group(2) if m else title
    make = next((mk for mk in _MAKES if rest.lower().startswith(mk.lower() + " ")
                 or rest.lower() == mk.lower()), None)
    if make:
        rest = rest[len(make):].strip()
    else:
        parts = rest.split(None, 1)
        make, rest = (parts[0], parts[1] if len(parts) > 1 else "") if parts else (None, "")
    tokens = rest.split()
    model = tokens[0] if tokens else None
    variant = " ".join(tokens[1:]) or None
    return year, make, model, variant


def _model_matches(title: str, make: str | None, model: str) -> bool:
    """True when a title's tokens after the year start with ``model`` (token-bounded,
    punctuation-insensitive: MX5 == MX-5 == Mx-5, but 3 != 323). Also accepts the
    make fused to the model, as in 'Mazda Mazda3'."""
    tokens = re.sub(r"^\s*(?:19|20)\d{2}\s+", "", title).split()
    wanted = {_compact(model)}
    if make:
        wanted.add(_compact(make) + _compact(model))
    start = len(make.split()) if make else 0   # skip the make tokens
    acc = ""
    for tok in tokens[start:start + 4]:        # growing token concatenations
        acc += _compact(tok)
        if acc in wanted:
            return True
    return False


def _money(text: str) -> float | None:
    m = re.search(r"\$\s*([\d,]+(?:\.\d+)?)", text or "")
    if not m:
        return None
    try:
        return float(round(float(m.group(1).replace(",", ""))))
    except ValueError:
        return None


def _field(chunk: str, cls: str) -> str | None:
    m = re.search(r'<div class="%s col-xs-6">\s*<div class="heading[^"]*">[^<]*</div>\s*'
                  r'<div class="value">(.*?)</div>' % re.escape(cls), chunk, re.S)
    if not m:
        return None
    value = _text(m.group(1))
    return value or None


def _location(text: str | None) -> tuple[str | None, str | None]:
    """'Altona North, Melbourne, Victoria' -> ('Altona North, VIC', 'VIC')."""
    if not text:
        return None, None
    parts = [p.strip() for p in text.split(",") if p.strip()]
    if not parts:
        return None, None
    state = _STATE_CODES.get(parts[-1].lower()) if len(parts) > 1 else None
    if state is None and parts[-1].upper() in _STATE_CODES.values():
        state = parts[-1].upper()
    suburb = parts[0]
    return (f"{suburb}, {state}" if state else suburb), state


def parse_lot(chunk: str, section: str, event: dict | None, end: datetime | None) -> AuctionLot | None:
    """One ``<li class="vehicle-item">`` chunk -> AuctionLot, or None if malformed."""
    id_m = re.search(r'value="0*(\d+)\|([^|"]+)\|[A-Z]"', chunk)
    title_m = re.search(r'<h2 class="heading vehicle">(.*?)</h2>', chunk, re.S)
    href_m = re.search(r'href="(/%s/(\d+)/[^"?]*)' % re.escape(section), chunk)
    if not title_m:
        return None
    title = _text(title_m.group(1))
    stock = _field(chunk, "stock") or (id_m.group(1) if id_m else None) or (
        href_m.group(2).lstrip("0") if href_m else None)
    if not title or not stock:
        return None
    stock = stock.lstrip("0") or stock
    view = re.search(r'href="(/%s/0*%s/[^"]*)"' % (re.escape(section), re.escape(stock)), chunk)
    path = view.group(1).split("?")[0] if view else f"/{section}/{stock}"
    url = urljoin(BASE, html.unescape(path))

    loc_m = re.search(r"Item Location:\s*(.*?)\s*</span>", chunk, re.S)
    location_text, state = _location(_text(loc_m.group(1)) if loc_m else None)

    status_m = re.search(r"class=current-status>([^<]*)<", chunk)
    status = (status_m.group(1).strip().lower() if status_m else "")
    price_m = re.search(r"class=price>([^<]*)<", chunk)
    price = _money(price_m.group(1)) if price_m else None
    if price is not None and price <= 0:
        price = None
    kind = None
    if price is not None:
        kind = "current_bid" if "current" in status or "high" in status else (
            "starting" if "start" in status else "current_bid")

    year, make, model, variant = _split_title(title)
    odo_text = _field(chunk, "odometer") or ""
    odo_m = re.search(r"([\d,]+)\s*km", odo_text, re.I)
    images = []
    for src in re.findall(r'<div class="item"><img src="([^"]+)"', chunk):
        src = html.unescape(src)
        if src not in images:
            images.append(src)
    wovr = _field(chunk, "WOVR")
    if wovr and re.match(r"no wovr", wovr, re.I):
        wovr = None   # "No WOVR Record": not a write-off

    raw = {
        "event": event, "stock": stock, "title": title, "location": loc_m and _text(loc_m.group(1)),
        "status": status, "price_text": price_m.group(1).strip() if price_m else None,
        "odometer": odo_text, "engine": _field(chunk, "engine"), "seller": _field(chunk, "seller"),
        "wovr": _field(chunk, "WOVR"), "html": chunk[:20000],
    }
    return AuctionLot(
        source=SOURCE, source_id=stock, url=url, title=title,
        make=make, model=model, variant=variant, year=year,
        odometer_km=int(odo_m.group(1).replace(",", "")) if odo_m else None,
        colour=_field(chunk, "colour"), body_style=_field(chunk, "bodydesc"),
        transmission=_field(chunk, "transmission"), fuel_type=_field(chunk, "fuel"),
        location_text=location_text, state=state,
        price=price, price_kind=kind, auction_end=end,
        wovr=wovr, image_urls=images, raw=raw,
    )


def parse_lots_page(page_html: str, section: str = "damaged-vehicles",
                    event: dict | None = None) -> list[AuctionLot]:
    """A lots page -> AuctionLots (malformed cards skipped)."""
    end = _event_end(page_html)
    chunks = re.split(r'(?=<li class="vehicle-item)', page_html)[1:]
    lots = []
    for i, chunk in enumerate(chunks):
        if i == len(chunks) - 1:
            chunk = re.split(r"<script|</ul>", chunk, maxsplit=1)[0]
        try:
            lot = parse_lot(chunk, section, event, end)
        except Exception:
            lot = None
        if lot is not None:
            lots.append(lot)
    return lots


def matches_query(lot: AuctionLot, query: AuctionQuery) -> bool:
    make, model = _normalise_make_model(query.make, query.model)
    if make and _compact(lot.make) != _compact(make):
        return False
    if model and not _model_matches(lot.title, lot.make, model):
        return False
    if query.state and lot.state and lot.state != query.state.upper():
        return False
    if query.state and not lot.state:
        return False
    if query.max_price is not None and lot.price is not None and lot.price > query.max_price:
        return False
    return True


# ------------------------------------------------------------------- HTTP

def _new_session():
    import requests
    s = requests.Session()
    s.headers.update(HEADERS)
    return s


def _get(session, url: str) -> str:
    try:
        resp = session.get(url, timeout=TIMEOUT)
    except Exception as exc:
        raise AuctionSourceError(f"manheim: request failed: {exc}") from exc
    if resp.status_code != 200:
        raise AuctionSourceError(f"manheim: HTTP {resp.status_code} for {url}")
    return resp.text


class _Site:
    """The catalogue as read so far in this run."""

    def __init__(self, session):
        self.session, self.at, self.pages, self.asked = session, time.monotonic(), {}, False

    def page(self, url: str, parse, wanted: bool):
        """parse(page html), read once. ``wanted``: an empty result is asked for again."""
        if url in self.pages:
            return self.pages[url]
        for attempt in range(TRIES):
            if self.asked:
                time.sleep(random.uniform(*DELAY_RANGE))
            self.asked = True
            page_html = _get(self.session, url)
            got = parse(page_html)
            if got[0] or not wanted:
                self.pages[url] = got
                return got
            title = re.search(r"<title>(.*?)</title>", page_html, re.S)
            logger.info("manheim: nothing on %s (try %d, %d characters, %r)", url, attempt + 1,
                        len(page_html), _text(title.group(1))[:60] if title else "")
        return got


_site: _Site | None = None


def _shared_site() -> _Site:
    global _site
    if _site is None or time.monotonic() - _site.at > REUSE_S:
        _site = _Site(_new_session())
    return _site


def fetch(query: AuctionQuery, session=None, sections: tuple[str, ...] | None = None) -> list[AuctionLot]:
    site = _Site(session) if session else _shared_site()
    lots: list[AuctionLot] = []
    seen: set[str] = set()

    # Each catalogue on its own: a broken or moved passenger catalogue must not
    # cost the damaged lots (or vice versa). The fetch fails only when EVERY
    # section failed, so ingest still never expires lots on a dead site.
    errors: list[AuctionSourceError] = []
    picked = sections or sections_from_env()
    for section in picked:
        try:
            _fetch_section(site, section, query, lots, seen)
        except AuctionSourceError as exc:
            errors.append(exc)
            logger.warning("manheim: %s section failed: %s", section, exc)
    if errors and len(errors) == len(picked):
        raise errors[0]
    return lots


def _fetch_section(site: _Site, section: str, query: AuctionQuery, lots: list[AuctionLot],
                   seen: set[str]) -> None:
    """Every matching lot of one catalogue, appended to ``lots``. Raises
    AuctionSourceError when the catalogue can't be read."""
    events, _ = site.page(f"{BASE}/{section}/auction-catalogue",
                          lambda page: (parse_events(page, section), None), wanted=True)
    if not events:
        raise AuctionSourceError(f"manheim: no events found in {section} catalogue (layout changed?)")
    for event in events:
        if _SKIP_EVENT.search(event["name"]) or re.match(r"BIKE", event["code"], re.I):
            continue
        if event["count"] == 0:
            continue
        if query.state and event["state"] and event["state"] != query.state.upper():
            continue
        read = 0

        def parse(page_html, event=event):
            found = parse_lots_page(page_html, section, event)
            if not found and 'class="vehicle-item' in page_html:
                raise AuctionSourceError("manheim: lot cards present but none parsed (layout changed?)")
            return found, has_next_page(page_html)

        for page in range(1, MAX_PAGES + 1):
            url = (f"{BASE}/{section}/auctions/{event['code']}/page{page}/P"
                   f"?franchiseID={event['franchise']}&rowsPerPage={ROWS_PER_PAGE}")
            page_lots, more = site.page(url, parse, wanted=read < (event["count"] or 0))
            read += len(page_lots)
            for lot in page_lots:
                if lot.source_id in seen or not matches_query(lot, query):
                    continue
                seen.add(lot.source_id)
                lots.append(lot)
            if not more:
                break
        if read < 0.9 * (event["count"] or 0):
            logger.warning("manheim: read %d of the %d lots in %s", read, event["count"], event["code"])
