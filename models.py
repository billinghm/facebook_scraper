"""Schema for the Marketplace scraper.

Three groups of tables:

* **Taxonomy** (``CarBrand`` → ``CarModel`` → ``ModelKeyword``) — user-managed
  in the UI. Drives *what* gets searched (``CarModel.search_term``) and *how*
  results are classified (the keywords). See matcher.py.
* **Scrape targets + state** (``SearchLocation``, ``ScanState``,
  ``CategoryScanState``, ``CategoryPlace``) — the coverage anchors, the
  round-robin bookkeeping that keeps a growing taxonomy inside a fixed per-run
  request budget, and the towns a local category has learned it covers.
* **Data** (``Listing``, ``ListingPhoto``, ``PriceHistory``) — what we found.
  Nothing here is ever deleted; listings that disappear flip ``is_active``.
* **Pricing** (``PriceSnapshot``, ``CompSearch``) — resale-price bookkeeping for
  pricing.py: dated market statistics that outlive the listings they came from,
  and a record of which make/models were already searched for comparables.
"""
import json
import os
from datetime import datetime, timezone

from sqlalchemy.ext.hybrid import hybrid_property

from .db_instance import db, BIND_KEY

# Global classification bands, overridable per CarModel. A listing scoring at or
# above MATCH is auto-assigned; between REVIEW and MATCH it goes to the review
# queue; below REVIEW it is ignored entirely so the queue stays quiet.
# Facebook's category id for vehicles, observed on real listings ("2005 Mazda
# MX-5" and friends). Measured against a 4,772-listing corpus gathered by
# unscoped searches, only 52% carried it: the rest were parts, Hot Wheels
# models, hire ads and club caps.
VEHICLE_CATEGORY_ID = "807311116002614"
# Facebook's "Vehicle Parts & Accessories" category. Verified by search: a
# `commerce_search_and_rp_category_id` of [vehicles, parts] returned 20 vehicles
# and 4 parts listings for "mx5" around Brisbane, so the field takes several ids.
PARTS_CATEGORY_ID = "757715671026531"

# What a SearchCategory's searches are scoped to on Facebook's side. "vehicles"
# is the original, car-only behaviour and the default for everything.
FB_SCOPES = ("vehicles", "vehicles_parts", "all")

DEFAULT_MATCH_THRESHOLD = int(os.environ.get("FB_MATCH_THRESHOLD", 90))
DEFAULT_REVIEW_THRESHOLD = int(os.environ.get("FB_REVIEW_THRESHOLD", 80))


def fb_category_ids_for(scope: str | None) -> list[str]:
    """Map a ``SearchCategory.fb_scope`` to the ids sent to Facebook."""
    if scope == "vehicles_parts":
        return [VEHICLE_CATEGORY_ID, PARTS_CATEGORY_ID]
    if scope == "all":
        return []
    return [VEHICLE_CATEGORY_ID]


TOKEN_BID_BELOW = 50


def is_token_auction_price(kind: str | None, price: float | None) -> bool:
    """True when an auction "price" is just where bidding starts, not a number
    that says anything about the car: a starting or current bid under $50
    ($1 opening bids are the norm), or a starting bid of exactly $1,000 (a
    placeholder some houses use). Such a figure is never stored as the lot's
    price, so no price sort, price filter or category ceiling can mistake the
    lot for cheap."""
    if price is None or kind not in ("starting", "current_bid"):
        return False
    return price < TOKEN_BID_BELOW or (kind == "starting" and price == 1000)


def auction_price_text(kind: str | None, price: float | None) -> str:
    """The price as an auction card shows it: "bid $1,200", "buy now $3,000",
    "no bids", "starting bid" (an opening bid that means nothing). Stored in
    ``formatted_price`` so every existing place that shows a price shows the
    honest one."""
    if is_token_auction_price(kind, price):
        return "starting bid"
    if price is None:
        return "no price" if kind in ("guide", "sold") else "no bids"
    label = {"current_bid": "bid", "buy_now": "buy now", "starting": "starting bid",
             "guide": "guide", "sold": "sold"}.get(kind or "", "")
    amount = f"${price:,.0f}"
    return f"{label} {amount}" if label else amount


