"""The owner's taste in fixer cars, as fixed rules, and the score built on them.

The owner buys cheap cars, fixes them at home and sells them. What makes one
worth emailing is PROFIT FOR THE WORK: a Corolla that needs a battery for $1k
beats a Lancer that needs ten things for $1.5k. So the score is mostly cautious
profit per hour of work (selling time included), with:

* brand: Japanese makes (and BMW from 2009, which the owner might keep) are
  preferred; any other make costs points but is NOT excluded, so a genuinely
  great deal still gets through;
* the owner's limits, which rule a car out: nothing inside the engine or
  gearbox, no engine replacement, a head gasket only on a Toyota/Lexus or
  Honda, and only simple jobs on a car from 2019 on;
* known weak spots (researched 2026-12-05): a car whose fault is in its model's
  notorious weak spot is ruled out, e.g. a Nissan CVT that slips or a D40
  Navara with a rattling timing chain;
* a fault with no known cause costs points: a job that can't be named can't
  be priced.

The model describes (job type, job count, hours); this code decides. Every
number that moves the score is kept in ``_computed.score_parts`` and shown in
the email, so a score can always be traced.
"""
from __future__ import annotations

import os
import re

JOB_TYPES = ["none", "paperwork", "cosmetic", "bolt_on", "electrical", "clutch",
             "engine_top_end", "transmission_replacement", "unknown_cause",
             "engine_internal", "engine_replacement", "transmission_internal"]
JOB_LABEL = {
    "none": "nothing to fix", "paperwork": "paperwork (rego, roadworthy, service)",
    "cosmetic": "cosmetic", "bolt_on": "bolt-on parts", "electrical": "electrical",
    "clutch": "clutch", "engine_top_end": "top-end engine work",
    "transmission_replacement": "gearbox swap", "unknown_cause": "cause unknown",
    "engine_internal": "inside the engine", "engine_replacement": "engine replacement",
    "transmission_internal": "inside the gearbox",
}
# DIY hours when the model gave none (rows analysed before it was asked).
DEFAULT_HOURS = {"none": 1, "paperwork": 2, "cosmetic": 6, "bolt_on": 4, "electrical": 6,
                 "clutch": 8, "engine_top_end": 14, "transmission_replacement": 12,
                 "unknown_cause": 8, "engine_internal": 30, "engine_replacement": 20,
                 "transmission_internal": 25}
SELL_HOURS = 4            # roadworthy trip, photos, the ad, buyers' visits
EXTRA_JOB_HOURS = 2       # each separate job beyond the first: parts runs, diagnosis

OUT_JOBS = {"engine_internal": "needs work inside the engine",
            "engine_replacement": "needs an engine replacement",
            "transmission_internal": "needs work inside the gearbox"}
NEW_CAR_YEAR = 2019
NEW_CAR_OK_JOBS = {"none", "paperwork", "cosmetic", "bolt_on"}

PREFERRED_MAKES = {"toyota", "lexus", "honda", "mazda", "nissan", "subaru", "mitsubishi",
                   "suzuki", "daihatsu", "isuzu", "infiniti"}
BMW_MIN_YEAR = 2009
HEAD_GASKET_MAKES = {"toyota", "lexus", "honda"}
HEAD_GASKET_RE = re.compile(r"head ?gasket", re.I)

