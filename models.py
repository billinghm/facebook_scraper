"""Schema for the Marketplace scraper.

Three groups of tables:

* **Taxonomy** (``CarBrand`` → ``CarModel`` → ``ModelKeyword``) — user-managed
  in the UI. Drives *what* gets searched (``CarModel.search_term``) and *how*
  results are classified (the keywords). See matcher.py.
* **Scrape targets + state** (``SearchLocation``, ``ScanState``) — the coverage
  anchors and the round-robin bookkeeping that keeps a growing taxonomy inside
  a fixed per-run request budget.
* **Data** (``Listing``, ``ListingPhoto``, ``PriceHistory``) — what we found.
  Nothing here is ever deleted; listings that disappear flip ``is_active``.
"""
import json
import os
from datetime import datetime, timezone

from .db_instance import db, BIND_KEY

# Global classification bands, overridable per CarModel. A listing scoring at or
# above MATCH is auto-assigned; between REVIEW and MATCH it goes to the review
# queue; below REVIEW it is ignored entirely so the queue stays quiet.
DEFAULT_MATCH_THRESHOLD = int(os.environ.get("FB_MATCH_THRESHOLD", 90))
DEFAULT_REVIEW_THRESHOLD = int(os.environ.get("FB_REVIEW_THRESHOLD", 80))


def utcnow() -> datetime:
    """Naive UTC, matching how the rest of the portal stores timestamps."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# Columns added after the first release. SQLAlchemy's create_all() only creates
# missing TABLES, never missing columns, so an existing database needs these
# added explicitly. Same approach as nexus_chat's add_column_if_missing.
_ADDED_COLUMNS = [
    ("car_model", "aliases", "TEXT DEFAULT ''"),
    ("car_model", "search_with_brand", "BOOLEAN DEFAULT 1"),
    ("listing", "is_part", "BOOLEAN DEFAULT 0"),
]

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


def ensure_schema() -> list[str]:
    """Idempotently add columns introduced after a database was first created.

    Called from app startup and `tasks.py migrate`. Returns what it added.
    """
    from sqlalchemy import inspect, text

    applied = []
    inspector = inspect(db.engine)
    existing_tables = set(inspector.get_table_names())
    for table, column, ddl in _ADDED_COLUMNS:
        if table not in existing_tables:
            continue        # create_all() will make it with the column present
        if column in {c["name"] for c in inspector.get_columns(table)}:
            continue
        db.session.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
        db.session.commit()
        applied.append(f"{table}.{column}")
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
    fb_id = db.Column(db.String, primary_key=True)
    url = db.Column(db.String)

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

    # True when the TITLE names a car part — a bumper, a coil pack, a set of
    # rims. Orthogonal to car_model_id: "Nissan R33 Skyline Parts" is both a
    # part AND an R33, which is exactly how you'd want to browse it.
    is_part = db.Column(db.Boolean, nullable=False, default=False, index=True)

    # ── Pipeline state ──
    first_seen_at = db.Column(db.DateTime, default=utcnow, index=True)
    last_seen_at = db.Column(db.DateTime, default=utcnow)
    detail_fetched_at = db.Column(db.DateTime)   # NULL → still needs enrichment
    is_sold = db.Column(db.Boolean, nullable=False, default=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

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
            "price": self.price_amount,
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
            "is_sold": self.is_sold,
        }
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
