"""The contract every auction source adapter meets.

An adapter is **pure fetching**: it talks to one auction site and returns
``AuctionLot`` values. It never touches the database, the runner lock or the
matcher — ``scrapers/auctions/ingest.py`` does all of that, once, for every
source. That split is what lets a site's quirks (Cloudflare, Next.js flight
data, a search key baked into client JS) stay inside one file, and lets each
adapter be tested against saved fixtures with no app context at all.

Each adapter module exposes:

    SOURCE: str                       # 'pickles' | 'manheim' | 'grays' | 'slattery'
    def fetch(query: AuctionQuery) -> list[AuctionLot]

``fetch`` should raise ``AuctionSourceError`` for a failure of the whole fetch
(blocked, schema changed, site down) and simply skip an individual malformed
lot. Volume is deliberately low: one polite request at a time, a delay between
pages, and ``query.max_pages`` respected.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

# Namespaced listing ids are stored in Listing.fb_id, which is also used to
# name photo files on disk — so the separator must be filename-safe (no ':').
ID_SEPARATOR = "-"

SOURCES = ("pickles", "manheim", "grays", "slattery")


class AuctionSourceError(RuntimeError):
    """The whole fetch failed (blocked, site down, response shape changed)."""


@dataclass(frozen=True)
class AuctionQuery:
    """What to fetch. Every field is optional; adapters apply what their site
    supports server-side and the rest client-side.

    ``make``/``model`` are free-text names as the taxonomy holds them
    ("Mazda", "MX-5"); adapters normalise them to the site's own spelling.
    ``state`` is an AU state code ('QLD'). ``max_price`` is whole dollars.
    """
    make: str | None = None
    model: str | None = None
    state: str | None = None
    max_price: int | None = None
    max_pages: int = 3


@dataclass
class AuctionLot:
    source: str                 # one of SOURCES
    source_id: str              # the site's own stable lot/stock id
    url: str
    title: str
    make: str | None = None
    model: str | None = None
    variant: str | None = None
    year: int | None = None
    odometer_km: int | None = None
    colour: str | None = None
    body_style: str | None = None
    transmission: str | None = None
    fuel_type: str | None = None
    # Where the vehicle physically is. ``location_text`` in Marketplace's own
    # "Suburb, STATE" shape; lat/lng when the site gives them (or the yard is
    # known), because local categories admit auction lots by distance.
    location_text: str | None = None
    state: str | None = None
    lat: float | None = None
    lng: float | None = None
    # Whole dollars. None when the site shows no number (auction with no bids).
    price: float | None = None
    # 'current_bid' | 'buy_now' | 'starting' | 'guide' | 'sold' | None
    price_kind: str | None = None
    auction_end: datetime | None = None   # UTC, naive
    # Damage / write-off information, verbatim from the site where possible.
    damage: str | None = None             # e.g. "Front impact", "Hail"
    wovr: str | None = None               # e.g. "Repairable write-off", "Statutory write-off"
    driveable: bool | None = None
    starts: bool | None = None
    has_keys: bool | None = None
    description: str | None = None
    image_urls: list[str] = field(default_factory=list)
    raw: dict = field(default_factory=dict)   # the untouched lot payload

    @property
    def listing_id(self) -> str:
        """The id stored in Listing.fb_id: ``pickles-12345``."""
        return f"{self.source}{ID_SEPARATOR}{self.source_id}"
