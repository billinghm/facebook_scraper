"""Grays (grays.com) adapter -- read from the RENDERED public page.

Grays' category pages are a Next.js app whose served HTML carries no lots; the
visitor's browser renders them. So this adapter does what a visitor does: it
opens the public Motor Vehicles category in one headless Chromium, waits for the
lots to render, and reads them from the **DOM**. It never calls Grays' search
backend, never reads keys/tokens out of the page's JS, and never replays the
page's network requests. No login, no CAPTCHA solving, no stealth plugins -- if a
bot wall appears it raises ``AuctionSourceError``.

Pages used (all public, none robots-disallowed -- robots.txt is checked at
run time, and disallows only ``/Services/*``, ``/Mobile/*``, ``/login.aspx``,
``/cartsummary.aspx``, ``/?q=?/*`` and a few others):

* ``/search/automotive-trucks-and-marine/motor-vehiclesmotor-cycles/motor-vehicles``
  -- the cars category (motorcycles are a sibling category, not included).
  Plain-URL filters a visitor could type, all honoured by the page:
  ``ObjectState=QLD``, ``Make=Mazda``, ``ObjectPrice=:6000`` (min:max). The
  Model facet's value spelling varies, so the model is matched client-side.
  40 lots render per "page"; the page's own *Load More* button (clicked like a
  visitor would) reveals the next 40, up to ``query.max_pages``.
* ``/lot/<lot-code>/...`` -- the lot page, for colour, keys, whether the engine
  turns over, and the seller's description (first ``DETAIL_LIMIT`` matches).

Cards from other sellers listed on Grays (Slattery's, whose ids are
``Slattery_LOT_...`` and whose links are redirects) are skipped: the Slattery
adapter owns those, and ingesting both would duplicate every lot.

Countdowns: the card shows ``<time datetime="P0Y0M0DT6H58M6S">`` -- a duration
*remaining*, relative to when the page was read, so ``auction_end`` is
read-time (UTC) plus that duration. No AEST/AEDT conversion is involved.
"""
from __future__ import annotations

import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urlencode, urljoin, urlparse

from .base import AuctionLot, AuctionQuery, AuctionSourceError

log = logging.getLogger(__name__)

SOURCE = "grays"

BASE_URL = "https://www.grays.com"
LISTING_PATH = "/search/automotive-trucks-and-marine/motor-vehiclesmotor-cycles/motor-vehicles"
ROBOTS_URL = BASE_URL + "/robots.txt"

PAGE_SIZE = 40            # lots per "Load More" step
DETAIL_LIMIT = 10         # lot pages opened per fetch() for colour/keys/description. 0 disables.
DELAY_RANGE = (3.0, 5.0)  # seconds between page loads
NAV_TIMEOUT_MS = 45_000
RENDER_TIMEOUT_MS = 20_000
USER_AGENT = None         # None: Chromium's own default; no spoofing

_STATES = ("NSW", "VIC", "QLD", "SA", "WA", "TAS", "NT", "ACT")
_STATE_RE = re.compile(r"\b(NSW|VIC|QLD|SA|WA|TAS|NT|ACT)\b\s*$", re.I)

# Taxonomy make -> Grays spelling (only where they differ from Title Case).
_MAKE_ALIASES = {
    "mercedes": "Mercedes-Benz", "mercedes benz": "Mercedes-Benz", "benz": "Mercedes-Benz",
    "vw": "Volkswagen", "land rover": "Land Rover", "landrover": "Land Rover",
    "alfa romeo": "Alfa Romeo", "mini": "Mini", "bmw": "BMW", "mg": "MG", "gwm": "GWM",
    "byd": "BYD", "hsv": "HSV", "ldv": "LDV", "ssangyong": "SsangYong",
}

# Multi-word makes as they appear in titles, so "2016 Land Rover Discovery" splits right.
_MULTIWORD_MAKES = ("Land Rover", "Alfa Romeo", "Great Wall", "Aston Martin", "Rolls Royce",
                    "Rolls-Royce", "Mercedes Benz", "Mercedes-Benz", "Range Rover", "Lynk & Co",
                    "KGM SsangYong", "Mini Cooper")

