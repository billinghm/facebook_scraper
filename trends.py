"""Price trends: the daily PriceSnapshot rows (pricing.take_snapshot) read back as
lines, one per year of manufacture, for the Trends page.

Read-only, no lock. Make and model are pricing.py's normalised keys ("mazda",
"mx5"), as the snapshots store them; the labels here are only for showing.
"""
from __future__ import annotations

import re
from collections import defaultdict

from sqlalchemy import func

from .db_instance import db
from .models import CarBrand, PriceSnapshot
from .pricing import MIN_COMPS_HIGH, SOURCE, canonical_model_key, listing_identity, model_tokens, norm_make

NATIONAL = "AU"
MAIN_YEARS = 6          # lines drawn before a year is picked: the years with the most comparables

_MAKE_LABELS = {
    "alfaromeo": "Alfa Romeo", "astonmartin": "Aston Martin", "bmw": "BMW", "byd": "BYD",
    "fpv": "FPV", "gmc": "GMC", "greatwall": "Great Wall", "hsv": "HSV", "landrover": "Land Rover",
    "ldv": "LDV", "mercedesbenz": "Mercedes-Benz", "mg": "MG", "ram": "RAM",
    "rollsroyce": "Rolls-Royce", "ssangyong": "SsangYong",
}
_MODEL_LABELS = {
    "santafe": "Santa Fe", "grandcherokee": "Grand Cherokee", "grandvitara": "Grand Vitara",
    "grandscenic": "Grand Scenic", "landcruiser": "LandCruiser", "rangerover": "Range Rover",
    "grandi10": "Grand i10", "crv": "CR-V", "hrv": "HR-V", "brv": "BR-V", "wrv": "WR-V",
    "gtr": "GT-R", "rav4": "RAV4",
}


def _model_label(key: str) -> str:
    if key in _MODEL_LABELS:
        return _MODEL_LABELS[key]
    if re.fullmatch(r"[a-z]{2}\d+", key):                       # mx5, cx9, bt50
        return f"{key[:2].upper()}-{key[2:]}"
    if re.fullmatch(r"i\d+", key):                             # i30
        return key
    if re.fullmatch(r"[a-z]\d+[a-z]?", key):                   # x5, a4, 323i
        return key.upper()
    if m := re.fullmatch(r"(\d+)series", key):
        return f"{m.group(1)} Series"
    if m := re.fullmatch(r"([a-z]{1,3})class", key):                  # cclass: "C-Class"
        return f"{m.group(1).upper()}-Class"
    return key[:1].upper() + key[1:]


def labels() -> tuple[dict, dict]:
    """({make key: label}, {(make key, model key): label}), the taxonomy's own names first."""
    makes, models = dict(_MAKE_LABELS), {}
    for brand in CarBrand.query.all():
        mk = norm_make(brand.name)
        if not mk:
            continue
        makes[mk] = brand.name
        for model in brand.models:
            key = canonical_model_key(model_tokens(model.name, mk))
            if key:
                models.setdefault((mk, key), model.name)
    return makes, models


def label(make: str, model: str, names: tuple[dict, dict] | None = None) -> str:
    makes, models = names or labels()
    make_label = makes.get(make) or make[:1].upper() + make[1:]
    return f"{make_label} {models.get((make, model)) or _model_label(model)}"


def models_index() -> list[dict]:
    """Every make/model with snapshots, most comparables on its latest day first."""
    rows = (db.session.query(PriceSnapshot.make, PriceSnapshot.model, PriceSnapshot.period,
                             func.sum(PriceSnapshot.n))
            .filter(PriceSnapshot.source == SOURCE, PriceSnapshot.state == NATIONAL)
            .group_by(PriceSnapshot.make, PriceSnapshot.model, PriceSnapshot.period).all())
    latest: dict[tuple, tuple[str, int]] = {}
    for make, model, period, n in rows:
        if (make, model) not in latest or period > latest[(make, model)][0]:
            latest[(make, model)] = (period, int(n or 0))
    names = labels()
    out = [{"make": mk, "model": md, "label": label(mk, md, names), "n": n, "latest": period}
           for (mk, md), (period, n) in latest.items()]
    return sorted(out, key=lambda m: (-m["n"], m["label"].lower()))


def series(make: str, model: str, state: str = NATIONAL) -> dict | None:
    """The snapshots of one make/model in one state ("AU" for the country), as one
    line per year of manufacture, oldest day first. None if it has no snapshots."""
    make, model = (make or "").strip().lower(), (model or "").strip().lower()
    state = (state or NATIONAL).strip().upper()
    base = PriceSnapshot.query.filter_by(source=SOURCE, make=make, model=model)
    states = sorted({s for (s,) in base.with_entities(PriceSnapshot.state).distinct()},
                    key=lambda s: (s != NATIONAL, s))
    if not states:
        return None
    if state not in states:
        state = NATIONAL
    by_year = defaultdict(list)
    for r in base.filter_by(state=state).order_by(PriceSnapshot.year, PriceSnapshot.period):
        by_year[r.year].append({"date": r.period, "median": r.median, "p25": r.p25, "p75": r.p75, "n": r.n})
    years = [{"year": y, "points": pts, "comparables": sum(p["n"] for p in pts)} for y, pts in by_year.items()]
    main = sorted(years, key=lambda y: (-y["comparables"], -y["year"]))[:MAIN_YEARS]
    return {"make": make, "model": model, "label": label(make, model), "state": state, "states": states,
            "thin": MIN_COMPS_HIGH, "main": sorted(y["year"] for y in main),
            "years": sorted(years, key=lambda y: y["year"])}


def link_for(listing) -> dict | None:
    """The Trends page's arguments for a listing's make and model, if it has snapshots."""
    try:
        make, tokens = listing_identity(listing)
        model = canonical_model_key(tokens) if make else None
        if not model:
            return None
        rows = PriceSnapshot.query.filter_by(source=SOURCE, make=make, model=model)
        if rows.first() is None:
            return None
        args = {"make": make, "model": model}
        if listing.year and rows.filter_by(year=listing.year).first() is not None:
            args["year"] = listing.year
        return args
    except Exception:
        db.session.rollback()
        return None
