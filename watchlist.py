"""Cars you're watching: a note on each, and a notice in the host's notification
list (``notices``, behind routes.notices) when one gets cheaper, its auction is about to
end, or it's gone. Nothing is emailed.

A notice says what is true now, read from the listing as the scans left it; its key
changes only with new news (the price, the auction's end date), so the host counts each
event once however often it asks. A watched Marketplace car also goes to the front of
the availability rechecks (scrapers/detail.py), since a price drop is only seen by
looking again.
"""
from __future__ import annotations

import os
from datetime import timedelta

from .db_instance import db
from .matcher import is_placeholder_price
from .models import Listing, PriceHistory, WatchedListing, utcnow

NOTE_LENGTH = 500


def lead() -> timedelta:
    """How long before an auction ends its notice is marked as one that can't wait."""
    try:
        return timedelta(hours=float(os.environ.get("WATCH_AUCTION_LEAD_HOURS", 3)))
    except ValueError:
        return timedelta(hours=3)


def _price(listing: Listing) -> float | None:
    """What the seller asks, or None when that isn't a real price."""
    price = listing.price_amount
    if price is None or listing.price_is_placeholder or is_placeholder_price(price):
        return None
    return float(price)


def _over(listing: Listing) -> bool:
    return bool(listing.is_sold or not listing.is_active or listing.auction_over)


def watched_ids(listings) -> set[str]:
    ids = [l.fb_id for l in listings]
    return {i for (i,) in db.session.query(WatchedListing.listing_id).filter(WatchedListing.listing_id.in_(ids))} if ids else set()


def watch(listing: Listing, note: str | None = None) -> WatchedListing:
    """Start watching, or change the note (None leaves it as it is)."""
    row = db.session.get(WatchedListing, listing.fb_id)
    if row is None:
        row = WatchedListing(listing_id=listing.fb_id, price_added=_price(listing))
        db.session.add(row)
    if note is not None:
        row.note = " ".join(note.split())[:NOTE_LENGTH] or None
    db.session.commit()
    return row


def unwatch(fb_id: str) -> None:
    WatchedListing.query.filter_by(listing_id=fb_id).delete()
    db.session.commit()


def _rows() -> list[WatchedListing]:
    return (WatchedListing.query.join(Listing, Listing.fb_id == WatchedListing.listing_id)
            .options(db.joinedload(WatchedListing.listing)).order_by(WatchedListing.added_at.desc()).all())


def rows() -> list[WatchedListing]:
    """For the page: auctions by when they end, then the rest newest first, and what's gone last."""
    return sorted(_rows(), key=lambda w: (_over(w.listing), w.listing.auction_end is None, w.listing.auction_end or utcnow()))


def _drop(w: WatchedListing, price: float) -> tuple[float, float] | None:
    """(the price when watched, the lowest price since), if the price now is under the
    first. The key is the lowest price, so only a new low is new news: a price that
    rises again, or falls back part of the way, says nothing new."""
    seen = [p for (p,) in db.session.query(PriceHistory.price_amount)
            .filter(PriceHistory.listing_id == w.listing_id, PriceHistory.seen_at >= w.added_at)
            .order_by(PriceHistory.seen_at)
            if p is not None and not is_placeholder_price(p)]
    was = w.price_added if w.price_added is not None else (seen[0] if seen else None)
    if was is None or price >= was:
        return None
    return float(was), float(min(seen + [price]))


def notices(now) -> list[dict]:
    """What is true of the watched cars now, for a host's notifications (routes.notices adds the links)."""
    out = []
    for w in _rows():
        l, price = w.listing, _price(w.listing)
        if _over(l):
            what, soon = ("sold", "Sold") if l.is_sold else (("ended", "Auction ended") if l.is_auction else ("gone", "No longer listed")), False
        elif l.is_auction:
            if not l.auction_end or l.auction_end - now > timedelta(days=1):
                continue
            # The end date in the key: a lot relisted for a later auction is news again,
            # while a late bid's few extra minutes are not.
            what, soon = (f"ending:{l.auction_end:%Y%m%d}", f"Auction {l.auction_ends_in}"), l.auction_end - now <= lead()
        elif price is not None and (drop := _drop(w, price)):
            was, low = drop
            what, soon = (f"drop:{low:.0f}", f"Dropped from {_usd(was)} to {_usd(price)}"), False
        else:
            continue
        out.append({"fb_id": w.listing_id, "key": f"facebook:watch:{w.listing_id}:{what[0]}", "text": l.title or "(untitled)", "detail": what[1], "soon": soon})
    return out


def _usd(value: float) -> str:
    return f"${value:,.0f}"