# Anything that is not a passenger car, wherever it sits in the title.
_NON_CAR_RE = re.compile(
    r"\b(motor ?home|motorhome|camper(?:van)?|caravan|trailer|truck|bus|coach|prime mover|"
    r"motor ?cycle|motorbike|scooter|quad|atv|forklift|tractor|mower|jet ?ski|boat|"
    r"tipper|cab chassis|excavator|loader)\b", re.I)

_WOVR_RE = re.compile(
    r"\b((?:statutory|repairable)\s+write[- ]?off|write[- ]?off|wovr)\b", re.I)
def _wovr_of(text: str | None) -> str | None:
    """The most specific write-off wording in ``text`` ('Repairable write-off'
    beats a bare 'WOVR'), as written."""
    found = [m.group(1) for m in _WOVR_RE.finditer(text or "")]
    if not found:
        return None
    return max(found, key=len)


_DAMAGE_RE = re.compile(
    r"\b(hail(?: damage[d]?)?|flood(?:ed)?(?: damage[d]?)?|fire(?: damage[d]?)?|"
    r"accident damage[d]?|collision damage[d]?|front impact|rear impact|side impact|"
    r"damaged|rolled|rollover)\b", re.I)

_BOT_MARKERS = ("captcha", "access denied", "pardon our interruption", "just a moment",
                "unusual traffic", "verify you are human", "_incapsula_", "request blocked",
                "are you a robot", "px-captcha")


# ---------------------------------------------------------------- normalising

def _squash(s: str | None) -> str:
    """'MX-5' / 'Mx5' / 'mx 5' -> 'mx5'."""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _normalise_make_model(make: str | None, model: str | None) -> tuple[str | None, str | None]:
    """Map taxonomy names to Grays' spelling ("Mercedes" -> "Mercedes-Benz",
    "mazda" -> "Mazda"). The model is returned trimmed but otherwise as given:
    Grays' model spellings are free text ("MX-5" / "MX5"), so models are matched
    squashed against the lot title rather than sent as a URL filter."""
    mk = None
    if make and make.strip():
        key = re.sub(r"[-_]+", " ", make.strip().lower())
        clean = make.strip()
        mk = _MAKE_ALIASES.get(key) or (clean.upper() if len(clean) <= 3 else clean.title())
    md = model.strip() if model and model.strip() else None
    return mk, md


def _price_of(text: str | None) -> int | None:
    m = re.search(r"\$\s*([\d,]+)", text or "")
    return int(m.group(1).replace(",", "")) if m else None


def _price_kind(label: str | None) -> str | None:
    low = (label or "").lower()
    if "buy now" in low or "buy it now" in low or "fixed price" in low:
        return "buy_now"
    if any(w in low for w in ("sold", "winning", "final price", "hammer")):
        return "sold"
    if any(w in low for w in ("starting", "opening", "reserve")):
        return "starting"
    if any(w in low for w in ("guide", "estimate")):
        return "guide"
    if "bid" in low:
        return "current_bid"
    return None


