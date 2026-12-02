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

import math
import re
from dataclasses import dataclass, field

from rapidfuzz import fuzz
from sqlalchemy.orm import joinedload, selectinload

from .db_instance import db
from .logging_setup import logger
from .models import (CarModel, CategoryExclusion, Listing, PartTerm,
                     SearchCategory, place_key)

# A negative keyword silently removes a listing from consideration, so it must
# clear a high bar — a false exclusion loses a real car with no trace.
NEGATIVE_THRESHOLD = 90.0

_MY_CODE = re.compile(r"\bmy\s?\d{2,4}\b")     # "MY15", "MY 2015" build codes
# Apostrophes are DELETED, not spaced. Every other punctuation mark separates
# words, but an apostrophe sits inside one: spacing it turns "won't" into the
# tokens ["won", "t"], and that stray "t" then has to find a match of its own.
# "won't start" scored 40 against "wont start" — the same phrase, spelled the
# way half of Marketplace spells it. Both curly and straight forms, because
# phones autocorrect to the curly one.
_APOSTROPHE = re.compile(r"[’ʼ']")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_WHITESPACE = re.compile(r"\s+")


def normalize(text: str | None) -> str:
    """Lowercase, drop build codes, drop apostrophes, punctuation to spaces."""
    if not text:
        return ""
    out = _MY_CODE.sub(" ", text.lower())
    out = _APOSTROPHE.sub("", out)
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


# Multi-word category phrases need LOCALITY, which keyword_score deliberately
# ignores. Scored against "no work needed, rego till 2027", the term "no rego"
# earns a perfect 100 under a per-token minimum: both tokens really are present,
# four words apart, in a listing that means the exact opposite.
#
# Model keywords get away with this because they are names — "camry" and "v6"
# scattered through a title still describe one car. Category terms are phrases
# about condition, where the words only mean anything together.
#
# So a phrase is scored inside a sliding window of its own length plus one word
# of slack. The slack lets "needs work" still match "needs some work"; one more
# word of it would let "no ... rego" back in, which is why it is exactly one.
PHRASE_SLACK = 1


def phrase_score(term_tokens: list[str], tokens: list[str],
                 token_set: frozenset[str], threshold: float) -> float:
    """Locality-aware score for one phrase, with a cheap reject up front.

    ``keyword_score`` over the whole haystack is an upper bound on any window's
    score — a window is a subset of the tokens, so no window can beat it. Terms
    that fail there (the overwhelming majority on any given listing) cost one
    pass and never touch the sliding window.
    """
    upper = keyword_score(term_tokens, tokens, token_set)
    if upper < threshold or len(term_tokens) == 1:
        return upper

    width = len(term_tokens) + PHRASE_SLACK
    best = 0.0
    for start in range(max(1, len(tokens) - width + 1)):
        window = tokens[start:start + width]
        score = keyword_score(term_tokens, window, frozenset(window))
        if score > best:
            best = score
            if best >= 100.0:
                break
    return best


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


# ── Placeholder prices ────────────────────────────────────────────────────────
# Marketplace insists on a price, so a seller who wants offers types a token
# one: $1, $1234, $12345, $0, or an absurd $10,000,000. About 7% of the corpus.
# These mean "ask me" and must be neither compared nor filtered as numbers — a
# $1 non-runner is exactly what a fixer hunt is for, and a price floor that
# dropped it would be wrong. Rebuilt onto Listing.price_is_placeholder by
# run_matching, alongside is_part.
_PLACEHOLDER_MIN_REAL = 20          # no car sells for less
_PLACEHOLDER_MAX_REAL = 500_000     # nothing that sells for more is on Marketplace


def is_placeholder_price(amount: float | None) -> bool:
    """True for the token prices sellers type to mean "make me an offer".

    None → False: an unknown price is its own state and callers already treat
    it as "not held against the listing".
    """
    if amount is None:
        return False
    if amount < _PLACEHOLDER_MIN_REAL or amount > _PLACEHOLDER_MAX_REAL:
        return True
    if amount != int(amount):
        return False
    digits = str(int(amount))
    if digits == "999":          # also a genuine price; the fixer report's model decides
        return False
    if len(digits) >= 3 and len(set(digits)) == 1:            # 111, 5555, 99999
        return True
    # 1..n in any order: 123, 1234, 12345, and the dodges 1243, 4321.
    if len(digits) >= 3 and "".join(sorted(digits)) == "123456789"[:len(digits)]:
        return True
    # A run from anywhere, up or down: 3456, 5678, 8765. Four digits or more,
    # since $567 or $789 could be meant.
    if len(digits) >= 4 and (digits in "123456789" or digits in "987654321"):
        return True
    return False