def utcnow() -> datetime:
    """Naive UTC, matching how the rest of the portal stores timestamps."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def place_key(label: str | None) -> str:
    """Case- and whitespace-insensitive form of a "City, STATE" label, so that
    "Brisbane, QLD" and "brisbane,qld" are the same place. This is the only
    geography a listing has — Facebook returns no coordinates per listing."""
    return " ".join((label or "").replace(",", ", ").lower().split())


# Columns added after the first release. SQLAlchemy's create_all() only creates
# missing TABLES, never missing columns, so an existing database needs these
# added explicitly. Same approach as nexus_chat's add_column_if_missing.
_ADDED_COLUMNS = [
    ("comp_search", "kind", "TEXT DEFAULT 'for_sale'"),
    ("car_model", "aliases", "TEXT DEFAULT ''"),
    ("car_model", "search_with_brand", "BOOLEAN DEFAULT 1"),
    ("listing", "is_part", "BOOLEAN DEFAULT 0"),
    ("listing", "found_via_category_id", "INTEGER"),
    ("listing", "seller_join_time", "DATETIME"),
    ("listing", "seller_rating", "FLOAT"),
    ("listing", "seller_rating_count", "INTEGER"),
    ("listing", "seller_ratings_private", "BOOLEAN"),
    ("listing", "fb_category_id", "VARCHAR"),
    ("listing", "price_is_placeholder", "BOOLEAN DEFAULT 0"),
    ("listing", "last_checked_at", "DATETIME"),
    ("listing", "login_wall_at", "DATETIME"),
    ("search_category", "location_id", "INTEGER"),
    ("search_category", "radius_km", "INTEGER"),
    ("search_category", "exclude_parts", "BOOLEAN DEFAULT 1"),
    ("search_category", "fb_scope", "VARCHAR NOT NULL DEFAULT 'vehicles'"),
    ("search_category", "allow_statutory_wo", "BOOLEAN NOT NULL DEFAULT 0"),
    # Auction sources. Existing rows are all Marketplace, so the default is the
    # backfill: SQLite applies it to every row already in the table.
    ("listing", "source", "VARCHAR NOT NULL DEFAULT 'facebook'"),
    ("listing", "auction_end", "DATETIME"),
    ("listing", "price_kind", "VARCHAR"),
    ("listing", "damage", "VARCHAR"),
    ("listing", "wovr", "VARCHAR"),
    ("listing", "driveable", "BOOLEAN"),
    ("listing", "starts", "BOOLEAN"),
    ("listing", "has_keys", "BOOLEAN"),
    ("listing", "market_price", "FLOAT"),
    ("listing", "market_low", "FLOAT"),
    ("listing", "market_confidence", "VARCHAR"),
    ("listing", "market_n", "INTEGER"),
    # Place geography: how far a learned place is from its category's anchor,
    # whether the geocoder switched it off, and whether the user has since
    # overruled that (after which automation never touches it again).
    ("category_place", "distance_km", "FLOAT"),
    ("category_place", "auto_disabled", "BOOLEAN NOT NULL DEFAULT 0"),
    ("category_place", "user_override", "BOOLEAN NOT NULL DEFAULT 0"),
]

# ALTER TABLE ADD COLUMN cannot create an index, and create_all() skips tables
# that already exist, so an indexed column added later needs its index made by
# hand. Names match what SQLAlchemy generates for ``index=True``.
_ADDED_INDEXES = [
    ("ix_listing_source", "listing", "source"),
]

# When a listing is marked below market (Listing.below_market)
BADGE_CONFIDENCE = ("high", "medium")
BADGE_MIN, BADGE_FLOOR = 0.10, 0.40

SOURCE_FACEBOOK = "facebook"
# Display names for the ``Listing.source`` filter and badges.
SOURCE_LABELS = {
    "facebook": "Facebook",
    "pickles": "Pickles",
    "manheim": "Manheim",
    "grays": "Grays",
    "slattery": "Slattery",
}
# What a price on an auction lot MEANS. None of these is an asking price.
PRICE_KIND_LABELS = {
    "current_bid": "current bid",
    "buy_now": "buy now",
    "starting": "starting bid",
    "guide": "guide price",
    "sold": "sold price",
}

# Seed dictionary for the parts/car split, loadable from the Cars page.
#
# Chosen for PRECISION, not coverage. The obvious nouns are traps: "door"
# appears in "4 door sedan", "turbo" in "GTR Turbo", "wheel" in "alloy wheels
# included", "seat" in "leather seats", "engine" in "engine rebuilt" — all
# whole cars. So bare nouns are avoided in favour of compounds that essentially
# only occur when the item IS the part. Edit the list in the UI; a term that
# turns out to over-fire is one click to remove.
DEFAULT_PART_TERMS = [
    # Explicitly-parts listings. Note what's NOT here: "wrecking", "wrecker",
    # "dismantling", "part out". A car being wrecked is still a whole car you
    # could buy — those belong in the car category, not the parts one.
    # Bare "parts" and "cluster" earn their place: "R33 Skyline Parts" and
    # "R33 gtst cluster" are both obviously parts listings, and neither word
    # shows up in a whole-car title the way "door" or "turbo" does.
    "parts", "parts only", "parts available", "spare parts", "cluster",
    # body panels
    "bumper", "bumper bar", "bonnet", "guard", "quarter panel", "tailgate",
    "boot lid", "door skin", "door trim", "door handle", "door card",
    "grille", "spoiler", "side skirt", "mud flap", "wheel arch",
    # glass + lights
    "windscreen", "window regulator", "quarter glass", "headlight", "head light",
    "tail light", "taillight", "indicator lens", "fog light", "light surround",
    # interior
    "front seats", "rear seats", "seat rail", "dash pad", "dashboard trim",
    "steering wheel", "gear knob", "gear shifter", "centre console",
    "instrument cluster", "gauge cluster", "roof lining", "headliner",
    "seat belt", "sun visor", "floor mats", "boot liner",
    # engine + driveline
    "engine only", "gearbox only", "cylinder head", "engine block", "sump",
    "timing belt", "timing chain", "head gasket", "inlet manifold",
    "exhaust manifold", "turbo charger", "turbocharger", "intercooler",
    "radiator", "alternator", "starter motor", "fuel pump", "injectors",
    "coil pack", "coil packs", "spark plugs", "throttle body", "wiring loom",
    "engine loom", "ecu", "clutch kit", "flywheel", "tail shaft", "drive shaft",
    "cv joint", "differential", "diff centre", "transfer case",
    # suspension, brakes, wheels
    "shock absorber", "shock absorbers", "strut assembly", "coilover",
    "coilovers", "control arm", "sway bar", "leaf spring", "brake caliper",
    "brake rotor", "brake disc", "brake pads", "wheel bearing", "hub assembly",
    "rims", "mag wheels", "tyres", "tires", "spare wheel", "beadlock",
    # accessories / misc
    "roof rack", "tow bar", "bull bar", "nudge bar", "seat covers",
    "floor liner", "car cover", "number plate", "key fob", "badge set",
]

# Starter category, loadable from the Categories page. Mirrors
# DEFAULT_PART_TERMS: opinionated, immediately useful, and one click to edit.
#
# This is the definition of the fixer hunt: cars around Brisbane with something
# wrong with them, cheap enough to buy, repair and sell on. Three decisions are
# encoded here rather than left to the UI defaults:
#
# * It is LOCAL. Pinned to the Brisbane anchor with its own radius, so its
#   searches never leave town, and the towns Facebook returns for those
#   searches become the places it admits — see CategoryPlace.
# * Parts are excluded. A bumper that "needs work" is still a bumper.
# * The split between "search" and "match" is the budget decision, but a local
#   category changes the arithmetic: each searched term costs ONE query per
#   rotation instead of one per anchor, so the searched list can be generous.
DEFAULT_CATEGORIES = [
    {
        "name": "Fixer Cars",
        "notes": "",
        "anchor": "Brisbane",
        "radius_km": 75,
        "exclude_parts": True,
        # A floor as well as a ceiling: without one, "R.C CAR PROJECT" at $50 is
        # a perfectly good match for "project car". Placeholder prices ($1,
        # $1234) are treated as unknown rather than out of range.
        "min_price": 300,
        "max_price": 10000,
        # Searched AND matched. Facebook matches these against descriptions as
        # well as titles, so a phrase only ever written in body text still finds
        # cars. One query each per rotation, from the one anchor.
        "search": [
            "needs work", "project car", "mechanics special", "not running",
            "non runner", "wont start", "no rego", "unregistered",
            "needs repair", "needs tlc", "hail damage", "head gasket",
            "sold as is", "spares or repairs",
        ],
        # Match-only. Free, so be liberal — these mine the listings that the
        # searches above (and every car-model sweep) already dragged in. Multi-
        # word on purpose: single words like "damage" and "rust" fire on "no
        # damage" and "no rust", which describe the opposite car.
        "match": [
            # needs something
            "needs some work", "needs a bit of work", "needs a little work",
            "needs love", "needs some love", "needs attention", "needs a service",
            "needs fixing", "needs repairs", "needs a mechanic", "needs battery",
            "needs a battery", "flat battery", "dead battery", "needs tyres",
            "needs brakes", "needs clutch", "needs a clutch", "needs gearbox",
            "needs motor", "needs engine", "needs rego", "needs rwc",
            "needs roadworthy", "needs safety certificate", "needs towing",
            "needs to be towed", "tow away", "must be towed", "bring a trailer",
            "trailer required",
            # doesn't go
            "doesnt start", "does not start", "will not start", "not starting",
            "no start", "doesnt run", "does not run", "not driving",
            "not drivable", "undriveable", "non-runner", "turns over",
            "cranks but", "wont turn over", "no spark", "no compression",
            "been sitting", "sitting for", "hasnt been started", "hasnt run",
            "not been started", "starts and runs rough", "runs rough",
            "rough idle", "misfire", "misfiring", "overheating", "overheats",
            "runs hot",
            # known faults
            "blown motor", "blown engine", "blown head gasket", "cracked head",
            "engine trouble", "engine issue", "engine issues", "engine problem",
            "engine problems", "engine light", "check engine light",
            "gearbox trouble", "gearbox issue", "gearbox issues",
            "gearbox problem", "transmission trouble", "transmission issue",
            "transmission problem", "transmission slipping", "clutch slipping",
            "mechanical issue", "mechanical issues", "mechanical problems",
            "oil leak", "coolant leak", "rust repairs", "surface rust",
            "rust spots", "rust bubbles", "rusted out", "cracked windscreen",
            "cracked windshield",
            # damage
            "hail damaged", "storm damage", "accident damage", "panel damage",
            "front end damage", "rear end damage", "written off",
            "repairable write off", "repairable writeoff", "wovr",
            # registration
            "not roadworthy", "no roadworthy", "no rwc", "unroadworthy",
            "no safety certificate", "rego expired", "expired rego",
            "out of rego", "unreg",
            # the honest ones
            "easy fix", "rebuildable", "restoration project",
            "unfinished project", "half finished", "barn find",
            "handyman special", "as is where is", "selling as is",
            "sell as is", "no warranty",
        ],
        # Negatives veto on the TITLE. Three kinds: not a car for sale at all,
        # not a whole car, and the car-people tax — models whose broken
        # examples still sell for enthusiasm rather than condition. Statutory
        # write-offs are here because they can never be re-registered in
        # Australia, so there is nothing to flip.
        "negative": [
            # not for sale
            "wtb", "wanted", "wanted to buy", "want to buy", "looking for",
            "looking to buy", "cash waiting", "swap only", "swaps only",
            # not a whole car
            "parts only", "for parts", "wrecking", "wrecker", "dismantling",
            "part out", "parting out", "rolling shell", "bare shell",
            "shell only", "rc car", "remote control", "diecast", "model car",
            # cannot be re-registered
            "statutory write off", "stat write off", "stat wo",
            # the car-people tax
            "skyline", "r32", "r33", "r34", "gtr", "gt-r", "gtst", "gtt",
            "silvia", "s13", "s14", "s15", "180sx", "200sx", "supra", "chaser",
            "soarer", "rx7", "rx-7", "rx8", "rx-8", "mx5", "mx-5", "miata",
            "wrx", "sti", "evo", "lancer evolution", "ae86", "gt86", "brz",
            "type r", "integra", "nsx", "s2000", "350z", "370z", "300zx",
            "celica gt4", "hsv", "maloo", "clubsport",
        ],
    },
]



def ensure_schema() -> list[str]:
    """Idempotently add columns introduced after a database was first created.

    Called from app startup and `tasks.py migrate`. Returns what it added.
    """
    from sqlalchemy import inspect, text
    from sqlalchemy.exc import OperationalError

    applied = []
    engine = db.engines[BIND_KEY]       # not db.engine: inside a host app, that is the host's own database
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    for table, column, ddl in _ADDED_COLUMNS:
        if table not in existing_tables:
            continue        # create_all() will make it with the column present
        if column in {c["name"] for c in inspector.get_columns(table)}:
            continue
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
        except OperationalError:
            # Another gunicorn worker won the race and added it first. Harmless:
            # the column exists either way, which is all this function promises.
            continue
        applied.append(f"{table}.{column}")

    # One-off data step, tied to the column's arrival so a later decision in the
    # UI sticks: the MX-5 Parts hunt wants donor cars, statutory write-offs
    # included (a bonnet and a door don't need a registrable car).
    if "search_category.allow_statutory_wo" in applied:
        try:
            with engine.begin() as conn:
                conn.execute(text(
                    "UPDATE search_category SET allow_statutory_wo = 1 "
                    "WHERE lower(name) = 'mx-5 parts'"))
        except OperationalError:
            pass

    # Indexes for columns added above (only once the column is really there).
    for index, table, column in _ADDED_INDEXES:
        if table in existing_tables and column in {c["name"] for c in inspect(engine).get_columns(table)}:
            try:
                with engine.begin() as conn:
                    conn.execute(text(
                        f"CREATE INDEX IF NOT EXISTS {index} ON {table} ({column})"))
            except OperationalError:
                pass
    return applied


# ── Taxonomy ──────────────────────────────────────────────────────────────────
class CarBrand(db.Model):
    __bind_key__ = BIND_KEY

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String, nullable=False, unique=True)
    # Free-text alternates, one per line. Sellers misspell and abbreviate:
    # "toyta", "VW" for Volkswagen, "Merc" for Mercedes-Benz.
    aliases = db.Column(db.Text, default="")
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=utcnow)

    models = db.relationship(
        "CarModel", back_populates="brand", cascade="all, delete-orphan",
        order_by="CarModel.name",
    )

    @property
    def alias_list(self) -> list[str]:
        """Every string that identifies this brand, including its own name."""
        raw = [self.name] + (self.aliases or "").replace(",", "\n").split("\n")
        return [a.strip().lower() for a in raw if a and a.strip()]

    def __repr__(self):
        return f"<CarBrand {self.name}>"


class CarModel(db.Model):
    """One car the user is hunting for. Doubles as a saved search.

    ``search_term`` is what gets sent to Facebook — deliberately broad, since
    one loose search plus local keyword scoring beats many narrow searches.
    The ``ModelKeyword`` rows do the tightening, and cost nothing at scrape time.
    """
    __bind_key__ = BIND_KEY

    id = db.Column(db.Integer, primary_key=True)
    brand_id = db.Column(
        db.Integer, db.ForeignKey("car_brand.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    name = db.Column(db.String, nullable=False)
    search_term = db.Column(db.String, nullable=False)
    # Alternative spellings of THIS MODEL's name, for matching listing titles —
    # "mx5", "mx 5" for an MX-5. Mirrors CarBrand.aliases.
    #
    # These are needed because tokenisation is literal: "MX-5" becomes the
    # tokens ["mx", "5"], so a title saying "MX5" (one token) scores ~50 and
    # fails. Sellers are wildly inconsistent, and no threshold fixes that —
    # only knowing the alternate spellings does.
    aliases = db.Column(db.Text, default="")
    # Prepend the brand to every search term, so the terms stay short ("mx-5",
    # "miata") instead of repeating "mazda " on each one. Turn off for models
    # whose name already carries the brand, or where it narrows too much.
    search_with_brand = db.Column(db.Boolean, nullable=False, default=True)

    min_price = db.Column(db.Integer)
    max_price = db.Column(db.Integer)
    min_year = db.Column(db.Integer)
    max_year = db.Column(db.Integer)

    # NULL → fall back to the global default.
    match_threshold = db.Column(db.Integer)
    review_threshold = db.Column(db.Integer)
    # Require the brand to appear in the title before any keyword can match.
    # Off for models whose name is unambiguous on its own (nobody writes
    # "Ford Ranger" as just "Ranger" AND means something else).
    require_brand = db.Column(db.Boolean, nullable=False, default=True)
    # Scan-frequency weight for the round-robin sweep. Higher = revisited sooner.
    priority = db.Column(db.Integer, nullable=False, default=1)

    enabled = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=utcnow)

    brand = db.relationship("CarBrand", back_populates="models")
    keywords = db.relationship(
        "ModelKeyword", back_populates="model", cascade="all, delete-orphan",
        order_by="ModelKeyword.keyword",
    )

    __table_args__ = (
        db.UniqueConstraint("brand_id", "name", name="uix_model_brand_name"),
    )

    @property
    def effective_match_threshold(self) -> int:
        return self.match_threshold if self.match_threshold is not None else DEFAULT_MATCH_THRESHOLD

    @property
    def effective_review_threshold(self) -> int:
        return self.review_threshold if self.review_threshold is not None else DEFAULT_REVIEW_THRESHOLD

    @property
    def alias_list(self) -> list[str]:
        """Every spelling that means "this model", including its own name.

        Distinct from :attr:`search_terms` (what Facebook is asked for) and from
        ``ModelKeyword`` (trim levels and exclusions). These only ever say: if a
        title contains this, it's this model.
        """
        raw = [self.name] + (self.aliases or "").replace("\n", ",").split(",")
        seen: set[str] = set()
        out: list[str] = []
        for alias in raw:
            alias = (alias or "").strip()
            if alias and alias.lower() not in seen:
                seen.add(alias.lower())
                out.append(alias)
        return out

    @property
    def search_terms(self) -> list[str]:
        """The queries actually sent to Facebook, one per sweep.

        Comma-separated, because one name is often not enough: an MX-5 is sold
        as a Miata, a Hilux as a HiLux, a VW as a Volkswagen. Each term is its
        own search — Facebook has no OR syntax, so "mx-5, miata" as a single
        string would be searched literally and return nothing useful.

        Distinct from ``ModelKeyword``: terms decide what gets *fetched*,
        keywords decide what the results *are*.
        """
        raw = (self.search_term or "").replace("\n", ",").split(",")
        seen: set[str] = set()
        terms: list[str] = []
        for term in raw:
            term = term.strip()
            if term and term.lower() not in seen:
                seen.add(term.lower())
                terms.append(term)
        if not terms:
            terms = [self.name]

        if self.search_with_brand and self.brand:
            brand = self.brand.name.strip()
            # Don't double it up if a term already names the brand — that would
            # search "Mazda mazda mx-5" and quietly return nothing.
            terms = [t if brand.lower() in t.lower() else f"{brand} {t}" for t in terms]
        return terms

    @property
    def display_name(self) -> str:
        return f"{self.brand.name} {self.name}" if self.brand else self.name

    def __repr__(self):
        return f"<CarModel {self.display_name}>"


class PartTerm(db.Model):
    """A phrase that means the listing is a PART, not a whole car.

    Global rather than per-model: a bumper is a bumper whichever car it came
    off, and maintaining the same fifty phrases on every model would be absurd.

    Matched against the **title only**. Descriptions are useless for this — a
    genuine car listing routinely says "new brake pads, recent timing belt",
    and scoring that as a part would hide the car. A seller putting the part
    name in the title is the actual signal.
    """
    __bind_key__ = BIND_KEY

    id = db.Column(db.Integer, primary_key=True)
    term = db.Column(db.String, nullable=False, unique=True)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=utcnow)

    def __repr__(self):
        return f"<PartTerm {self.term}>"


class ModelKeyword(db.Model):
    """A phrase that identifies (or disqualifies) a listing for its model.

    Negative keywords carry disproportionate weight on Marketplace, which is
    thick with "WRECKING — parts only" and "Camry front seats". One exclusion
    removes a whole junk class that no threshold tuning would.
    """
    __bind_key__ = BIND_KEY

    id = db.Column(db.Integer, primary_key=True)
    model_id = db.Column(
        db.Integer, db.ForeignKey("car_model.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    keyword = db.Column(db.String, nullable=False)
    is_negative = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=utcnow)

    model = db.relationship("CarModel", back_populates="keywords")

    __table_args__ = (
        db.UniqueConstraint("model_id", "keyword", name="uix_keyword_model_text"),
    )

    def __repr__(self):
        sign = "-" if self.is_negative else "+"
        return f"<ModelKeyword {sign}{self.keyword}>"


# ── Category search axis ──────────────────────────────────────────────────────
# The second way to hunt. A CarModel asks "is this a Camry?"; a SearchCategory
# asks "is this the KIND of thing I want?" — so its terms are conditions
# ("needs work", "doesnt start") rather than names, and a listing can sit in
# several categories at once while still resolving to a model. That overlap is
# the whole point: a Corolla that needs work is both, and you want it under both.
listing_categories = db.Table(
    "listing_categories",
    db.Column("listing_id", db.String,
              db.ForeignKey("listing.fb_id", ondelete="CASCADE"), primary_key=True),
    db.Column("category_id", db.Integer,
              db.ForeignKey("search_category.id", ondelete="CASCADE"), primary_key=True),
    # bind_key= (not info=) is what actually selects the metadata — with info=
    # the table lands in the DEFAULT metadata and its foreign key to `listing`
    # cannot resolve, since every model here lives on the facebook_scraper bind.
    bind_key=BIND_KEY,
)


class SearchCategory(db.Model):
    """A themed hunt that isn't a specific car — "Fixer Cars", "Cheap Utes".

    Unlike CarModel, where ``search_term`` is deliberately kept separate from the
    keywords, a category's terms are by default BOTH what gets searched and what
    gets matched: the phrase that finds a fixer-upper is the phrase that
    identifies one. Terms flagged ``search=False`` are match-only, which is how
    you stay liberal with phrasings without buying a search slot for each.

    Membership is rebuilt from scratch by the matcher, exactly like model
    assignment, so adding a term retroactively reclaims every listing already in
    the database that mentions it — including the thousands the model sweeps
    dragged in. A new category mines the existing corpus before it scrapes once.
    """
    __bind_key__ = BIND_KEY

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String, nullable=False, unique=True)
    # Free text shown on the categories page — what this hunt is actually for.
    notes = db.Column(db.Text, default="")

    # Part of what the category MEANS, applied in two places: passed to Facebook
    # so out-of-range listings are never fetched, and enforced by the matcher so
    # a listing arriving from some other axis' search can't sit in a category it
    # is priced out of. A "fixer" category wants a low max_price; that is most
    # of its definition.
    min_price = db.Column(db.Integer)
    max_price = db.Column(db.Integer)

    # NULL → DEFAULT_MATCH_THRESHOLD. There is deliberately no review band: a
    # category is a loose bucket, and queuing "does this need work?" for human
    # review would drown the queue that actually earns it, which is model
    # assignment. A category term either fires or it doesn't.
    match_threshold = db.Column(db.Integer)

    # Scan-frequency weight for the round-robin, same meaning as CarModel.priority.
    priority = db.Column(db.Integer, nullable=False, default=1)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=utcnow)

    # ── Geography ──
    # NULL → a national hunt: searched from every enabled anchor at that
    # anchor's own radius, membership open to any listing. Set → a LOCAL hunt:
    # searched from this one anchor only, at ``radius_km`` if given, and
    # membership restricted to the places it has learned (see CategoryPlace).
    #
    # Facebook gives no coordinates per listing, only a "City, STATE" label, so
    # the label is the only geography a listing has. The search itself is the
    # one trustworthy source of which labels are inside the radius, because
    # Facebook applies the radius server-side before anything comes back.
    location_id = db.Column(
        db.Integer, db.ForeignKey("search_location.id", ondelete="SET NULL")
    )
    radius_km = db.Column(db.Integer)
    # Skip listings the parts dictionary tagged. A bumper that "needs work" is
    # still a bumper, and a fixer hunt is thick with them otherwise.
    exclude_parts = db.Column(db.Boolean, nullable=False, default=True)
    # Which of Facebook's own categories this hunt's searches are filtered to,
    # one of FB_SCOPES. "vehicles" is the car-only default; "vehicles_parts"
    # adds Vehicle Parts & Accessories (a wrecker's bonnet is a part, not a
    # car); "all" removes the filter. Applied at the source, in the search
    # request itself — see scrapers/gql_client.build_variables.
    fb_scope = db.Column(db.String, nullable=False, default="vehicles",
                         server_default="vehicles")
    # A statutory write-off can never be re-registered in Australia, so a car
    # that is one is worthless to a repair-and-resell hunt and is kept out of the
    # category. A PARTS hunt (MX-5 Parts) wants the donor car regardless, hence
    # the switch. Default False: veto.
    allow_statutory_wo = db.Column(db.Boolean, nullable=False, default=False,
                                   server_default=db.text("0"))

    location = db.relationship("SearchLocation")
    terms = db.relationship(
        "CategoryTerm", back_populates="category", cascade="all, delete-orphan",
        order_by="CategoryTerm.term",
    )
    exclusions = db.relationship(
        "CategoryExclusion", back_populates="category", cascade="all, delete-orphan",
    )
    places = db.relationship(
        "CategoryPlace", back_populates="category", cascade="all, delete-orphan",
        order_by="CategoryPlace.label",
    )

    @property
    def is_local(self) -> bool:
        return self.location_id is not None

    @property
    def fb_category_ids(self) -> list[str]:
        """Facebook category ids for this hunt's searches. An empty list means
        no category filter at all (scope "all"). An unrecognised value falls
        back to vehicles, the safe default, rather than searching everything."""
        return fb_category_ids_for(self.fb_scope)

    def effective_radius(self, location: "SearchLocation") -> int:
        """Radius for a search from ``location``: the category's own if set."""
        return self.radius_km or location.radius_km

    @property
    def allowed_place_keys(self) -> frozenset[str]:
        """Normalised labels this category admits. Empty on a local category
        means "nothing yet" — its first sweep teaches it."""
        return frozenset(place_key(p.label) for p in self.places if p.enabled)

    @property
    def effective_match_threshold(self) -> int:
        return self.match_threshold if self.match_threshold is not None else DEFAULT_MATCH_THRESHOLD

    @property
    def searchable_terms(self) -> list["CategoryTerm"]:
        """The terms actually sent to Facebook, one search each per anchor.

        Negative terms are never searched — asking Marketplace for "skyline" in
        order to exclude Skylines would be exactly backwards.
        """
        return [t for t in self.terms if t.enabled and t.search and not t.is_negative]

    def __repr__(self):
        return f"<SearchCategory {self.name}>"