_DURATION_RE = re.compile(
    r"^P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def _end_from_duration(value: str | None, now: datetime) -> datetime | None:
    """``P0Y0M0DT6H58M6S`` (time remaining) -> naive UTC end = now + remaining."""
    m = _DURATION_RE.match((value or "").strip())
    if not m or not any(m.groups()):
        return None
    y, mo, d, h, mi, s = (int(g or 0) for g in m.groups())
    delta = timedelta(days=y * 365 + mo * 30 + d, hours=h, minutes=mi, seconds=s)
    return (now + delta).replace(microsecond=0)


def _state_from(location: str | None) -> str | None:
    m = _STATE_RE.search(location or "")
    return m.group(1).upper() if m else None


def _split_title(title: str) -> tuple[int | None, str | None, str | None, str | None]:
    """'2016 Land Rover Discovery Sport SE Diesel' -> (2016, 'Land Rover', 'Discovery', 'Sport SE')."""
    m = re.match(r"^\s*((?:19|20)\d\d)\s+(.*)$", title)
    if not m:
        return None, None, None, None
    year, rest = int(m.group(1)), m.group(2).strip()
    make = None
    for mw in _MULTIWORD_MAKES:
        if rest.lower().startswith(mw.lower() + " ") or rest.lower() == mw.lower():
            make, rest = rest[:len(mw)], rest[len(mw):].strip()
            break
    if make is None:
        parts = rest.split(None, 1)
        make = parts[0] if parts else None
        rest = parts[1] if len(parts) > 1 else ""
    parts = rest.split(None, 1)
    model = parts[0] if parts else None
    variant = parts[1].strip() if len(parts) > 1 else None
    if variant:
        variant = re.sub(r"\s+(Petrol|Diesel|Electric|Hybrid|LPG)\s*$", "", variant, flags=re.I).strip() or None
    return year, make, model, variant


def _is_car(title: str) -> bool:
    return not _NON_CAR_RE.search(title or "")


def _matches(lot: AuctionLot, make: str | None, model: str | None,
             state: str | None, max_price: int | None) -> bool:
    if state and (lot.state or "").upper() != state.upper():
        return False
    if max_price is not None and lot.price is not None and lot.price > max_price:
        return False
    if make and _squash(make) != _squash(lot.make):
        # The title's make may be mis-split (multi-word); fall back to a prefix test.
        if not _squash(re.sub(r"^\s*\d{4}\s+", "", lot.title)).startswith(_squash(make)):
            return False
    if model:
        qm = _squash(model)
        rest = _squash(re.sub(r"^\s*\d{4}\s+", "", lot.title))
        if make:
            rest = rest[len(_squash(make)):] if rest.startswith(_squash(make)) else rest
        if len(qm) <= 2:
            # '3' / '6' / '2' would match any digit; require it to be the model itself.
            if _squash(lot.model) != qm:
                return False
        elif qm not in rest:
            return False
    return True


# ------------------------------------------------------------------ mini DOM

_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
         "param", "source", "track", "wbr"}


class _Node:
    __slots__ = ("tag", "attrs", "children", "parent", "skip")

    def __init__(self, tag, attrs=None, parent=None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list = []
        self.parent = parent
        self.skip = tag in ("script", "style", "noscript", "template")

    def iter(self):
        for c in self.children:
            if isinstance(c, _Node):
                yield c
                yield from c.iter()

    def find_all(self, tag: str):
        return [n for n in self.iter() if n.tag == tag]

    def find(self, tag: str):
        for n in self.iter():
            if n.tag == tag:
                return n
        return None

    def text(self, sep: str = "") -> str:
        out: list[str] = []
        for c in self.children:
            if isinstance(c, str):
                out.append(c)
            elif not c.skip:
                out.append(c.text(sep))
        return sep.join(out) if sep else "".join(out)


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root")
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, {k: (v or "") for k, v in attrs}, self.cur)
        self.cur.children.append(node)
        if tag not in _VOID:
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        self.cur.children.append(_Node(tag, {k: (v or "") for k, v in attrs}, self.cur))

    def handle_endtag(self, tag):
        n = self.cur
        while n is not None and n.tag != tag:
            n = n.parent
        if n is not None and n.parent is not None:
            self.cur = n.parent

    def handle_data(self, data):
        if not self.cur.skip:
            self.cur.children.append(data)


def _parse_dom(html: str) -> _Node:
    b = _TreeBuilder()
    b.feed(html or "")
    b.close()
    return b.root


def _clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()


# ------------------------------------------------------------ page-state read

def listing_state(html: str) -> dict:
    """What the rendered listing page says about itself.

    ``total``: the "396 results:" counter (None if absent); ``has_results``: the
    results section rendered; ``cards``: lot cards present; ``has_more``: a
    visible *Load More* button; ``blocked``: bot-wall wording and nothing else.
    """
    dom = _parse_dom(html)
    section = next((n for n in dom.find_all("section")
                    if n.attrs.get("aria-label", "").lower() == "search results"), None)
    cards = [li for li in (section.find_all("li") if section else [])
             if re.match(r"^LOT_\d+$", li.attrs.get("id", ""))]
    other = len(section.find_all("li")) if section else 0
    total = None
    out = dom.find("output")
    if out is not None:
        m = re.search(r"([\d,]+)\s+results?", _clean(out.text()), re.I)
        if m:
            total = int(m.group(1).replace(",", ""))
    has_more = any(_clean(b.text()).lower() == "load more" for b in dom.find_all("button"))
    low = _clean(dom.text()).lower()
    blocked = (section is None and total is None
               and (any(mk in low for mk in _BOT_MARKERS) or len(low) < 40))
    return {"total": total, "has_results": section is not None, "cards": len(cards),
            "other_cards": other - len(cards), "has_more": has_more, "blocked": blocked}


