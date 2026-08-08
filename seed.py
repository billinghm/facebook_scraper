"""Seed the coverage anchors and a starter taxonomy.

Idempotent — safe to re-run; existing rows are left alone. Anchors and taxonomy
are both editable in the UI afterwards, so these are just sensible defaults.

    python seed.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from facebook_scraper.db_instance import db
from facebook_scraper.logging_setup import logger
from facebook_scraper.models import CarBrand, CarModel, ModelKeyword, SearchLocation

# ~500km radius from each of these covers every populated part of Australia.
# The interior anchors (Alice Springs, Kalgoorlie, Mount Isa) return very little
# on their own but close the gaps between the coastal circles.
LOCATIONS = [
    ("Sydney",        -33.8688, 151.2093, 500,  10),
    ("Melbourne",     -37.8136, 144.9631, 500,  20),
    ("Brisbane",      -27.4698, 153.0251, 500,  30),
    ("Perth",         -31.9523, 115.8613, 500,  40),
    ("Adelaide",      -34.9285, 138.6007, 500,  50),
    ("Canberra",      -35.2809, 149.1300, 500,  60),
    ("Hobart",        -42.8821, 147.3272, 500,  70),
    ("Darwin",        -12.4634, 130.8456, 500,  80),
    ("Cairns",        -16.9186, 145.7781, 500,  90),
    ("Townsville",    -19.2590, 146.8169, 500, 100),
    ("Alice Springs", -23.6980, 133.8807, 500, 110),
    ("Kalgoorlie",    -30.7490, 121.4660, 500, 120),
]

# Negative keywords applied to every seeded model. Marketplace is thick with
# dismantlers and part-outs; these remove a whole junk class that no threshold
# tuning would.
#
# Tuned against 4,000 real listings. Note what is deliberately NOT here: a bare
# "seats". It reads as a part, but sellers also advertise "Leather Seats" as a
# feature, and it was killing genuine cars — a $9,800 Camry among them. The
# two-word forms below keep the parts listings without the false negatives.
# "wtb" catches wanted-to-buy ads, which are never cars for sale.
COMMON_NEGATIVES = ["wrecking", "wrecker", "parts only", "dismantling",
                    "bonnet", "bumper", "engine only", "gearbox only",
                    "rear seats", "front seats", "wtb"]

# brand -> aliases, [(model, search_term, [extra positive keywords])]
TAXONOMY = {
    "Toyota": (
        ["toyta", "toyoya"],
        [
            ("Camry",   "toyota camry",   ["camry altise", "camry ascent", "camry sl", "camry sx"]),
            ("Corolla", "toyota corolla", ["corolla ascent", "corolla sx", "corolla zr"]),
            ("Hilux",   "toyota hilux",   ["hilux sr5", "hilux sr", "hilux workmate", "hilux rogue"]),
        ],
    ),
    "Mazda": (
        ["madza", "mazada"],
        [
            ("Mazda3", "mazda 3", ["mazda3", "mazda 3", "3 maxx", "3 touring", "3 astina"]),
            ("CX-5",   "mazda cx-5", ["cx5", "cx 5", "cx-5 maxx", "cx-5 touring", "cx-5 akera"]),
        ],
    ),
}


def seed_locations() -> int:
    added = 0
    for name, lat, lng, radius, order in LOCATIONS:
        if SearchLocation.query.filter_by(name=name).first():
            continue
        db.session.add(SearchLocation(
            name=name, latitude=lat, longitude=lng,
            radius_km=radius, sort_order=order, enabled=True,
        ))
        added += 1
    return added


def seed_taxonomy() -> tuple[int, int, int]:
    brands = models = keywords = 0

    for brand_name, (aliases, model_specs) in TAXONOMY.items():
        brand = CarBrand.query.filter_by(name=brand_name).first()
        if brand is None:
            brand = CarBrand(name=brand_name, aliases="\n".join(aliases), enabled=True)
            db.session.add(brand)
            db.session.flush()
            brands += 1

        for model_name, search_term, extra_keywords in model_specs:
            model = CarModel.query.filter_by(brand_id=brand.id, name=model_name).first()
            if model is None:
                model = CarModel(
                    brand_id=brand.id, name=model_name,
                    search_term=search_term, enabled=True,
                )
                db.session.add(model)
                db.session.flush()
                models += 1

            existing = {k.keyword for k in model.keywords}
            for kw in extra_keywords:
                if kw not in existing:
                    db.session.add(ModelKeyword(model_id=model.id, keyword=kw))
                    keywords += 1
            for kw in COMMON_NEGATIVES:
                if kw not in existing:
                    db.session.add(ModelKeyword(model_id=model.id, keyword=kw, is_negative=True))
                    keywords += 1

    return brands, models, keywords


def main() -> int:
    from facebook_scraper.app import app

    with app.app_context():
        locations = seed_locations()
        brands, models, keywords = seed_taxonomy()
        db.session.commit()

        logger.info(
            "Seed complete: +%d locations, +%d brands, +%d models, +%d keywords",
            locations, brands, models, keywords,
        )
        print(f"  locations : {SearchLocation.query.count():>4}  (+{locations})")
        print(f"  brands    : {CarBrand.query.count():>4}  (+{brands})")
        print(f"  models    : {CarModel.query.count():>4}  (+{models})")
        print(f"  keywords  : {ModelKeyword.query.count():>4}  (+{keywords})")
        print(f"  pairs     : {CarModel.query.filter_by(enabled=True).count() * SearchLocation.query.filter_by(enabled=True).count():>4}"
              f"  (model x location sweep grid)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