_TRANS = r"\bcvt\b|transmission|gearbox|slipp|shudder|judder|won'?t (?:go into|change) gear"
# (make, model regex, (first year, last year) or None, fault regex, why).
WEAK_SPOTS = [
    ("nissan", r"x-?trail|dualis|qashqai|pulsar|tiida|murano|juke|altima|micra|note|maxima",
     None, _TRANS, "Nissan CVT: a gearbox fault on these is usually a failing Jatco CVT"),
    ("mitsubishi", r"lancer|asx|outlander", (2007, 2021), _TRANS,
     "Mitsubishi CVT: recalled, and replacements run to about $7k"),
    ("nissan", r"navara|pathfinder", (2005, 2016), r"timing chain|chain (?:noise|rattle)|rattl",
     "YD25 timing chain: they stretch and snap, and a new engine is $7-12k"),
    ("toyota", r"hilux|prado|fortuner|hiace|landcruiser", (2005, 2015),
     r"injector|smok|knock|piston|blow-?by",
     "3.0 D-4D: injector trouble here is linked to cracked pistons"),
    ("mazda", r"cx-?5|mazda ?6|\b6\b", (2012, 2018), r"\bdpf\b|particulate|injector",
     "2.2 SkyActiv-D: DPF and injector-seal problems"),
    ("bmw", r".", (2007, 2015), r"timing chain|chain (?:noise|rattle)|rattl",
     "BMW N47/N20 timing chain: on the N47 it is at the back of the engine"),
]
ROTARY_RE = re.compile(r"\brx-?[78]\b|\brotary\b|\brenesis\b|\b13b\b", re.I)
# Motorbikes from makes that also build cars (Honda, Suzuki, BMW): the make
# whitelist lets them through, so catch them by model name.
MOTORBIKE_RE = re.compile(
    r"\b(cbr\w*|cbf\w*|cb ?\d{3,4}\w*|vfr\w*|vtr\w*|crf\w*|xr ?\d{3}\w*|blackbird|goldwing|"
    r"gold wing|africa twin|gsx\w*|hayabusa|bandit|v-?strom|drz\w*|dr-z\w*|s ?1000 ?rr|"
    r"r ?1[12]\d0 ?gs\w*|f ?[78]\d0 ?gs|k ?1[236]00\w*|gs adventure)\b", re.I)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def half_rate() -> float:
    """Cautious profit per hour that earns half the profit points. The curve
    keeps rising past it, so a better hourly rate always ranks higher."""
    return max(1.0, _env_float("FIXER_HALF_RATE", 200))


def other_brand_penalty() -> float:
    return _env_float("FIXER_OTHER_BRAND_PENALTY", 20)


def _make(listing) -> str:
    from .fixers import make_of
    return ((make_of(listing) if listing is not None else None) or "").strip().lower()


def is_preferred(listing) -> bool:
    make = _make(listing)
    if make in PREFERRED_MAKES:
        return True
    return make == "bmw" and (listing.year or 0) >= BMW_MIN_YEAR


def is_motorbike(listing) -> bool:
    return bool(MOTORBIKE_RE.search(f"{listing.title or ''} {listing.model or ''}"))


def is_rotary(listing) -> bool:
    return _make(listing) == "mazda" and bool(
        ROTARY_RE.search(f"{listing.title or ''} {listing.model or ''}"))


def fault_text(data: dict) -> str:
    parts = [str(data.get("fault_summary") or "")]
    for r in data.get("repairs") or []:
        if isinstance(r, dict) and r.get("basis") != "routine":
            parts += [str(r.get("item") or ""), str(r.get("evidence") or "")]
    return " ".join(parts)


def weak_spot(data: dict, listing) -> str | None:
    if listing is None:
        return None
    make = _make(listing)
    model_text = f"{listing.model or ''} {listing.title or ''}"
    faults = fault_text(data)
    manual = "manual" in str(listing.transmission or "").lower()
    for wmake, model_re, years, fault_re, why in WEAK_SPOTS:
        if make != wmake or not re.search(model_re, model_text, re.I):
            continue
        if years and listing.year and not years[0] <= listing.year <= years[1]:
            continue
        if fault_re is _TRANS and manual:
            continue                       # a manual has no CVT to fail
        if re.search(fault_re, faults, re.I):
            return why
    return None


def ruled_out(data: dict, listing) -> str | None:
    """Why the owner would never take this one on, or None."""
    job = data.get("job_type")
    if job in OUT_JOBS:
        return OUT_JOBS[job]
    if listing is None:
        return None
    if is_rotary(listing):
        return "rotary engine: worn apex seals mean a rebuild worth more than the car"
    if is_motorbike(listing):
        return "a motorbike, not a car"
    make = _make(listing)
    if HEAD_GASKET_RE.search(fault_text(data)) and make not in HEAD_GASKET_MAKES:
        return "head gasket on a " + (make.title() or "car") + " (only Toyota or Honda)"
    if (listing.year or 0) >= NEW_CAR_YEAR and job and job not in NEW_CAR_OK_JOBS:
        return f"{JOB_LABEL.get(job, job)} on a {listing.year} car (simple jobs only from {NEW_CAR_YEAR})"
    return weak_spot(data, listing)