# ----------------------------------------------------------------- card parse

def _parse_card(li: _Node, now: datetime) -> AuctionLot | None:
    a = next((n for n in li.find_all("a") if n.attrs.get("href")), None)
    h3 = li.find("h3")
    if a is None or h3 is None:
        return None
    url = urljoin(BASE_URL + "/", a.attrs["href"])
    m = re.search(r"/lot/([^/?#]+)", url)
    title = _clean(h3.text())
    if not m or not title:
        return None
    if urlparse(url).netloc and not urlparse(url).netloc.endswith("grays.com"):
        return None

    specs: dict[str, str] = {}
    location = None
    for dd in li.find_all("dd"):
        row = dd.parent
        label = None
        if row is not None:
            dt = next((c for c in row.children if isinstance(c, _Node) and c.tag == "dt"), None)
            img = dt.find("img") if dt else None
            label = img.attrs.get("alt", "").lower() if img else None
        val = _clean(dd.text())
        if label:
            specs[label] = val
        elif location is None and val:
            location = val

    p_texts = [_clean(p.text()) for p in li.find_all("p")]
    label = next((t for t in p_texts if t.endswith(":")), None)
    strong = li.find("strong")
    price = _price_of(strong.text() if strong else None)
    if price is None:
        price = next((p for p in (_price_of(t) for t in p_texts) if p is not None), None)

    t = li.find("time")
    end = _end_from_duration(t.attrs.get("datetime") if t else None, now)

    img = next((i for i in li.find_all("img")
                if i.attrs.get("src", "").startswith("http")
                and "res" in urlparse(i.attrs["src"]).netloc), None)
    images = [img.attrs["src"]] if img else []

    odo = re.sub(r"[^\d]", "", specs.get("odometer", ""))
    year, make, model, variant = _split_title(title)
    wm = _wovr_of(title)
    dm = _DAMAGE_RE.search(title)
    spans = [_clean(s.text()) for s in li.find_all("span")]
    reserve = next((s for s in spans if re.search(r"reserve", s, re.I)), None)
    condition = next((s for s in spans if s in ("Used", "New", "Demo")), None)

    return AuctionLot(
        source=SOURCE,
        source_id=m.group(1),
        url=url,
        title=title,
        make=make, model=model, variant=variant, year=year,
        odometer_km=int(odo) if odo else None,
        transmission=specs.get("transmission") or None,
        fuel_type=specs.get("fueltype") or None,
        location_text=location,
        state=_state_from(location),
        price=price,
        price_kind=_price_kind(label) if price is not None else None,
        auction_end=end,
        damage=dm.group(1) if dm else None,
        wovr=wm,
        image_urls=images,
        raw={"card_id": li.attrs.get("id"), "price_label": label,
             "reserve": reserve, "condition": condition},
    )


def parse_listing(html: str, now: datetime | None = None) -> list[AuctionLot]:
    """Every native Grays lot card in a rendered listing page, unfiltered.

    Malformed cards are skipped, as are cards that are not Grays' own
    (``Slattery_LOT_...`` redirect cards)."""
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    dom = _parse_dom(html)
    section = next((n for n in dom.find_all("section")
                    if n.attrs.get("aria-label", "").lower() == "search results"), None)
    if section is None:
        return []
    out: list[AuctionLot] = []
    seen: set[str] = set()
    for li in section.find_all("li"):
        if not re.match(r"^LOT_\d+$", li.attrs.get("id", "")):
            continue
        try:
            lot = _parse_card(li, now)
        except Exception:               # one broken card never sinks the page
            log.exception("grays: skipped a malformed card")
            continue
        if lot is None or lot.source_id in seen:
            continue
        seen.add(lot.source_id)
        out.append(lot)
    return out


# ----------------------------------------------------------------- lot detail