class CategoryTerm(db.Model):
    """One phrase belonging to a category.

    ``search`` is what makes this more than a keyword list:

    * ``search=True``  — also sent to Facebook as its own query, at every
      enabled anchor. That buys a slot in the rotation, so it costs real time.
    * ``search=False`` — matched locally only, and therefore free. This is how
      you add "non runner", "no rego" and "unfinished project" without tripling
      the length of a sweep.
    * ``is_negative``  — vetoes the listing outright, and is never searched.
    """
    __bind_key__ = BIND_KEY

    id = db.Column(db.Integer, primary_key=True)
    category_id = db.Column(
        db.Integer, db.ForeignKey("search_category.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    term = db.Column(db.String, nullable=False)
    is_negative = db.Column(db.Boolean, nullable=False, default=False)
    search = db.Column(db.Boolean, nullable=False, default=True)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=utcnow)

    category = db.relationship("SearchCategory", back_populates="terms")

    __table_args__ = (
        db.UniqueConstraint("category_id", "term", name="uix_category_term_text"),
    )

    def __repr__(self):
        sign = "-" if self.is_negative else "+"
        return f"<CategoryTerm {sign}{self.term}>"


class CategoryExclusion(db.Model):
    """A brand or model this category should never return.

    Two mechanisms in one row, because the cars worth excluding mostly aren't in
    the taxonomy at all:

    * the resolved ``car_model_id`` is checked, so anything the matcher already
      identified as a Skyline is dropped; **and**
    * the brand's or model's own names and aliases become negative text terms,
      which is what actually catches the ones you never added as models.

    Exactly one of ``brand_id`` / ``model_id`` is set — a brand exclusion covers
    every model under it.
    """
    __bind_key__ = BIND_KEY

    id = db.Column(db.Integer, primary_key=True)
    category_id = db.Column(
        db.Integer, db.ForeignKey("search_category.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    brand_id = db.Column(db.Integer, db.ForeignKey("car_brand.id", ondelete="CASCADE"))
    model_id = db.Column(db.Integer, db.ForeignKey("car_model.id", ondelete="CASCADE"))

    category = db.relationship("SearchCategory", back_populates="exclusions")
    brand = db.relationship("CarBrand")
    model = db.relationship("CarModel")

    __table_args__ = (
        db.UniqueConstraint("category_id", "brand_id", "model_id",
                            name="uix_category_exclusion"),
    )

    @property
    def label(self) -> str:
        if self.model:
            return self.model.display_name
        return self.brand.name if self.brand else "(empty)"

    def __repr__(self):
        return f"<CategoryExclusion {self.label}>"


class CategoryPlace(db.Model):
    """One "City, STATE" label a local category admits.

    Learned, mostly: every listing a local category's own search returns
    carries a label. Facebook does NOT keep those inside the radius — it pads a
    thin result set with listings from further away — so a learned label proves
    nothing about distance. ``distance_km`` (filled in by geo.py once the label
    is geocoded) is the check, and a learned place further than the radius plus
    slack is switched off with ``auto_disabled``. Places can also be typed in by
    hand; automation never touches those.

    Disable a learned place you don't want rather than deleting it — the next
    sweep would only learn it again. ``seen_count`` says how many listings
    carried the label. ``user_override`` records that a person re-enabled an
    auto-disabled place, after which it is never auto-disabled again.
    """
    __bind_key__ = BIND_KEY

    id = db.Column(db.Integer, primary_key=True)
    category_id = db.Column(
        db.Integer, db.ForeignKey("search_category.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    label = db.Column(db.String, nullable=False)          # exactly as Facebook wrote it
    source = db.Column(db.String, nullable=False, default="learned")   # 'learned' | 'manual'
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    seen_count = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=utcnow)
    distance_km = db.Column(db.Float)                     # from the category's anchor; None = not geocoded
    auto_disabled = db.Column(db.Boolean, nullable=False, default=False)
    user_override = db.Column(db.Boolean, nullable=False, default=False)

    category = db.relationship("SearchCategory", back_populates="places")

    __table_args__ = (
        db.UniqueConstraint("category_id", "label", name="uix_category_place"),
    )

    def __repr__(self):
        return f"<CategoryPlace {self.label} ({self.source})>"


class PlaceCoord(db.Model):
    """The gazetteer: coordinates for a "Town, STATE" label, keyed by
    ``place_key``. Shared by every category and by pricing; filled by geo.py.

    ``status`` is 'ok', 'not_found' (cached for good: asking again gets the
    same answer) or 'error' (the lookup failed — retried after a week).
    """
    __bind_key__ = BIND_KEY

    place_key = db.Column(db.String, primary_key=True)
    label = db.Column(db.String, nullable=False)
    lat = db.Column(db.Float)
    lng = db.Column(db.Float)
    status = db.Column(db.String, nullable=False, default="ok")
    looked_up_at = db.Column(db.DateTime, default=utcnow)

    def __repr__(self):
        return f"<PlaceCoord {self.label} {self.status}>"


# ── Scrape targets + round-robin state ────────────────────────────────────────
class SearchLocation(db.Model):
    """A geographic anchor. Marketplace takes lat/lng/radius directly, so these
    are plain coordinates — national coverage is the union of a dozen of them at
    max radius, deduped by listing id."""
    __bind_key__ = BIND_KEY

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String, nullable=False, unique=True)
    latitude = db.Column(db.Float, nullable=False)
    longitude = db.Column(db.Float, nullable=False)
    radius_km = db.Column(db.Integer, nullable=False, default=500)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)

    def __repr__(self):
        return f"<SearchLocation {self.name} r={self.radius_km}km>"


class ScanState(db.Model):
    """Last-scanned bookkeeping for one (model, location) pair.

    The sweep grid is models × locations, which grows fast — 30 models over 12
    anchors is 360 pairs, far more than fits in a 30-minute cadence. Each run
    takes only the stalest N pairs, so adding models degrades revisit frequency
    smoothly instead of blowing out the run. See scrapers/search.py.
    """
    __bind_key__ = BIND_KEY

    model_id = db.Column(
        db.Integer, db.ForeignKey("car_model.id", ondelete="CASCADE"),
        primary_key=True,
    )
    location_id = db.Column(
        db.Integer, db.ForeignKey("search_location.id", ondelete="CASCADE"),
        primary_key=True,
    )
    last_scanned_at = db.Column(db.DateTime, index=True)
    last_result_count = db.Column(db.Integer, default=0)
    last_new_count = db.Column(db.Integer, default=0)

    def __repr__(self):
        return f"<ScanState m={self.model_id} l={self.location_id} @{self.last_scanned_at}>"


class CategoryScanState(db.Model):
    """Last-scanned bookkeeping for one (category term, location) pair.

    A separate table and a separate budget from ScanState, deliberately. The two
    axes grow independently: adding a dozen "fixer" phrases must not push the
    car models you are actually hunting to the back of the rotation, and adding
    twenty car models must not stall the category sweep. See FB_CATEGORY_BUDGET
    in scrapers/search.py.
    """
    __bind_key__ = BIND_KEY

    term_id = db.Column(
        db.Integer, db.ForeignKey("category_term.id", ondelete="CASCADE"),
        primary_key=True,
    )
    location_id = db.Column(
        db.Integer, db.ForeignKey("search_location.id", ondelete="CASCADE"),
        primary_key=True,
    )
    last_scanned_at = db.Column(db.DateTime, index=True)
    last_result_count = db.Column(db.Integer, default=0)
    last_new_count = db.Column(db.Integer, default=0)

    def __repr__(self):
        return (f"<CategoryScanState t={self.term_id} l={self.location_id} "
                f"@{self.last_scanned_at}>")


class AuctionScanState(db.Model):
    """Last-fetched bookkeeping for one (auction source, query) pair.

    The auction axis is sources x (enabled models + local categories), rotated
    by staleness exactly like ScanState, but keyed on a text ``query_key``
    ("model:12", "category:3") because the queries come from two tables. See
    scrapers/auctions/ingest.py.
    """
    __bind_key__ = BIND_KEY

    source = db.Column(db.String, primary_key=True)
    query_key = db.Column(db.String, primary_key=True)
    last_scanned_at = db.Column(db.DateTime, index=True)
    last_result_count = db.Column(db.Integer, default=0)
    last_new_count = db.Column(db.Integer, default=0)
    last_error = db.Column(db.String)

    def __repr__(self):
        return f"<AuctionScanState {self.source}/{self.query_key} @{self.last_scanned_at}>"


class AuctionSale(db.Model):
    """The outcome of one ended auction lot (today: Slattery only).

    Slattery keeps an ended lot's public page and shows ``salePrice`` on it, the
    only real SOLD price this app can see. Kept apart from ``Listing`` on purpose:
    an auction hammer price is a wholesale price (damaged, fleet and repo stock,
    trade buyers) and must never be mixed into the private-resale comparables in
    pricing.py. ``pricing.auction_sold_summary`` reads it; nothing else does.

    ``outcome``: 'sold' | 'passed_in' (closed with no sale) | 'withdrawn' (reserved,
    not currently distinguishable on the page) | 'unknown'. Two bookkeeping values
    keep a page from being fetched twice and are never reported as history:
    'not_vehicle' (a backfill id that turned out not to be a car) and 'gone'
    (the page no longer carries the lot).
    """
    __bind_key__ = BIND_KEY
    __table_args__ = (db.UniqueConstraint("source", "source_id", name="uq_auction_sale_lot"),)

    id = db.Column(db.Integer, primary_key=True)
    source = db.Column(db.String, nullable=False)
    source_id = db.Column(db.String, nullable=False)
    # Listing.fb_id when we had ingested the lot; deliberately no foreign key, so
    # the history outlives a purged listing.
    listing_id = db.Column(db.String, index=True)
    make = db.Column(db.String)
    model = db.Column(db.String)
    # pricing.norm_make() and the model's normalised tokens (space-joined), so
    # lookups match the way the resale pool does.
    make_key = db.Column(db.String, index=True)
    model_tokens = db.Column(db.String)
    variant = db.Column(db.String)
    year = db.Column(db.Integer)
    odometer_km = db.Column(db.Integer)
    body_style = db.Column(db.String)
    state = db.Column(db.String)
    location_text = db.Column(db.String)
    damage = db.Column(db.String)
    wovr = db.Column(db.String)
    driveable = db.Column(db.Boolean)
    sold_price = db.Column(db.Integer)           # whole dollars; set only when sold
    outcome = db.Column(db.String, nullable=False, index=True)
    ended_at = db.Column(db.DateTime, index=True)
    fetched_at = db.Column(db.DateTime, default=utcnow)
    url = db.Column(db.String)
    raw_json = db.Column(db.Text)

    def __repr__(self):
        return f"<AuctionSale {self.source}-{self.source_id} {self.outcome} {self.sold_price}>"


# ── Data ──────────────────────────────────────────────────────────────────────
class Listing(db.Model):
    """One Marketplace listing.

    ``fb_id`` is Facebook's own listing id and the primary key, so duplicates
    are impossible at the storage layer rather than merely unlikely — which
    matters because the same car is *expected* back many times per run (multiple
    anchors reach it, multiple models' searches surface it).
    """
    __bind_key__ = BIND_KEY

    # ── Identity ──
    # Despite the name this is "the listing id" for every source: Facebook's own
    # numeric id, or ``<source>-<site id>`` ("pickles-12345") for an auction lot.
    fb_id = db.Column(db.String, primary_key=True)
    url = db.Column(db.String)
    # Where the listing came from: 'facebook', or one of scrapers/auctions SOURCES.
    # Everything Facebook-specific (enrichment, recheck, staleness, comparables)
    # must filter on this; an auction lot has no Facebook page to fetch.
    source = db.Column(db.String, nullable=False, default=SOURCE_FACEBOOK,
                       server_default=SOURCE_FACEBOOK, index=True)

    # ── Auction lots only (NULL on Facebook listings) ──
    # price_amount holds the figure the site shows; ``price_kind`` says what it
    # is (current bid, buy now, ...). A bid is not an asking price.
    auction_end = db.Column(db.DateTime)
    price_kind = db.Column(db.String)
    damage = db.Column(db.String)
    wovr = db.Column(db.String)
    driveable = db.Column(db.Boolean)
    starts = db.Column(db.Boolean)
    has_keys = db.Column(db.Boolean)

    # ── From the search payload ──
    title = db.Column(db.String, index=True)
    price_amount = db.Column(db.Float, index=True)
    price_currency = db.Column(db.String)
    formatted_price = db.Column(db.String)
    location_text = db.Column(db.String)
    location_state = db.Column(db.String, index=True)   # parsed from "Sydney, NSW"
    location_lat = db.Column(db.Float)
    location_lng = db.Column(db.Float)
    seller_name = db.Column(db.String)
    seller_id = db.Column(db.String)

    # Seller trust signals, from Facebook's own profile node. These exist for
    # the "too good to be true" test: an account created last week, with no
    # ratings, selling a car well under market is the classic setup. Facebook
    # sends all three on the item page and the parser simply never kept them.
    #
    # `seller_ratings_private` matters as much as the rating — a hidden rating
    # is not a bad one, and treating absence as a red flag would junk every
    # private seller. Unknown is unknown.
    seller_join_time = db.Column(db.DateTime)
    seller_rating = db.Column(db.Float)
    seller_rating_count = db.Column(db.Integer)
    seller_ratings_private = db.Column(db.Boolean)

    # Facebook's own category for this listing. The reliable car/not-car
    # signal: `is_part` guesses from title keywords, this one knows. Present in
    # every SEARCH payload, so it back-fills from raw_search_json with no
    # re-scrape — which is exactly what those raw payloads are kept for.
    fb_category_id = db.Column(db.String, index=True)
    thumbnail_path = db.Column(db.String)               # relative to static/
    found_via_location_id = db.Column(
        db.Integer, db.ForeignKey("search_location.id", ondelete="SET NULL")
    )

    # ── From the detail payload ──
    description = db.Column(db.Text)
    posted_at = db.Column(db.DateTime)
    # Facebook's own vehicle attributes. Kept SEPARATE from car_model_id below:
    # these are what the platform/seller said, that is what we determined.
    year = db.Column(db.Integer, index=True)
    make = db.Column(db.String)
    model = db.Column(db.String)
    variant = db.Column(db.String)
    body_style = db.Column(db.String)
    transmission = db.Column(db.String)
    fuel_type = db.Column(db.String)
    odometer_km = db.Column(db.Integer, index=True)
    condition = db.Column(db.String)
    colour_ext = db.Column(db.String)
    drivetrain = db.Column(db.String)
    engine = db.Column(db.String)

    # ── Taxonomy resolution (matcher.py) ──
    car_model_id = db.Column(
        db.Integer, db.ForeignKey("car_model.id", ondelete="SET NULL"), index=True
    )
    match_score = db.Column(db.Float)
    matched_keyword = db.Column(db.String)
    match_source = db.Column(db.String)          # 'auto' | 'manual' | None
    review_state = db.Column(db.String, index=True)   # None | 'pending' | 'dismissed'
    suggested_model_id = db.Column(
        db.Integer, db.ForeignKey("car_model.id", ondelete="SET NULL")
    )

    # Which category SEARCH first turned this up, as opposed to which
    # categories it currently MATCHES (that is `categories`, rebuilt every run).
    #
    # Provenance is kept because matching alone has a chicken-and-egg problem:
    # Facebook searches descriptions, so "project car" can return a listing
    # whose title never says it. Category membership from a description needs
    # enrichment, enrichment is prioritised by relevance, and relevance was
    # about to be judged by membership. This column breaks that cycle — we know
    # a category search found it before anything has been matched.
    found_via_category_id = db.Column(
        db.Integer, db.ForeignKey("search_category.id", ondelete="SET NULL")
    )

    # True when the TITLE names a car part — a bumper, a coil pack, a set of
    # rims. Orthogonal to car_model_id: "Nissan R33 Skyline Parts" is both a
    # part AND an R33, which is exactly how you'd want to browse it.
    is_part = db.Column(db.Boolean, nullable=False, default=False, index=True)

    # True when the price is a token rather than a number — $1, $1234, $0 —
    # which on Marketplace means "make me an offer". Rebuilt by the matcher.
    # Filters and the LLM prompt treat these as unpriced, never as cheap.
    price_is_placeholder = db.Column(db.Boolean, nullable=False, default=False)

    # ── Pipeline state ──
    first_seen_at = db.Column(db.DateTime, default=utcnow, index=True)
    last_seen_at = db.Column(db.DateTime, default=utcnow)
    detail_fetched_at = db.Column(db.DateTime)   # NULL → still needs enrichment
    # When the item page was last re-fetched to confirm the listing is still
    # for sale (scrapers/detail.py recheck). NULL: never rechecked; the
    # enrichment fetch counts as the first look.
    last_checked_at = db.Column(db.DateTime)
    # The first time the item page, fetched logged out, redirected to the login
    # page: how Facebook answers for a removed listing (scrapers/detail.py).
    login_wall_at = db.Column(db.DateTime)
    is_sold = db.Column(db.Boolean, nullable=False, default=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    # ── Worth (valuation.py, after every scan) ──
    # The median and lower quartile of what comparable cars ask, how far to trust
    # it ("high", "medium", "low") and how many there were. NULL: not a car that
    # can be priced, or too few like it.
    market_price = db.Column(db.Float)
    market_low = db.Column(db.Float)
    market_confidence = db.Column(db.String)
    market_n = db.Column(db.Integer)

    # ── Raw payloads ──
    # Facebook returns far more than we model. Keeping the raw JSON means a
    # field we didn't think to extract can be back-filled by re-parsing, without
    # re-scraping — the difference between a 10-minute fix and losing the data.
    raw_search_json = db.Column(db.Text)
    raw_detail_json = db.Column(db.Text)

    car_model = db.relationship("CarModel", foreign_keys=[car_model_id])
    suggested_model = db.relationship("CarModel", foreign_keys=[suggested_model_id])
    photos = db.relationship(
        "ListingPhoto", back_populates="listing", cascade="all, delete-orphan",
        order_by="ListingPhoto.idx",
    )
    price_history = db.relationship(
        "PriceHistory", back_populates="listing", cascade="all, delete-orphan",
        order_by="PriceHistory.seen_at",
    )

    categories = db.relationship(
        "SearchCategory", secondary=listing_categories, lazy="selectin",
        backref=db.backref("listings", lazy="dynamic"),
    )

    __table_args__ = (
        db.Index("ix_listing_active_seen", "is_active", "first_seen_at"),
        db.Index("ix_listing_model_active", "car_model_id", "is_active"),
    )

    # ── LLM-facing helpers ────────────────────────────────────────────────────
    # One place that decides how a listing is described to a model. When the
    # analysis layer lands, prompt-shape changes happen here rather than being
    # scattered across whatever calls it.
    def to_prompt_dict(self) -> dict:
        """Compact, stable dict for LLM consumption. Omits empty fields so the
        model isn't fed a wall of nulls."""
        data = {
            "id": self.fb_id,
            "title": self.title,
            # A placeholder price ($1, $1234) is "make me an offer", not a
            # number a model should compare against anything.
            "price": None if self.price_is_placeholder else self.price_amount,
            "price_note": self.price_note,
            "location": self.location_text,
            "year": self.year,
            "make": self.make,
            "model": self.model,
            "variant": self.variant,
            "odometer_km": self.odometer_km,
            "transmission": self.transmission,
            "fuel_type": self.fuel_type,
            "body_style": self.body_style,
            "drivetrain": self.drivetrain,
            "engine": self.engine,
            "condition": self.condition,
            "colour": self.colour_ext,
            "description": self.description,
            "listed_days_ago": self.age_days,
            "classified_as": self.car_model.display_name if self.car_model else None,
            "categories": [c.name for c in self.categories],
            "is_sold": self.is_sold,
        }
        if self.is_auction:
            data.update({
                "source": self.source,
                "auction_ends": (self.auction_end.strftime("%Y-%m-%d %H:%M UTC")
                                 if self.auction_end else None),
                "damage": self.damage,
                "write_off_status": self.wovr,
                "driveable": self.driveable,
                "starts": self.starts,
                "keys": self.has_keys,
            })
        history = self.price_drop_summary
        if history:
            data["price_history"] = history
        return {k: v for k, v in data.items() if v not in (None, "", [])}

    def to_markdown(self) -> str:
        """Human/LLM readable rendering of to_prompt_dict()."""
        d = self.to_prompt_dict()
        title = d.pop("title", "(untitled)")
        lines = [f"## {title}"]
        for key, value in d.items():
            lines.append(f"- **{key.replace('_', ' ')}**: {value}")
        return "\n".join(lines)

    @property
    def is_auction(self) -> bool:
        return (self.source or SOURCE_FACEBOOK) != SOURCE_FACEBOOK

    @property
    def source_label(self) -> str:
        return SOURCE_LABELS.get(self.source or SOURCE_FACEBOOK, (self.source or "").title())

    @property
    def price_note(self) -> str | None:
        """What the price figure means, when it is not a plain asking price."""
        if self.is_auction:
            kind = PRICE_KIND_LABELS.get(self.price_kind or "", "")
            what = f"{kind}, " if kind else ""
            return (f"{what}at {self.source_label} auction; an auction price "
                    f"is not an asking price")
        if self.price_is_placeholder:
            return "seller used a placeholder price; enquire"
        return None

    @property
    def auction_over(self) -> bool:
        """An auction lot whose end time has passed: over NOW, even before the
        next auction fetch gets round to marking it inactive."""
        return bool(self.is_auction and self.auction_end is not None
                    and self.auction_end <= utcnow())

    @property
    def auction_ends_in(self) -> str | None:
        """"ends in 2d 4h" / "ends in 35m" / "ended". Relative on purpose: the
        stored time is naive UTC and the viewer is not."""
        if not self.auction_end:
            return None
        secs = int((self.auction_end - utcnow()).total_seconds())
        if secs <= 0:
            return "ended"
        days, rem = divmod(secs, 86400)
        hours, rem = divmod(rem, 3600)
        if days:
            return f"ends in {days}d {hours}h"
        if hours:
            return f"ends in {hours}h {rem // 60}m"
        return f"ends in {max(rem // 60, 1)}m"

    @hybrid_property
    def below_market(self) -> float | None:
        """Per cent under the market, or None when it isn't worth saying: the price is
        not in the cheapest quarter of cars like it, the estimate is a weak one, or it
        is so low (under 40%) that it's a deposit, a typo or a scam, not a bargain."""
        price, market, low = self.price_amount, self.market_price, self.market_low
        if (price is None or market is None or low is None or self.price_is_placeholder or self.is_auction
                or self.market_confidence not in BADGE_CONFIDENCE
                or price >= low or price > market * (1 - BADGE_MIN) or price < market * BADGE_FLOOR):
            return None
        return (market - price) / market * 100

    @below_market.inplace.expression
    @classmethod
    def _below_market_sql(cls):
        return db.case((db.and_(
            cls.market_price > 0, cls.price_is_placeholder.isnot(True), cls.source == SOURCE_FACEBOOK,
            cls.market_confidence.in_(BADGE_CONFIDENCE), cls.price_amount < cls.market_low,
            cls.price_amount <= cls.market_price * (1 - BADGE_MIN), cls.price_amount >= cls.market_price * BADGE_FLOOR),
            (cls.market_price - cls.price_amount) / cls.market_price * 100), else_=None)

    @property
    def age_days(self) -> int | None:
        """Best-effort age: how long since the seller listed it, falling back to
        when we first saw it."""
        ref = self.posted_at or self.first_seen_at
        return (utcnow() - ref).days if ref else None

    @property
    def listed_days_ago(self) -> int | None:
        """Age according to the SELLER's listing date. None until the listing
        has been enriched — deliberately not falling back to first_seen_at, so
        the UI can say "found" rather than implying a date it doesn't have."""
        return (utcnow() - self.posted_at).days if self.posted_at else None

    @property
    def price_drop_summary(self) -> str | None:
        """e.g. "dropped from $18,000 to $14,500 over 3 changes". Only present
        when the price actually moved — a strong buying signal that a single
        snapshot cannot express."""
        history = self.price_history
        if len(history) < 2:
            return None
        first, last = history[0].price_amount, history[-1].price_amount
        if first is None or last is None or first == last:
            return None
        direction = "dropped" if last < first else "rose"
        return (f"{direction} from ${first:,.0f} to ${last:,.0f} "
                f"over {len(history) - 1} change(s)")

    @property
    def raw_search(self) -> dict:
        try:
            return json.loads(self.raw_search_json) if self.raw_search_json else {}
        except ValueError:
            return {}

    @property
    def raw_detail(self) -> dict:
        try:
            return json.loads(self.raw_detail_json) if self.raw_detail_json else {}
        except ValueError:
            return {}

    def __repr__(self):
        return f"<Listing {self.fb_id} {self.title!r}>"


class ListingPhoto(db.Model):
    __bind_key__ = BIND_KEY

    id = db.Column(db.Integer, primary_key=True)
    listing_id = db.Column(
        db.String, db.ForeignKey("listing.fb_id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    idx = db.Column(db.Integer, nullable=False, default=0)
    remote_url = db.Column(db.Text)     # signed + expiring; kept for reference only
    local_path = db.Column(db.String)   # relative to static/, NULL until downloaded

    listing = db.relationship("Listing", back_populates="photos")

    __table_args__ = (
        db.UniqueConstraint("listing_id", "idx", name="uix_photo_listing_idx"),
    )


class WatchedListing(db.Model):
    """A car you're watching (watchlist.py). The last three columns are what you have
    been told, so nothing is said twice however often the job runs."""
    __bind_key__ = BIND_KEY

    listing_id = db.Column(db.String, db.ForeignKey("listing.fb_id", ondelete="CASCADE"), primary_key=True)
    note = db.Column(db.Text)
    added_at = db.Column(db.DateTime, default=utcnow)
    price_added = db.Column(db.Float)
    price_told = db.Column(db.Float)          # the price a drop is measured from
    ending_told = db.Column(db.DateTime)      # the auction end you were warned of
    gone_told = db.Column(db.Boolean, nullable=False, default=False)

    listing = db.relationship("Listing")


class PriceHistory(db.Model):
    """Appended only when the price actually changes, so this stays tiny while
    capturing the whole negotiation arc of a listing."""
    __bind_key__ = BIND_KEY

    id = db.Column(db.Integer, primary_key=True)
    listing_id = db.Column(
        db.String, db.ForeignKey("listing.fb_id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    seen_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    price_amount = db.Column(db.Float)

    listing = db.relationship("Listing", back_populates="price_history")


class ListingAnalysis(db.Model):
    """One LLM judgement of one listing, for one kind of report.

    Reports differ in what they ask ("is there a blue MX-5 bonnet?") but share
    the bookkeeping, so they share this table: ``kind`` names the report and
    UNIQUE(listing_id, kind) means a listing is analysed at most once per
    report. That uniqueness is the real cost control — every analysis spends the
    owner's usage allowance, so a listing already judged must never be judged
    again just because a job ran twice.

    "Not analysed yet" is therefore a property of the ROW, not of the clock: no
    row for that kind, or an ``error`` row with fewer than MAX_ATTEMPTS tries.
    The jobs run on a server that is not always on, so they are driven by what
    hasn't been processed, never by "since the last run".

    ``is_match`` is computed in CODE from ``result_json`` by the report that
    owns the kind, never taken from a model-supplied boolean. ``score`` is
    spare, for future reports that rank rather than filter.
    """
    __bind_key__ = BIND_KEY

    MAX_ATTEMPTS = 3

    id = db.Column(db.Integer, primary_key=True)
    listing_id = db.Column(
        db.String, db.ForeignKey("listing.fb_id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    kind = db.Column(db.String, nullable=False)          # e.g. "mx5_parts"
    analysed_at = db.Column(db.DateTime, default=utcnow)
    model = db.Column(db.String)
    status = db.Column(db.String, nullable=False, default="ok")   # 'ok' | 'error'
    attempts = db.Column(db.Integer, nullable=False, default=1)
    is_match = db.Column(db.Boolean, nullable=False, default=False, index=True)
    score = db.Column(db.Float)
    result_json = db.Column(db.Text)
    error = db.Column(db.Text)
    photos_used = db.Column(db.Integer, nullable=False, default=0)
    # Set once the match has been put in an email (or, with no SMTP configured,
    # written to the outbox). NULL on a match means "owner not told yet".
    notified_at = db.Column(db.DateTime)

    listing = db.relationship("Listing")

    __table_args__ = (
        db.UniqueConstraint("listing_id", "kind", name="uix_analysis_listing_kind"),
    )

    @property
    def result(self) -> dict:
        try:
            return json.loads(self.result_json) if self.result_json else {}
        except ValueError:
            return {}

    def __repr__(self):
        return f"<ListingAnalysis {self.listing_id} {self.kind} {self.status}>"


# ── Pricing ───────────────────────────────────────────────────────────────────
class PriceSnapshot(db.Model):
    """One dated market statistic for a make/model/year, kept after the
    listings behind it have vanished.

    Listings come and go (sold, deleted, relisted), so the asking-price
    distribution on any one day can't be reconstructed later. pricing.py's
    ``take_snapshot`` therefore writes the day's statistics down, and a trend is
    simply these rows read in ``period`` order.

    ``source`` is part of the key so a second data source (a paid valuation API,
    say) can sit beside the Facebook asking prices without the two ever being
    averaged together by accident. ``make`` and ``model`` hold pricing.py's
    normalised keys ("honda", "jazz", "mx5"), not display names. ``state`` is a
    state code or "AU" for the national figure. ``period`` is a YYYY-MM-DD
    string rather than a date so the unique constraint is the day, exactly.
    """
    __bind_key__ = BIND_KEY

    id = db.Column(db.Integer, primary_key=True)
    source = db.Column(db.String, nullable=False, default="facebook")
    make = db.Column(db.String, nullable=False)
    model = db.Column(db.String, nullable=False)
    year = db.Column(db.Integer, nullable=False)
    period = db.Column(db.String, nullable=False)
    n = db.Column(db.Integer, nullable=False)
    median = db.Column(db.Float)
    p25 = db.Column(db.Float)
    p75 = db.Column(db.Float)
    state = db.Column(db.String, nullable=False, default="AU")
    created_at = db.Column(db.DateTime, default=utcnow)

    __table_args__ = (
        db.UniqueConstraint("source", "make", "model", "year", "period", "state",
                            name="uix_price_snapshot"),
        db.Index("ix_price_snapshot_model", "make", "model"),
    )

    def __repr__(self):
        return (f"<PriceSnapshot {self.make} {self.model} {self.year} "
                f"{self.period} {self.state} n={self.n} median={self.median}>")


class CompSearch(db.Model):
    """A search made to find comparables for one make/model.

    Whether a model is due another search is a property of THIS table (is there
    a recent row?), never of the clock or of "since the last run": the jobs run
    on a server that is not always on, so a fortnight's gap must simply mean
    "stale", not "missed". Same principle as ListingAnalysis.

    ``found`` is how many listings the search returned. A row with ``found=0``
    is kept too, because it can mean a genuinely rare model or a Facebook
    request that failed, and pricing.py retries those sooner than the others.
    """
    __bind_key__ = BIND_KEY

    id = db.Column(db.Integer, primary_key=True)
    make = db.Column(db.String, nullable=False)       # pricing.py's normalised keys
    model = db.Column(db.String, nullable=False)
    term = db.Column(db.String)                       # what was actually sent to Facebook
    searched_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    found = db.Column(db.Integer, nullable=False, default=0)
    new = db.Column(db.Integer, nullable=False, default=0)
    # "for_sale" (ensure_comps) or "sold" (ensure_sold_comps). NULL on rows from
    # before the column existed, which were all for-sale searches.
    kind = db.Column(db.String, default="for_sale")
    requests = db.Column(db.Integer, nullable=False, default=0)

    __table_args__ = (db.Index("ix_comp_search_model", "make", "model"),)

    def __repr__(self):
        return f"<CompSearch {self.make} {self.model} @{self.searched_at} found={self.found}>"