# ── Categories ────────────────────────────────────────────────────────────────
# The second axis. A model asks "is this a Camry?"; a category asks "is this the
# kind of thing I want?" — so the text it reads, and the rule for negatives, both
# differ from model matching on purpose. See category_haystack.
@dataclass
class CategoryEntry:
    """One SearchCategory flattened into plain strings, mirroring ModelEntry."""
    category_id: int
    name: str
    positives: list[tuple[str, list[str]]] = field(default_factory=list)
    negatives: list[tuple[str, list[str]]] = field(default_factory=list)
    threshold: int = 90
    excluded_model_ids: set[int] = field(default_factory=set)
    min_price: int | None = None
    max_price: int | None = None
    exclude_parts: bool = True
    # False: a listing that is a statutory write-off is not admitted. See
    # is_statutory_write_off.
    allow_statutory_wo: bool = False
    # Geography. A local category (pinned to an anchor) admits only listings
    # whose "City, STATE" label it has learned or been given — see
    # CategoryPlace. An empty set on a pinned category admits nothing, which is
    # the right answer before its first sweep has taught it any towns.
    geo_gated: bool = False
    places: frozenset[str] = frozenset()
    # The pinned anchor and the radius around it, for admitting NON-Facebook
    # listings (auction lots) by distance. None on a category that isn't pinned.
    anchor: tuple[float, float] | None = None
    radius_km: float | None = None

    def admits_auction_lot(self, lat: float | None, lng: float | None, place: str) -> bool:
        """Geography gate for a listing that did not come from Facebook.

        DEPARTURE from the Facebook rule (``place in self.places``): a place
        label is only evidence of "inside the radius" because Facebook applied
        that radius server-side to the search that returned it. An auction
        adapter filters by state at best, so a label proves nothing, and the
        yard's own coordinates are the better data anyway. So: haversine from
        the lot to the anchor against the category's radius. A lot with no
        coordinates is NOT admitted — an unknown yard fails closed. Only a
        place-gated category with no anchor (hand-typed places on a national
        category) falls back to the label.
        """
        if self.anchor is None or self.radius_km is None:
            return place in self.places
        if lat is None or lng is None:
            return False
        return haversine_km(self.anchor[0], self.anchor[1], lat, lng) <= self.radius_km


# "Statutory write-off" however sellers and auction sites abbreviate it: "stat
# write off", "stat. w/o", "statutory wovr", "Statutory Write-Off". Deliberately
# NOT "repairable write-off", "WOVR" alone or "written off": those can be put
# back on the road, which is what the owner buys cars for.
_STATUTORY_WO = re.compile(
    r"\bstat(?:utory)?\b[\s.\-/]*(?:write[\s\-]*off|writeoff|w[\s/\-]?o\b|wovr)", re.I)
_STATUTORY_FIELD = re.compile(r"\bstat(?:utory)?\b", re.I)
_NEGATED = re.compile(r"\b(?:no|not|never|isn['’]?t|non)(?:\s+(?:been|a|an))*\s+$", re.I)


def is_statutory_write_off(listing) -> bool:
    """True when the listing says the car is a statutory write-off: the
    structured ``wovr`` field (auction lots) names it, or the title or
    description does. A negated mention ("not a statutory write off", "no stat
    write off") does not count."""
    if _STATUTORY_FIELD.search(getattr(listing, "wovr", None) or ""):
        return True
    text = (listing.title or "") + "\n" + (listing.description or "")
    return any(not _NEGATED.search(text[max(0, m.start() - 16):m.start()])
               for m in _STATUTORY_WO.finditer(text))


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in kilometres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(a)))