def parse_detail(html: str) -> dict:
    """Facts from a rendered lot page: colour, keys, engine-turns-over, odometer,
    description, WOVR/damage wording. Missing facts are simply absent."""
    dom = _parse_dom(html)
    out: dict = {}
    desc = None
    for d in dom.find_all("details"):
        h2 = d.find("h2")
        if h2 is not None and _clean(h2.text()).lower() == "description":
            desc = d
            break
    lines: list[str] = []
    if desc is not None:
        for li in desc.find_all("li"):
            lines.append(_clean(li.text()))
        blocks = [_clean(n.text(" ")) for n in desc.iter() if n.tag in ("p", "li")]
        body = "\n".join(b for b in blocks if b)
        # Stop before the boilerplate (terms, GST, FAQs) that follows the vehicle facts.
        body = re.split(r"\nConditions of Sale:", body, maxsplit=1)[0]
        out["description"] = body[:2500] or None
    kv = {}
    for ln in lines:
        k, sep, v = ln.partition(":")
        if sep:
            kv[k.strip().lower()] = v.strip()
    colour = kv.get("exterior colour") or kv.get("exterior color") or kv.get("colour")
    if colour:
        out["colour"] = colour.title()
    for k in ("key", "keys"):
        if k in kv:
            out["has_keys"] = kv[k].lower().startswith("y")
    if "engine turns over" in kv:
        out["starts"] = kv["engine turns over"].lower().startswith("y")
    odo = re.sub(r"[^\d]", "", kv.get("indicated odometer reading", ""))
    if odo:
        out["odometer_km"] = int(odo)
    if kv.get("body type"):
        out["body_style"] = kv["body type"]
    blob = out.get("description") or ""
    wm = _wovr_of(blob)
    if wm:
        out["wovr"] = wm
    ext = re.search(r"Exterior:\s*(.{3,300}?)(?:\s*Features:|\n|$)", blob)
    if ext:
        out["damage"] = ext.group(1).strip()
    return out


# ------------------------------------------------------------------- browser

