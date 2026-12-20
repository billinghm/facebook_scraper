"""Cars you're watching: a note on each, and an email when one gets cheaper, its
auction is about to end, or it's gone.

``run`` is a runner step (under the run lock) at the end of every scan, so it speaks
about what that scan just found. What you've been told is kept on the row, not worked
out from the clock: after days with the server off, one run says what changed, once.
A watched Marketplace car also goes to the front of the availability rechecks
(scrapers/detail.py), since a price drop is only seen by looking again.
"""
from __future__ import annotations

import html as _html
import os
from datetime import timedelta

from . import report_toggles
from .db_instance import db
from .logging_setup import logger
from .matcher import is_placeholder_price
from .models import Listing, WatchedListing, utcnow

NOTE_LENGTH = 500
# An auction moved by less than this is the same ending: sites add minutes for late bids
SAME_ENDING = timedelta(hours=12)


def lead() -> timedelta:
    """How long before an auction ends to say so. The scans that check are 45 to 75
    minutes apart, so the email comes between about two and three hours ahead."""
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
        row = WatchedListing(listing_id=listing.fb_id, price_added=_price(listing), price_told=_price(listing),
                             gone_told=_over(listing))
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
            what, soon = ("ending", f"Auction {l.auction_ends_in}"), l.auction_end - now <= lead()
        elif price is not None and w.price_added is not None and price < w.price_added:
            what, soon = (f"drop:{price:.0f}", f"Dropped from {_usd(w.price_added)} to {_usd(price)}"), False
        else:
            continue
        out.append({"fb_id": w.listing_id, "key": f"facebook:watch:{w.listing_id}:{what[0]}", "text": l.title or "(untitled)", "detail": what[1], "soon": soon})
    return out


# ── What to say ───────────────────────────────────────────────────────────────
def _usd(value: float) -> str:
    return f"${value:,.0f}"


def _news(w: WatchedListing, now) -> tuple[str, dict] | None:
    """(what happened, the columns that record it was said), or None."""
    l = w.listing
    if _over(l):
        if w.gone_told:
            return None
        what = "auction ended" if l.is_auction else ("sold" if l.is_sold else "no longer listed")
        return what, {"gone_told": True}
    if l.is_auction:
        end = l.auction_end
        if end is None or end - now > lead() or (w.ending_told and abs(end - w.ending_told) < SAME_ENDING):
            return None
        return l.auction_ends_in, {"ending_told": end}
    price = _price(l)
    if price is None or w.price_told is None or price >= w.price_told:
        return None
    return f"dropped from {_usd(w.price_told)} to {_usd(price)}", {"price_told": price}


def _quietly(w: WatchedListing) -> None:
    """What moves without an email: a price that went up (a later fall is from there),
    a first real price, and a car that came back."""
    if _over(w.listing):
        return
    w.gone_told = False
    price = _price(w.listing)
    if price is not None and (w.price_told is None or price > w.price_told):
        w.price_told = price


def build_email(news: list[tuple[WatchedListing, str]]) -> tuple[str, str, str]:
    from .analysis.fixers import listing_url
    from .analysis.mx5_parts import brisbane_time
    first, what = news[0]
    subject = (f"Watchlist: {(first.listing.title or 'a car')[:60]} {what}" if len(news) == 1
               else f"Watchlist: {len(news)} changes")
    esc = _html.escape
    parts, text = [], []
    for w, what in news:
        l = w.listing
        facts = [l.formatted_price or (_usd(l.price_amount) if l.price_amount is not None else "no price"), l.location_text]
        if l.is_auction and l.auction_end:
            facts.append(f"{l.source_label}, ends {brisbane_time(l.auction_end)}")
        if l.below_market is not None:
            facts.append(f"{l.below_market:.0f}% below market")
        line, url = " · ".join(f for f in facts if f), listing_url(l)
        parts.append("<div style='border:1px solid #ddd;border-radius:6px;padding:12px;margin:0 0 14px'>"
                     f"<div style='font-size:16px;font-weight:bold'><a href='{esc(url, quote=True)}'>{esc(l.title or '(untitled)')}</a></div>"
                     f"<p style='margin:6px 0;font-size:15px'><b>{esc(what[:1].upper() + what[1:])}</b></p>"
                     f"<div style='color:#444'>{esc(line)}</div>"
                     + (f"<p style='margin:8px 0 0'>{esc(w.note)}</p>" if w.note else "") + "</div>")
        text.append(f"{l.title or '(untitled)'}\n  {what}\n  {line}\n  {url}\n" + (f"  {w.note}\n" if w.note else ""))
    return subject, f"<div style='font-family:sans-serif;max-width:640px'>{''.join(parts)}</div>", "\n".join(text)


def run() -> dict:
    """The runner step. Nothing is marked as said until the email has gone."""
    if not report_toggles.enabled("watchlist"):
        return {"skipped": "switched off"}
    from .notify import mailer
    now, watched = utcnow(), _rows()
    news = [(w, n) for w in watched if (n := _news(w, now))]
    told = {w.listing_id for w, _ in news}
    for w in watched:
        if w.listing_id not in told:
            _quietly(w)
    stats = {"watched": len(watched), "news": len(news)}
    if news:
        sent = mailer.send(*build_email([(w, what) for w, (what, _) in news]))
        if sent["error"]:
            stats["error"] = sent["error"]          # said again by the next scan
            news = []
    for w, (_, columns) in news:
        for name, value in columns.items():
            setattr(w, name, value)
    db.session.commit()
    logger.info("Watchlist: %s", stats)
    return stats