def build_category_index() -> list[CategoryEntry]:
    """Load the enabled categories into memory. Requires an app context."""
    categories = (
        SearchCategory.query
        .options(selectinload(SearchCategory.terms),
                 selectinload(SearchCategory.places),
                 selectinload(SearchCategory.exclusions).joinedload(CategoryExclusion.brand),
                 selectinload(SearchCategory.exclusions).joinedload(CategoryExclusion.model))
        .filter(SearchCategory.enabled.is_(True))
        .all()
    )

    # Resolved once, so a brand exclusion automatically covers models added to
    # that brand later without the exclusion row needing to be rewritten.
    models_by_brand: dict[int, list[int]] = {}
    for model_id, brand_id in db.session.query(CarModel.id, CarModel.brand_id).all():
        models_by_brand.setdefault(brand_id, []).append(model_id)

    index: list[CategoryEntry] = []
    for cat in categories:
        positives, negatives = [], []
        for term in cat.terms:
            if not term.enabled:
                continue
            norm = normalize(term.term)
            if norm:
                (negatives if term.is_negative else positives).append(
                    (term.term, norm.split()))

        excluded_models: set[int] = set()
        for ex in cat.exclusions:
            if ex.model_id:
                excluded_models.add(ex.model_id)
                source = ex.model
            elif ex.brand_id:
                excluded_models.update(models_by_brand.get(ex.brand_id, ()))
                source = ex.brand
            else:
                continue
            # The alias expansion is the half that does the work. Most cars
            # worth excluding were never added to the taxonomy, so there is no
            # car_model_id to test and only the text catches them.
            for alias in (source.alias_list if source else []):
                norm = normalize(alias)
                if norm:
                    negatives.append((alias, norm.split()))

        index.append(CategoryEntry(
            category_id=cat.id,
            name=cat.name,
            positives=positives,
            negatives=negatives,
            threshold=cat.effective_match_threshold,
            excluded_model_ids=excluded_models,
            min_price=cat.min_price,
            max_price=cat.max_price,
            exclude_parts=cat.exclude_parts,
            allow_statutory_wo=bool(cat.allow_statutory_wo),
            geo_gated=cat.is_local or bool(cat.allowed_place_keys),
            places=cat.allowed_place_keys,
            anchor=((cat.location.latitude, cat.location.longitude)
                    if cat.is_local and cat.location is not None else None),
            radius_km=(cat.effective_radius(cat.location)
                       if cat.is_local and cat.location is not None else None),
        ))
    return index


def category_haystack(listing: Listing) -> str:
    """Title + description — the opposite of :func:`listing_haystack`, on purpose.

    A model is identified by what the car IS, and sellers put that in the title;
    descriptions are excluded there because "drives better than a Corolla" would
    match the wrong model. A category is about the car's CONDITION, and "needs
    work, no rego, been sitting two years" is almost always body text. Excluding
    the description would miss most genuine fixer-uppers.

    Descriptions only exist after detail enrichment, so a listing whose only
    mention is in the body joins its category on a later rematch, not the first.
    """
    return " ".join(p for p in (listing.title, listing.description) if p)


