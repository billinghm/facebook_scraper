"""Resolve messy Marketplace titles to a specific car model.

Marketplace search is loose — a search for a Camry returns Aurions, wrecked
parts listings, and anything whose description mentions one. This module scores
every listing against the user's taxonomy (brands → models → keywords) and
sorts each into one of three bands:

    score >= match_threshold   (90)  → assigned automatically
    review_threshold <= score  (80)  → review queue, suggestion recorded
    score <  review_threshold        → ignored, so the queue stays quiet

Matching is a **full rebuild** (see :func:`run_matching`), so a keyword edit can
never leave stale assignments behind. That is why ``match_source='manual'`` is
load-bearing rather than cosmetic: a rebuild skips human decisions entirely.

## Why not token_set_ratio

The obvious choice is ``fuzz.token_set_ratio``, but it fails badly here. It
intersects token *sets* and fuzzy-compares only the leftovers, which produces
two wrong answers on real car titles:

* Misspellings score near zero. ``token_set_ratio("camry", "2012 toyota camrie
  great cond")`` is **29** — "camrie" is simply a different token, so the
  intersection is empty. Catching seller typos is most of the point of fuzzy
  matching, so that alone disqualifies it.
* Multi-word keywords over-fire. ``token_set_ratio("camry v6", "2015 toyota
  camry altise 4cyl")`` is **77** — dangerously close to matching a car that is
  explicitly not a V6, because "camry" alone carries the score.

:func:`keyword_score` fixes both by scoring per token: every token of the
keyword must find a close match among the title's tokens, and the keyword's
score is the **weakest** of those matches. "camry v6" against a 4-cylinder
scores 0 (nothing resembles "v6"), while "camry" against "camrie" scores 73 —
low enough to land in review rather than silently auto-assign.

Because it is token-aware, the same function serves negative keywords safely:
``"van"`` does not fire on ``"advan"`` (75, below the negative threshold),
where ``partial_ratio`` would have returned a false 100.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from rapidfuzz import fuzz
from sqlalchemy.orm import joinedload, selectinload

from .db_instance import db
from .logging_setup import logger
from .models import CarModel, Listing, PartTerm

# A negative keyword silently removes a listing from consideration, so it must
# clear a high bar — a false exclusion loses a real car with no trace.
NEGATIVE_THRESHOLD = 90.0

_MY_CODE = re.compile(r"\bmy\s?\d{2,4}\b")     # "MY15", "MY 2015" build codes
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_WHITESPACE = re.compile(r"\s+")


def normalize(text: str | None) -> str:
    """Lowercase, drop build codes, reduce punctuation to spaces."""
    if not text:
        return ""
    out = _MY_CODE.sub(" ", text.lower())
    out = _NON_ALNUM.sub(" ", out)
    return _WHITESPACE.sub(" ", out).strip()


def _token_best(needle: str, tokens: list[str], token_set: frozenset[str]) -> float:
    """Best fuzzy score for one keyword token against any title token.

    The exact-hit fast path matters: most tokens match exactly, and skipping the
    fuzzy sweep for those is what keeps a full rebuild sub-second.
    """
    if needle in token_set:
        return 100.0
    return max((fuzz.ratio(needle, t) for t in tokens), default=0.0)


def keyword_score(keyword_tokens: list[str], tokens: list[str],
                  token_set: frozenset[str]) -> float:
    """Score one keyword against a title. See the module docstring for why this
    is a per-token minimum rather than a whole-string ratio."""
    if not keyword_tokens or not tokens:
        return 0.0
    return min(_token_best(k, tokens, token_set) for k in keyword_tokens)


# ── Prebuilt taxonomy index ───────────────────────────────────────────────────
@dataclass
class ModelEntry:
    """One CarModel flattened into the plain strings the scorer needs, so a full
    rebuild touches the database once rather than once per listing."""
    model_id: int
    display_name: str
    brand_aliases: list[list[str]]      # each alias pre-tokenized
    positives: list[tuple[str, list[str]]] = field(default_factory=list)
    negatives: list[tuple[str, list[str]]] = field(default_factory=list)
    match_threshold: int = 90
    review_threshold: int = 80
    require_brand: bool = True


@dataclass
class Candidate:
    model_id: int
    display_name: str
    score: float
    keyword: str | None
    band: str                     # 'match' | 'review' | 'none'
    excluded_by: str | None = None    # negative keyword that vetoed this model


def build_index() -> list[ModelEntry]:
    """Load the enabled taxonomy into memory. Requires an app context."""
    models = (
        CarModel.query
        .options(joinedload(CarModel.brand), selectinload(CarModel.keywords))
        .filter(CarModel.enabled.is_(True))
        .all()
    )
    index: list[ModelEntry] = []
    for m in models:
        if m.brand and not m.brand.enabled:
            continue

        positives, negatives = [], []

        # Name variants first: the model's own name plus every alias. A freshly
        # added model therefore matches immediately, and aliases exist so that
        # "MX5" and "MX 5" resolve to an MX-5 despite tokenising differently.
        for alias in m.alias_list:
            norm = normalize(alias)
            if norm:
                positives.append((alias, norm.split()))

        # Then the keywords — trim levels and specifics layered on top.
        seen = {tuple(toks) for _, toks in positives}
        for kw in m.keywords:
            norm = normalize(kw.keyword)
            if not norm:
                continue
            if kw.is_negative:
                negatives.append((kw.keyword, norm.split()))
            elif tuple(norm.split()) not in seen:
                positives.append((kw.keyword, norm.split()))
                seen.add(tuple(norm.split()))

        index.append(ModelEntry(
            model_id=m.id,
            display_name=m.display_name,
            brand_aliases=[normalize(a).split() for a in (m.brand.alias_list if m.brand else [])],
            positives=positives,
            negatives=negatives,
            match_threshold=m.effective_match_threshold,
            review_threshold=m.effective_review_threshold,
            require_brand=m.require_brand,
        ))
    return index


# ── Scoring ───────────────────────────────────────────────────────────────────
def score_text(text: str, index: list[ModelEntry]) -> list[Candidate]:
    """Score one piece of text against every model, best first.

    Returns *all* candidates (including vetoed ones, with ``excluded_by`` set)
    so the /cars test box can explain why something did or didn't match.
    """
    norm = normalize(text)
    tokens = norm.split()
    token_set = frozenset(tokens)

    results: list[Candidate] = []
    for entry in index:
        if entry.require_brand and entry.brand_aliases:
            brand_hit = max(
                (keyword_score(alias, tokens, token_set) for alias in entry.brand_aliases),
                default=0.0,
            )
            if brand_hit < NEGATIVE_THRESHOLD:
                results.append(Candidate(entry.model_id, entry.display_name, 0.0,
                                         None, "none", excluded_by="brand not found"))
                continue

        vetoed = next(
            (raw for raw, toks in entry.negatives
             if keyword_score(toks, tokens, token_set) >= NEGATIVE_THRESHOLD),
            None,
        )
        if vetoed:
            results.append(Candidate(entry.model_id, entry.display_name, 0.0,
                                     None, "none", excluded_by=vetoed))
            continue

        best_score, best_kw = 0.0, None
        for raw, toks in entry.positives:
            s = keyword_score(toks, tokens, token_set)
            if s > best_score:
                best_score, best_kw = s, raw

        if best_score >= entry.match_threshold:
            band = "match"
        elif best_score >= entry.review_threshold:
            band = "review"
        else:
            band = "none"
        results.append(Candidate(entry.model_id, entry.display_name, best_score, best_kw, band))

    results.sort(key=lambda c: c.score, reverse=True)
    return results


# ── Parts vs whole cars ───────────────────────────────────────────────────────
def build_part_index() -> list[tuple[str, list[str]]]:
    """Enabled part phrases, pre-tokenised. Requires an app context."""
    index = []
    for row in PartTerm.query.filter(PartTerm.enabled.is_(True)).all():
        norm = normalize(row.term)
        if norm:
            index.append((row.term, norm.split()))
    return index


def part_match(title: str, part_index: list[tuple[str, list[str]]]) -> str | None:
    """The part phrase found in this TITLE, or None.

    Title only, deliberately. A real car listing says "new brake pads, recent
    timing belt" in its description all the time; scoring that would bury the
    car. A seller who puts the part in the *title* is telling you what the item
    is.
    """
    tokens = normalize(title).split()
    if not tokens:
        return None
    token_set = frozenset(tokens)
    for raw, toks in part_index:
        if keyword_score(toks, tokens, token_set) >= NEGATIVE_THRESHOLD:
            return raw
    return None


def listing_haystack(listing: Listing) -> str:
    """The text a listing is matched on.

    Title plus Facebook's own structured vehicle attributes (present only after
    detail enrichment, and a stronger signal when they are). The description is
    deliberately excluded — sellers write "drives better than a Corolla", which
    would match the wrong model.
    """
    parts = [listing.title, listing.make, listing.model, listing.variant]
    return " ".join(p for p in parts if p)


def score_title(text: str) -> list[Candidate]:
    """Convenience wrapper for the UI test box and the CLI. Requires an app context."""
    return score_text(text, build_index())


# ── Full rebuild ──────────────────────────────────────────────────────────────
def run_matching() -> dict:
    """Re-score every listing from scratch and persist the results.

    A rebuild rather than an incremental pass, so editing a keyword can never
    leave a stale assignment behind and schema changes need no data migration.
    Pure CPU string work — no network, sub-second over a few thousand rows.

    Two states are preserved across rebuilds:

    * ``match_source='manual'`` — human decisions are final and never revisited.
    * ``review_state='dismissed'`` — stays dismissed while the matcher keeps
      suggesting the *same* model. If the best candidate changes to a different
      model there is genuinely something new to decide, so it re-queues.
    """
    index = build_index()
    part_index = build_part_index()
    stats = {"scanned": 0, "manual_kept": 0, "auto_matched": 0, "review_pending": 0,
             "dismissed_kept": 0, "unmatched": 0, "parts": 0, "changed": 0}

    if not index:
        logger.warning("run_matching: no enabled models in the taxonomy — nothing to match")

    for listing in Listing.query.all():
        stats["scanned"] += 1

        # Part classification is independent of model matching and applies even
        # to manually-assigned listings — a hand-filed "R33 front bumper" is
        # still a bumper.
        is_part = bool(part_index) and part_match(listing.title or "", part_index) is not None
        if listing.is_part != is_part:
            listing.is_part = is_part
        if is_part:
            stats["parts"] += 1

        if listing.match_source == "manual":
            stats["manual_kept"] += 1
            continue

        before = (listing.car_model_id, listing.review_state, listing.suggested_model_id)

        candidates = score_text(listing_haystack(listing), index)
        best = next((c for c in candidates if c.band in ("match", "review")), None)

        if best is None:
            listing.car_model_id = None
            listing.match_score = None
            listing.matched_keyword = None
            listing.match_source = None
            listing.review_state = None
            listing.suggested_model_id = None
            stats["unmatched"] += 1

        elif best.band == "match":
            listing.car_model_id = best.model_id
            listing.match_score = best.score
            listing.matched_keyword = best.keyword
            listing.match_source = "auto"
            listing.review_state = None
            listing.suggested_model_id = None
            stats["auto_matched"] += 1

        else:  # review band
            already_dismissed = (
                listing.review_state == "dismissed"
                and listing.suggested_model_id == best.model_id
            )
            listing.car_model_id = None
            listing.match_score = best.score
            listing.matched_keyword = best.keyword
            listing.match_source = None
            listing.suggested_model_id = best.model_id
            listing.review_state = "dismissed" if already_dismissed else "pending"
            stats["dismissed_kept" if already_dismissed else "review_pending"] += 1

        if before != (listing.car_model_id, listing.review_state, listing.suggested_model_id):
            stats["changed"] += 1

    db.session.commit()
    logger.info("Matching rebuild complete: %s", stats)
    return stats
