"""What each Marketplace car for sale is worth, saved on the listing after every scan,
so the pages can mark the ones priced under the market and sort by how far under.

The estimate is pricing.py's: asking prices of the same model, within a year or so,
Brisbane first. Only a listing that would itself count as a comparable gets one (a
whole car, a real price, no damage in its words): a wreck isn't cheap, it's a wreck.

The discount is not stored. ``Listing.below_market`` works it out from the price now,
so a listing that drops between scans shows its new discount at once.
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import update
from sqlalchemy.orm import defer, selectinload

from . import pricing
from .db_instance import db
from .logging_setup import logger
from .models import SOURCE_FACEBOOK, VEHICLE_CATEGORY_ID, Listing, utcnow

FIELDS = ("market_price", "market_low", "market_confidence", "market_n")
NONE = dict.fromkeys(FIELDS)


def _acceptable(listing) -> bool:
    """Passes every rule a comparable does, except having been seen lately: a car no
    sweep has come across for a while may still be for sale."""
    return not any(rule(listing) for _, rule in pricing.RULES)


def _figures(est: dict) -> dict:
    if est.get("confidence") in (None, "none") or est.get("median") is None:
        return dict(NONE)
    # to the nearest $10: the estimate is no finer than that, and it saves rewriting rows
    return {"market_price": float(round(est["median"], -1)), "market_low": float(round(est["p25"], -1)),
            "market_confidence": est["confidence"], "market_n": est["n"]}


def main() -> dict:
    """The runner step: every car for sale, priced against one load of the comparables."""
    pricing.assert_scrape_lock_held()
    now = utcnow()
    live = db.and_(Listing.is_active.is_(True), Listing.is_sold.is_(False))
    rows = (Listing.query
            .options(defer(Listing.raw_search_json), defer(Listing.raw_detail_json), selectinload(Listing.categories))
            .filter(Listing.source == SOURCE_FACEBOOK, Listing.fb_category_id == VEHICLE_CATEGORY_ID,
                    Listing.price_amount.isnot(None), Listing.year.isnot(None),
                    db.or_(live, Listing.last_seen_at >= now - timedelta(days=pricing.comps_max_age_days())))
            .all())
    pool = pricing.load_pool(now, rows)
    home = pricing.home_places()
    regional = pricing.regional_factor(pool, home)

    # The estimate only looks at cars of the same make and model, so each is handed those alone
    by_model: dict[tuple, list] = {}
    changes, stats = [], {"cars": 0, "priced": 0, "changed": 0}
    for listing in rows:
        if not listing.is_active or listing.is_sold:
            continue
        stats["cars"] += 1
        figures = dict(NONE)
        car = pricing.build_comp(listing) if _acceptable(listing) else None
        key = pricing.canonical_model_key(car.model_tokens) if car else None
        if key:
            same = by_model.get((car.make, key))
            if same is None:
                same = by_model[(car.make, key)] = pricing._match(pool, car.make, key)
            est, _, _ = pricing.estimate_from_comps(same, car.make, key, car.year, car.km, exclude_fb_id=car.fb_id,
                                                    home=home, regional=regional)
            figures = _figures(est)
        stats["priced"] += figures["market_price"] is not None
        if any(getattr(listing, f) != figures[f] for f in FIELDS):
            changes.append({"fb_id": listing.fb_id, **figures})
    # One that has stopped qualifying (now a part, no year any more) keeps no old figure
    seen = {r.fb_id for r in rows}
    changes += [{"fb_id": i, **NONE} for (i,) in db.session.query(Listing.fb_id).filter(live, Listing.market_price.isnot(None))
                if i not in seen]
    for start in range(0, len(changes), 1000):
        db.session.execute(update(Listing), changes[start:start + 1000])
        db.session.commit()
    stats["changed"] = len(changes)
    logger.info("Market prices: %s", stats)
    return stats
