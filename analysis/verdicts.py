"""Claude's stored verdicts on project cars, for the pages.

Read-only: the analysis itself (what is asked, scored and emailed) is
analysis/fixers.py. A row is one listing judged once; what it says about profit
is worked out there in code, not taken from the model.
"""
from __future__ import annotations

from sqlalchemy import func

from ..db_instance import db
from ..models import Listing, ListingAnalysis
from . import fixer_rules, fixers

KINDS = (fixers.KIND, fixers.AUCTION_KIND)
LABEL = {"strong_buy": "Strong buy", "consider": "Consider", "pass": "Pass"}
BAND = {"strong_buy": "band-match", "consider": "band-review", "pass": "band-none"}
SHOW = {"good": ("strong_buy", "consider"), "strong_buy": ("strong_buy",), "pass": ("pass",),
        "all": tuple(fixers.VERDICTS)}


def _json(path: str):
    return func.json_extract(ListingAnalysis.result_json, path)


SORTS = {
    "score": lambda: ListingAnalysis.score.desc().nulls_last(),       # profit for the work
    "profit": lambda: _json("$._computed.score_parts.profit").desc().nulls_last(),
    "newest": lambda: ListingAnalysis.analysed_at.desc(),
    "ending": lambda: Listing.auction_end.asc().nulls_last(),
}


def query(show: str = "good", channel: str = "all", sort: str = "score", ruled_out: bool = False):
    """Judged cars still for sale. A price typed to mean "make an offer" is left out: no
    profit worked out from one means anything."""
    q = (ListingAnalysis.query.join(Listing, Listing.fb_id == ListingAnalysis.listing_id)
         .filter(ListingAnalysis.kind.in_(KINDS), ListingAnalysis.status == "ok", fixers._live_lot(),
                 db.or_(ListingAnalysis.kind == fixers.AUCTION_KIND, Listing.price_is_placeholder.isnot(True)),
                 _json("$.verdict").in_(SHOW.get(show, SHOW["good"])),
                 func.coalesce(_json("$.dummy_price"), "") != "dummy"))
    if not ruled_out:
        q = q.filter(_json("$._computed.score_parts.out").is_(None))
    if channel == "marketplace":
        q = q.filter(ListingAnalysis.kind == fixers.KIND)
    elif channel == "auction":
        q = q.filter(ListingAnalysis.kind == fixers.AUCTION_KIND)
    return q.order_by(SORTS.get(sort, SORTS["score"])(), ListingAnalysis.id.desc())


def for_listing(fb_id: str) -> dict | None:
    row = (ListingAnalysis.query.filter(ListingAnalysis.listing_id == fb_id, ListingAnalysis.kind.in_(KINDS),
                                        ListingAnalysis.status == "ok")
           .order_by(ListingAnalysis.analysed_at.desc()).first())
    return view(row) if row else None


def _usd(value: float) -> str:
    return f"{'−' if value < 0 else ''}${abs(value):,.0f}"


def _range(lo, hi) -> str | None:
    lo, hi = fixers._num(lo), fixers._num(hi)
    if lo is None or hi is None:
        return None
    return _usd(lo) if lo == hi else f"{_usd(lo)} – {_usd(hi)}"


def view(row: ListingAnalysis) -> dict:
    """One verdict, ready to show. Missing figures are None and simply not shown."""
    d, listing = row.result, row.listing
    comp = d.get("_computed") or {}
    parts = comp.get("score_parts") or {}
    auction = row.kind == fixers.AUCTION_KIND
    judged = None if auction else comp.get("price")
    profit, rate = fixers._num(parts.get("profit")), fixers._num(parts.get("rate"))
    hours = fixers._num(parts.get("hours"))
    repairs = [{
        "item": r.get("item"), "cost": _range(r.get("parts_cost_low"), r.get("parts_cost_high")),
        "why": fixers.BASIS_LABEL.get(r.get("basis")), "evidence": r.get("evidence"),
        "difficulty": str(r.get("difficulty") or "").replace("_", " "),
    } for r in d.get("repairs") or [] if isinstance(r, dict)]
    if comp.get("rego"):
        repairs.append({"item": "Registration, " + fixers.REGO_LABEL, "cost": _range(*comp["rego"]),
                        "why": "unregistered", "evidence": None, "difficulty": ""})
    return {
        "listing": listing, "auction": auction,
        "verdict": d.get("verdict"), "label": LABEL.get(d.get("verdict"), "Judged"),
        "band": BAND.get(d.get("verdict"), "band-none"),
        "score": None if row.score is None else round(row.score),
        "profit": None if profit is None else _usd(profit), "loss": profit is not None and profit < 0,
        "rate": None if rate is None else _usd(rate),
        "hours": None if hours is None else round(hours + fixer_rules.SELL_HOURS),
        "job": fixer_rules.JOB_LABEL.get(d.get("job_type")),
        "repair_cost": _range(comp.get("repair_low", d.get("repair_cost_low")), comp.get("repair_high", d.get("repair_cost_high"))),
        "resale": _range(d.get("resale_low"), d.get("resale_high")),
        "resale_guess": d.get("resale_basis") != "comparables", "comps": comp.get("comps_n") or 0,
        "max_bid": _usd(comp["max_bid"]) if auction and comp.get("max_bid") is not None else None,
        "break_even": _usd(comp["break_even_worst"]) if auction and comp.get("break_even_worst") is not None else None,
        "risk": d.get("hidden_damage_risk"), "confidence": d.get("confidence"),
        "fault": d.get("fault_summary"), "summary": d.get("summary"), "repairs": repairs,
        "flags": [str(f) for f in (d.get("red_flags") or []) + (d.get("trust_flags") or [])],
        "notes": parts.get("notes") or [], "out": parts.get("out"),
        # The asking price has moved since: the profit above was worked out on the old one
        "judged_price": (_usd(judged) if judged is not None and listing.price_amount is not None
                         and judged != listing.price_amount else None),
        "analysed_at": row.analysed_at, "model": row.model,
    }