def _robots_allows(url: str) -> bool:
    """Is this URL allowed for us by Grays' robots.txt? If robots.txt cannot be
    read, fall back to the disallow list seen when this adapter was written."""
    from urllib import request as urlrequest
    from urllib.robotparser import RobotFileParser
    path = urlparse(url).path
    try:
        req = urlrequest.Request(ROBOTS_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urlrequest.urlopen(req, timeout=15) as resp:
            text = resp.read().decode("utf-8", "replace")
        rp = RobotFileParser()
        rp.parse(text.splitlines())
        return rp.can_fetch("*", url)
    except Exception:
        log.warning("grays: robots.txt unreadable; using the built-in disallow list")
        return not re.match(r"^/(Services|Mobile|mobile)/|^/(login|cartsummary|changetimezone)\.aspx", path)


class _BrowserSession:
    """One headless Chromium, one page, one load at a time. Images, fonts and
    media are aborted to keep it light. Use as a context manager."""

    def __init__(self, delay_range=DELAY_RANGE):
        self.delay_range = delay_range
        self._pw = self._browser = self._page = None
        self._loads = 0
        self.timings: list[tuple[str, float]] = []

    def __enter__(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise AuctionSourceError("grays: Playwright is not installed "
                                     "(pip install -r requirements.txt; playwright install chromium)") from exc
        try:
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(headless=True)
            kw = {"viewport": {"width": 1400, "height": 900}, "locale": "en-AU",
                  "timezone_id": "Australia/Brisbane"}
            if USER_AGENT:
                kw["user_agent"] = USER_AGENT
            ctx = self._browser.new_context(**kw)
            self._page = ctx.new_page()
            self._page.route("**/*", lambda r: r.abort()
                             if r.request.resource_type in ("image", "font", "media") else r.continue_())
        except Exception as exc:
            self.close()
            raise AuctionSourceError(f"grays: could not start the browser: {exc}") from exc
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        for obj, meth in ((self._browser, "close"), (self._pw, "stop")):
            try:
                if obj is not None:
                    getattr(obj, meth)()
            except Exception:
                pass
        self._browser = self._pw = self._page = None

    def _goto(self, url: str):
        if self._loads:
            time.sleep(random.uniform(*self.delay_range))
        self._loads += 1
        t0 = time.monotonic()
        try:
            resp = self._page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        except Exception as exc:
            raise AuctionSourceError(f"grays: could not load {url}: {exc}") from exc
        status = resp.status if resp is not None else None
        if status and status >= 400:
            raise AuctionSourceError(f"grays: HTTP {status} for {url} (blocked or site down)")
        return t0

    def listing(self, url: str, pages: int) -> str:
        """Render the listing, click *Load More* up to ``pages - 1`` times, and
        return the final rendered HTML."""
        t0 = self._goto(url)
        pg = self._page
        try:
            pg.wait_for_selector('section[aria-label="Search results"], output',
                                 timeout=RENDER_TIMEOUT_MS)
        except Exception:
            pass                       # judged from the DOM below
        # Countdowns fill in a moment after the cards do.
        try:
            pg.wait_for_function(
                "() => { const t = document.querySelector('section[aria-label=\"Search results\"] time');"
                " return !t || (t.getAttribute('datetime') || '').startsWith('P'); }", timeout=8000)
        except Exception:
            pass
        self.timings.append((url, time.monotonic() - t0))
        card_sel = 'section[aria-label="Search results"] > ol > li'
        for _ in range(max(0, pages - 1)):
            btn = pg.get_by_role("button", name="Load More")
            if btn.count() == 0:
                break
            before = pg.locator(card_sel).count()
            time.sleep(random.uniform(*self.delay_range))
            t1 = time.monotonic()
            try:
                btn.first.scroll_into_view_if_needed(timeout=5000)
                btn.first.click(timeout=5000)
                pg.wait_for_function(
                    "(n) => document.querySelectorAll('section[aria-label=\"Search results\"] > ol > li').length > n",
                    arg=before, timeout=15000)
                time.sleep(1.0)
            except Exception:
                break
            self.timings.append((url + " [load more]", time.monotonic() - t1))
        return pg.content()

    def detail(self, url: str) -> str:
        t0 = self._goto(url)
        try:
            self._page.wait_for_function(
                "() => document.body && document.body.innerText.includes('Description')", timeout=12000)
        except Exception:
            pass
        self.timings.append((url, time.monotonic() - t0))
        return self._page.content()


def _open_session() -> _BrowserSession:
    """Seam for tests: swap this to supply a fake browser."""
    return _BrowserSession()


def build_url(query: AuctionQuery) -> str:
    make, _model = _normalise_make_model(query.make, query.model)
    params: list[tuple[str, str]] = []
    if make:
        params.append(("Make", make))
    if query.state:
        params.append(("ObjectState", query.state.upper()))
    if query.max_price:
        params.append(("ObjectPrice", f":{int(query.max_price)}"))
    return BASE_URL + LISTING_PATH + (("?" + urlencode(params)) if params else "")


# -------------------------------------------------------------------- fetch

def fetch(query: AuctionQuery) -> list[AuctionLot]:
    """Cars on Grays matching ``query``, read from the rendered public pages."""
    url = build_url(query)
    if not _robots_allows(url):
        raise AuctionSourceError(f"grays: robots.txt disallows {url}")
    make, model = _normalise_make_model(query.make, query.model)
    pages = max(1, int(query.max_pages or 1))

    with _open_session() as session:
        html = session.listing(url, pages)
        st = listing_state(html)
        if st["blocked"] or not st["has_results"] and st["total"] is None:
            raise AuctionSourceError(
                "grays: the rendered page has no results section "
                + ("(bot wall?)" if st["blocked"] else "(layout changed or page did not render)"))
        if st["total"] and st["cards"] == 0 and st["other_cards"] == 0:
            raise AuctionSourceError(f"grays: page reports {st['total']} results but none rendered")
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        lots = [l for l in parse_listing(html, now) if _is_car(l.title)]
        lots = [l for l in lots if _matches(l, make, model, query.state, query.max_price)]

        for lot in lots[:DETAIL_LIMIT]:
            try:
                extra = parse_detail(session.detail(lot.url))
            except AuctionSourceError:
                raise
            except Exception:
                log.exception("grays: lot page failed for %s", lot.source_id)
                continue
            _apply_detail(lot, extra)

        if getattr(session, "timings", None):
            log.info("grays: %d page loads, timings %s", len(session.timings),
                     [round(t, 1) for _u, t in session.timings])
    return lots


def _apply_detail(lot: AuctionLot, extra: dict) -> None:
    for key in ("colour", "body_style", "description", "damage", "wovr", "has_keys", "starts"):
        if extra.get(key) is not None and getattr(lot, key) in (None, ""):
            setattr(lot, key, extra[key])
    if extra.get("odometer_km") and not lot.odometer_km:
        lot.odometer_km = extra["odometer_km"]
    lot.raw["detail"] = True