def match_categories(listing: Listing, index: list[CategoryEntry]) -> set[int]:
    """The category ids this listing belongs to.

    Positives are scored against title + description; **negatives against the
    title only**. That asymmetry is the same principle as NEGATIVE_THRESHOLD —
    a veto silently loses a real car, so it must be based on what the listing
    IS, not on a passing mention. Excluding "skyline" should not drop a Corolla
    whose description offers to swap for one.

    Before any text is scored, three cheap gates: parts (a bumper is never a
    project car), geography (a local category admits only the places it has
    learned), and price (a placeholder price counts as unknown, not as cheap).
    """
    title_tokens = normalize(listing.title).split()
    title_set = frozenset(title_tokens)
    body_tokens = normalize(category_haystack(listing)).split()
    body_set = frozenset(body_tokens)

    hits: set[int] = set()
    price = listing.price_amount
    # A placeholder price ($1, $1234) is "make an offer", not a number — treat
    # it exactly like a missing one so the floor doesn't drop a real fixer.
    price_known = price is not None and not listing.price_is_placeholder
    place = place_key(listing.location_text)
    is_auction = listing.is_auction
    statutory = is_statutory_write_off(listing)
    for entry in index:
        # A statutory write-off can never go back on the road, so a repair-and-
        # resell hunt has no use for it. A parts hunt opts out of this.
        if statutory and not entry.allow_statutory_wo:
            continue
        # A parts listing is never a project car, however it is worded. is_part
        # was rebuilt earlier in this same pass, so it is current.
        if entry.exclude_parts and listing.is_part:
            continue
        # Geography, for a local category. Listings arrive from the national
        # model sweeps too, and a Perth Corolla that "needs work" is not a
        # Brisbane fixer. The label is the only geography Facebook gives us.
        if entry.geo_gated:
            if is_auction:
                # Auction lots carry coordinates, not Facebook place labels:
                # admitted by distance from the anchor. See admits_auction_lot.
                if not entry.admits_auction_lot(listing.location_lat,
                                                listing.location_lng, place):
                    continue
            elif place not in entry.places:
                continue
        # The price bounds are part of what the category MEANS, not just a
        # search filter. Listings arrive here from every axis — a $19,000 Soarer
        # found by a car-model sweep would otherwise sit inside a category whose
        # stated ceiling is $8,000. A missing price is not held against a
        # listing: unpriced is unknown, not out of range.
        if price_known:
            # The floor exists to drop "$50 RC car" junk. An auction's current
            # bid is a number still on its way up (a $1 opening bid is the
            # norm), so it says nothing about the lot's worth: floor skipped,
            # ceiling kept (a bid already past the ceiling is out of reach).
            if (entry.min_price is not None and price < entry.min_price
                    and not is_auction):
                continue
            if entry.max_price is not None and price > entry.max_price:
                continue
        if listing.car_model_id and listing.car_model_id in entry.excluded_model_ids:
            continue
        if any(phrase_score(toks, title_tokens, title_set, NEGATIVE_THRESHOLD)
               >= NEGATIVE_THRESHOLD for _, toks in entry.negatives):
            continue
        if any(phrase_score(toks, body_tokens, body_set, entry.threshold)
               >= entry.threshold for _, toks in entry.positives):
            hits.add(entry.category_id)
    return hits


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
    cat_index = build_category_index()
    cat_objects = {c.id: c for c in SearchCategory.query.all()} if cat_index else {}
    stats = {"scanned": 0, "manual_kept": 0, "auto_matched": 0, "review_pending": 0,
             "dismissed_kept": 0, "unmatched": 0, "parts": 0, "placeholder_prices": 0,
             "categorised": 0, "changed": 0}

    if not index and not cat_index:
        logger.warning("run_matching: no enabled models or categories — nothing to match")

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

        # Placeholder prices are a property of the listing, not of either axis,
        # so they are rebuilt here alongside is_part and read by both.
        # Never for an auction lot: its $1 opening bid is a bid, not a token.
        placeholder = (not listing.is_auction
                       and is_placeholder_price(listing.price_amount))
        if listing.price_is_placeholder != placeholder:
            listing.price_is_placeholder = placeholder
        if placeholder:
            stats["placeholder_prices"] += 1

        if listing.match_source == "manual":
            # Model assignment is final, but the loop continues: parts and
            # categories are orthogonal to it and still need rebuilding.
            stats["manual_kept"] += 1
            best = before = None
        else:
            before = (listing.car_model_id, listing.review_state,
                      listing.suggested_model_id)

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

            if before != (listing.car_model_id, listing.review_state,
                          listing.suggested_model_id):
                stats["changed"] += 1

        # Category membership last: an exclusion tests the RESOLVED
        # car_model_id, so it can only be evaluated once model assignment above
        # has settled.
        if cat_index:
            wanted = match_categories(listing, cat_index)
            if wanted != {c.id for c in listing.categories}:
                listing.categories = [cat_objects[cid] for cid in sorted(wanted)
                                      if cid in cat_objects]
                stats["changed"] += 1
            # Listings in at least one category, not total memberships — the
            # useful number is "how much of the corpus did the categories claim".
            stats["categorised"] += bool(wanted)

    db.session.commit()
    logger.info("Matching rebuild complete: %s", stats)
    return stats