def work_hours(data: dict) -> float:
    lo, hi = data.get("work_hours_low"), data.get("work_hours_high")
    nums = [float(v) for v in (lo, hi) if isinstance(v, (int, float)) and not isinstance(v, bool)]
    hours = (sum(nums) / len(nums)) if nums else DEFAULT_HOURS.get(data.get("job_type"), 6)
    jobs = data.get("job_count")
    extra = max(0, int(jobs) - 1) if isinstance(jobs, (int, float)) and not isinstance(jobs, bool) else 0
    return max(0.5, hours) + EXTRA_JOB_HOURS * extra


def score(data: dict, profit: float | None, listing=None) -> tuple[float, dict]:
    """(0-100 score, parts). ``profit`` is the cautious profit in dollars at
    the asking price (or the current bid for an auction lot).

        profit per hour  0-75   cautious profit / (work + selling hours):
                                75 * rate / (rate + FIXER_HALF_RATE), so $200/h
                                earns 37.5 and more always ranks higher; scaled
                                down under $800 (too little to be worth selling)
        risk             0-15   hidden-damage risk low 15, medium 8, high 0
        grounded resale  0-10   resale from real comparables 10, a guess 0
        cause unknown    -15
        other brand      -20    not Japanese / BMW 2009+ (FIXER_OTHER_BRAND_PENALTY)
        ruled out        0      the owner's limits or a known weak spot
    """
    parts = {"profit": profit, "hours": None, "rate": None, "notes": [], "out": None}
    if not isinstance(data, dict):
        return 0.0, parts
    hours = work_hours(data)
    parts["hours"] = round(hours, 1)
    p = profit if profit is not None else 0.0
    rate = p / (hours + SELL_HOURS)
    parts["rate"] = round(rate)
    curve = rate / (rate + half_rate()) if rate > 0 else 0.0
    pts = 75 * curve * max(0.0, min(1.0, p / 800))
    pts += {"low": 15, "medium": 8}.get(data.get("hidden_damage_risk"), 0)
    pts += 10 if data.get("resale_basis") == "comparables" else 0
    if data.get("job_type") == "unknown_cause":
        pts -= 15
        parts["notes"].append("cause unknown: -15")
    if listing is not None and not is_preferred(listing):
        pen = other_brand_penalty()
        pts -= pen
        parts["notes"].append(f"{(_make(listing) or 'unknown make').title()}: -{pen:.0f}")
    out = ruled_out(data, listing) or unpriced(data)
    if out:
        parts["out"] = out
        pts = 0.0
    return round(max(0.0, min(100.0, pts)), 1), parts


NO_PRICES = "no real asking prices to compare it against, so its resale would be a guess"


def unpriced(data: dict) -> str | None:
    """A car with no comparable listings: its resale (so its profit) would
    come from the model's memory, not today's market. The owner doesn't trust
    that, so it isn't a prospect. Judged on the comparables the code actually
    found (``_computed.comps_n``, set when the analysis is recorded) as well as
    the model's own ``resale_basis``."""
    comp = data.get("_computed") if isinstance(data.get("_computed"), dict) else {}
    if data.get("resale_basis") == "model_estimate" or ("comps_n" in comp and not comp["comps_n"]):
        return NO_PRICES
    return None


def cautious(lo: float | None, hi: float | None) -> float | None:
    """Two-thirds of the way to the worst case: the model's resale guesses run
    high, and the best case is the one that rarely happens."""
    if lo is None and hi is None:
        return None
    if lo is None or hi is None:
        return lo if hi is None else hi
    return (2 * lo + hi) / 3
