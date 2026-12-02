"""The last bid we saw on an auction lot before it closed, kept as price evidence.

Only Slattery publishes what a lot SOLD for (slattery_sold.py). The others don't:

* **Pickles** drops a lot from its public index when it closes and never shows a
  bid at all (``highestBid`` is always null to the public), so there is nothing.
* **Manheim** shows only the starting bid, never a live one.
* **Grays** shows live bids and whether the reserve is met, then just "Closed".

So for a lot whose card showed a real CURRENT BID (today that is Grays), the
last bid this app saw before ``auction_end`` is the best public number there
is. It is recorded once per lot, as an ``AuctionSale`` with outcome
``last_bid``, the bid in ``sold_price``, and in ``raw_json`` whether the
reserve was met and when the bid was seen. It is a LOWER BOUND, not a sale:

* bidding usually climbs in the last minutes, after the last fetch;
* with the reserve not met the car may well have been passed in, unsold.

``pricing.auction_last_bid_summary`` reads these rows; ``auction_sold_rows``
(real sales) deliberately does not, so a last bid is never reported as a sale.
Never raises: evidence-gathering must not fail an auction run.
"""
from __future__ import annotations

import json

from ...db_instance import db
from ...logging_setup import logger
from ...models import SOURCE_FACEBOOK, AuctionSale, Listing, utcnow
from ...pricing import model_tokens, norm_make, parse_title_identity
from .base import ID_SEPARATOR

OUTCOME = "last_bid"


def _reserve(listing: Listing) -> str | None:
    """"met" / "not_met" / None, from the card text the adapter kept."""
    try:
        raw = json.loads(listing.raw_search_json or "{}")
    except (TypeError, ValueError):
        return None
    text = str(raw.get("reserve") or "").lower() if isinstance(raw, dict) else ""
    if "not met" in text:
        return "not_met"
    if "met" in text:
        return "met"
    return None


def _identity(listing: Listing) -> tuple[str | None, str | None]:
    make_key = norm_make(listing.make)
    toks = model_tokens(listing.model, make_key) if (listing.model and make_key) else []
    if not make_key or not toks:
        mk, toks2 = parse_title_identity(listing.title)
        make_key, toks = mk or make_key, toks2 or toks
    return make_key, (" ".join(toks) or None)


def record_last_bids(now=None) -> dict:
    """Record every ended lot that showed a real current bid and has no
    AuctionSale row yet. Idempotent: a lot is recorded at most once."""
    stats = {"recorded": 0, "reserve_met": 0}
    try:
        now = now or utcnow()
        lots = (Listing.query
                .filter(Listing.source != SOURCE_FACEBOOK,
                        Listing.price_kind == "current_bid",
                        Listing.price_amount.isnot(None), Listing.price_amount > 0,
                        Listing.auction_end.isnot(None), Listing.auction_end <= now)
                .all())
        if not lots:
            return stats
        known = {(r.source, r.source_id) for r in AuctionSale.query
                 .with_entities(AuctionSale.source, AuctionSale.source_id)
                 .filter(AuctionSale.source.in_({l.source for l in lots})).all()}
        for listing in lots:
            prefix = f"{listing.source}{ID_SEPARATOR}"
            source_id = (listing.fb_id[len(prefix):] if listing.fb_id.startswith(prefix)
                         else listing.fb_id)
            if (listing.source, source_id) in known:
                continue
            make_key, tokens = _identity(listing)
            reserve = _reserve(listing)
            db.session.add(AuctionSale(
                source=listing.source, source_id=source_id, listing_id=listing.fb_id,
                make=listing.make, model=listing.model, make_key=make_key,
                model_tokens=tokens, variant=listing.variant, year=listing.year,
                odometer_km=listing.odometer_km, body_style=listing.body_style,
                state=listing.location_state, location_text=listing.location_text,
                damage=listing.damage, wovr=listing.wovr, driveable=listing.driveable,
                sold_price=int(round(listing.price_amount)), outcome=OUTCOME,
                ended_at=listing.auction_end, fetched_at=now, url=listing.url,
                raw_json=json.dumps({"reserve": reserve,
                                     "bid_seen_at": str(listing.last_seen_at)},
                                    separators=(",", ":"))))
            known.add((listing.source, source_id))
            stats["recorded"] += 1
            stats["reserve_met"] += int(reserve == "met")
        db.session.commit()
        if stats["recorded"]:
            logger.info("Recorded the last bid seen on %d ended auction lot(s) (%d reserve met)",
                        stats["recorded"], stats["reserve_met"])
    except Exception:
        db.session.rollback()
        logger.exception("record_last_bids failed")
    return stats


def main() -> dict:
    return record_last_bids()
