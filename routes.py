from datetime import timedelta

from flask import flash, jsonify, redirect, render_template, request, url_for
from sqlalchemy import func
from sqlalchemy.orm import joinedload, selectinload

from . import facebook_bp, trends, watchlist
from .analysis import verdicts
from .db_instance import db
from .logging_setup import logger
from .maintenance import purge_refusal, unassigned_filter
from .matcher import normalize, score_title
from .models import (DEFAULT_CATEGORIES, DEFAULT_PART_TERMS, CarBrand, CarModel, ListingAnalysis,
                     CategoryExclusion, CategoryPlace, CategoryTerm, FB_SCOPES, Listing,
                     ModelKeyword, PartTerm, SearchCategory, SearchLocation,
                     SOURCE_FACEBOOK, SOURCE_LABELS, WatchedListing, listing_categories, place_key,
                     utcnow)
from .refresh import get_status, start_refresh
from .runner import PAGE_JOBS
from .scrapers.search import category_budget


# ── Shared helpers ────────────────────────────────────────────────────────────
_schema_checked = False


@facebook_bp.before_app_request
def _ensure_schema_once():
    """Bring an existing database up to date, once per process.

    This exists because the two entry points don't agree. Standalone,
    ``app.py`` calls ``ensure_schema()`` at startup; the portal's ``app.py``
    calls only ``db.create_all()``, which creates missing TABLES but never
    missing COLUMNS. So a database built before a column was introduced worked
    standalone and 500'd on every listing query when embedded — the exact class
    of bug that only shows up in one of the two run modes.

    Doing it here rather than asking the portal to change means this app stays
    self-contained. ``tasks.py migrate`` remains the explicit way to do it.
    """
    global _schema_checked
    if _schema_checked:
        return
    _schema_checked = True          # set first: a failure must not retry forever
    try:
        from .models import ensure_schema
        applied = ensure_schema()
        if applied:
            logger.info("Schema brought up to date: %s", ", ".join(applied))
    except Exception:
        db.session.rollback()
        logger.exception("ensure_schema failed; run `tasks.py migrate` by hand")


@facebook_bp.context_processor
def inject_review_count():
    """Navbar badge. Wrapped defensively so a pre-migration database (table not
    yet created) renders the nav instead of 500ing."""
    try:
        count = Listing.query.filter_by(review_state="pending").count()
    except Exception:
        db.session.rollback()
        count = 0
    return {"pending_review_count": count}


def _brand_tree_context() -> dict:
    brands = (CarBrand.query
              .options(selectinload(CarBrand.models).selectinload(CarModel.keywords))
              .order_by(CarBrand.name)
              .all())
    counts = dict(
        db.session.query(Listing.car_model_id, func.count(Listing.fb_id))
        .filter(Listing.car_model_id.isnot(None))
        .group_by(Listing.car_model_id)
        .all()
    )
    # Per-brand totals, so the delete confirmation can state what's at stake.
    brand_counts = dict(
        db.session.query(CarModel.brand_id, func.count(Listing.fb_id))
        .join(Listing, Listing.car_model_id == CarModel.id)
        .group_by(CarModel.brand_id).all()
    )
    return {
        "brands": brands, "match_counts": counts,
        "brand_listing_counts": brand_counts,
        "part_terms": PartTerm.query.order_by(PartTerm.term).all(),
        "part_count": Listing.query.filter(Listing.is_part.is_(True)).count(),
    }


def _render_brand_tree():
    """HTMX responses swap just the tree, so every mutation returns this."""
    return render_template("facebook_scraper/_brands.html", **_brand_tree_context())


def _checkbox(name: str) -> bool:
    # Unchecked boxes are simply absent from the form body.
    return request.form.get(name) is not None


def _int_or_none(name: str):
    raw = (request.form.get(name) or "").strip()
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


# ── Listings ──────────────────────────────────────────────────────────────────
PER_PAGE = 48


# Sort key → column expression. NULLs always last, so listings missing a field
# sink rather than heading the list.
_SORTS = {
    "newest":     lambda: Listing.first_seen_at.desc(),
    "oldest":     lambda: Listing.first_seen_at.asc(),
    # When the SELLER listed it, not when we found it. Only known after detail
    # enrichment, so un-enriched listings have no date and sort last rather
    # than being silently mixed in with genuinely old ones.
    "listed_new": lambda: Listing.posted_at.desc().nulls_last(),
    "listed_old": lambda: Listing.posted_at.asc().nulls_last(),
    "price_asc":  lambda: Listing.price_amount.asc().nulls_last(),
    "price_desc": lambda: Listing.price_amount.desc().nulls_last(),
    "km_asc":     lambda: Listing.odometer_km.asc().nulls_last(),
    "year_desc":  lambda: Listing.year.desc().nulls_last(),
    "below":      lambda: Listing.below_market.desc().nulls_last(),
}


def _listing_filters() -> dict:
    return {
        "q":         (request.args.get("q") or "").strip(),
        "brand_id":  request.args.get("brand_id", type=int),
        "model_id":  request.args.get("model_id", type=int),
        # The other axis. Independent of model_id on purpose — combining them
        # answers "Corollas that need work", which is the whole point of
        # keeping category membership orthogonal to model assignment.
        "category_id": request.args.get("category_id", type=int),
        "price_min": request.args.get("price_min", type=int),
        "price_max": request.args.get("price_max", type=int),
        "year_min":  request.args.get("year_min", type=int),
        "year_max":  request.args.get("year_max", type=int),
        "km_max":    request.args.get("km_max", type=int),
        "state":     (request.args.get("state") or "").strip(),
        # all | marketplace | auction, plus which auction houses (``site``,
        # repeatable; none ticked = every house). See _channel_and_sites.
        **_channel_and_sites(),
        # all | car | part — parts are kept and browsable, just separable.
        "kind":      request.args.get("kind") or "all",
        # Default to classified listings only. A search for "mx-5" drags back
        # tyres, lock kits and beadlocks; those are kept (a later keyword can
        # still reclaim them on a rematch) but they are not what this page is
        # for — it shows cars that resolved to something you're hunting.
        "status":    request.args.get("status") or "matched",
        "sort":      request.args.get("sort") or "newest",
    }


# The auction houses, in display order: every source except Facebook.
AUCTION_SITES = {k: v for k, v in SOURCE_LABELS.items() if k != SOURCE_FACEBOOK}


def _channel_and_sites() -> dict:
    """``channel`` (all | marketplace | auction) and ``sites`` (auction houses).

    Sites narrow which auction houses are included and never hide Facebook on
    their own: "all" + Pickles is Marketplace plus Pickles; "auction" + Pickles
    is Pickles alone. The old single ``source`` parameter (bookmarks, older
    links) still works: source=facebook is the Marketplace channel, an auction
    house is that house alone. Unknown values are ignored, not errors."""
    channel = request.args.get("channel") or "all"
    if channel not in ("all", "marketplace", "auction"):
        channel = "all"
    sites = [s for s in dict.fromkeys(v.strip().lower() for v in request.args.getlist("site"))
             if s in AUCTION_SITES]
    legacy = (request.args.get("source") or "").strip().lower()
    if legacy == SOURCE_FACEBOOK:
        channel = "marketplace"
    elif legacy in AUCTION_SITES:
        channel, sites = "auction", [legacy]
    return {"channel": channel, "sites": sites}


def _auction_over():
    """SQL: an auction lot whose end time has passed. Over the moment it ends,
    not when the next auction fetch (every few hours) notices and marks it
    inactive; matches ``Listing.auction_over``."""
    return db.and_(Listing.source != SOURCE_FACEBOOK, Listing.auction_end.isnot(None),
                   Listing.auction_end <= utcnow())


def _listings_context() -> dict:
    f = _listing_filters()
    query = Listing.query.options(joinedload(Listing.car_model).joinedload(CarModel.brand))

    if f["status"] == "matched":
        # "Classified" spans BOTH axes. Restricting this to car_model_id would
        # hide every category hit on the page you actually look at — a fixer-
        # upper that isn't a model you track is exactly what you asked for.
        in_any_category = (db.session.query(listing_categories.c.listing_id)
                           .filter(listing_categories.c.listing_id == Listing.fb_id)
                           .exists())
        query = query.filter(db.or_(Listing.car_model_id.isnot(None), in_any_category),
                             Listing.is_active.is_(True), Listing.is_sold.is_(False),
                             db.not_(_auction_over()))
    elif f["status"] == "active":
        query = query.filter(Listing.is_active.is_(True), Listing.is_sold.is_(False),
                             db.not_(_auction_over()))
    elif f["status"] == "sold":
        query = query.filter(db.or_(Listing.is_sold.is_(True), Listing.is_active.is_(False),
                                    _auction_over()))
    elif f["status"] == "unmatched":
        query = unassigned_filter(query)

    if f["q"]:
        like = f"%{f['q']}%"
        query = query.filter(db.or_(Listing.title.ilike(like),
                                    Listing.description.ilike(like)))
    if f["model_id"]:
        query = query.filter(Listing.car_model_id == f["model_id"])
    elif f["brand_id"]:
        query = query.filter(Listing.car_model_id.in_(
            db.session.query(CarModel.id).filter(CarModel.brand_id == f["brand_id"])))

    if f["price_min"] is not None:
        query = query.filter(Listing.price_amount >= f["price_min"])
    if f["price_max"] is not None:
        query = query.filter(Listing.price_amount <= f["price_max"])
    if f["year_min"] is not None:
        query = query.filter(Listing.year >= f["year_min"])
    if f["year_max"] is not None:
        query = query.filter(Listing.year <= f["year_max"])
    if f["km_max"] is not None:
        query = query.filter(Listing.odometer_km <= f["km_max"])
    if f["state"]:
        query = query.filter(Listing.location_state == f["state"])
    if f["channel"] == "marketplace":
        query = query.filter(Listing.source == SOURCE_FACEBOOK)
    elif f["channel"] == "auction":
        query = query.filter(Listing.source.in_(f["sites"] or list(AUCTION_SITES)))
    elif f["sites"]:
        query = query.filter(Listing.source.in_([SOURCE_FACEBOOK, *f["sites"]]))
    if f["kind"] == "car":
        query = query.filter(Listing.is_part.is_(False))
    elif f["kind"] == "part":
        query = query.filter(Listing.is_part.is_(True))
    if f["category_id"]:
        query = query.filter(Listing.categories.any(
            SearchCategory.id == f["category_id"]))

    query = query.order_by(_SORTS.get(f["sort"], _SORTS["newest"])())
    pagination = query.paginate(page=request.args.get("page", 1, type=int),
                                per_page=PER_PAGE, error_out=False)

    states = [s for (s,) in db.session.query(Listing.location_state)
              .filter(Listing.location_state.isnot(None))
              .distinct().order_by(Listing.location_state)]

    # Sorting by the seller's listing date is only meaningful once listings have
    # been enriched — before that the column is NULL. Count how many are missing
    # so the page can say so, instead of looking broken.
    undated = 0
    if f["sort"].startswith("listed"):
        undated = query.filter(Listing.posted_at.is_(None)).count()

    return {
        "pagination": pagination, "filters": f, "states": states, "undated": undated,
        "watched": watchlist.watched_ids(pagination.items),
        "source_labels": SOURCE_LABELS, "auction_sites": AUCTION_SITES,
        "brands": CarBrand.query.order_by(CarBrand.name).all(),
        "models": (CarModel.query.options(joinedload(CarModel.brand))
                   .order_by(CarModel.name).all()),
        "all_categories": SearchCategory.query.order_by(SearchCategory.name).all(),
    }


@facebook_bp.route("/")
def home():
    context = _listings_context()
    if request.headers.get("HX-Request"):
        return render_template("facebook_scraper/_listings_partial.html", **context)
    return render_template("facebook_scraper/listings.html", **context)


@facebook_bp.route("/listings/purge-unmatched", methods=["POST"])
def purge_unmatched():
    """Delete every listing that resolved to no model (maintenance.purge_unmatched).

    It rewrites the database, so it runs as a job under the same lock as a scrape
    rather than racing one."""
    count = unassigned_filter(Listing.query).count()
    if not count:
        flash("Nothing to delete — every listing is either matched or awaiting review.", "info")
        return redirect(request.referrer or url_for("facebook.home"))
    force = bool(request.form.get("force"))
    refusal = None if force else purge_refusal()
    if refusal:
        flash(refusal + " Re-submit to override if you're certain.", "error")
        return redirect(request.referrer or url_for("facebook.home", status="unmatched"))
    if start_refresh("purge-anyway" if force else "purge"):
        flash(f"Deleting {count} unmatched listing{'' if count == 1 else 's'}. "
              f"Review-pending listings are left alone.", "info")
    else:
        flash("A run is already in progress; try again when it finishes.", "warning")
    return redirect(request.referrer or url_for("facebook.home"))


@facebook_bp.route("/listing/<path:fb_id>")
def listing_detail(fb_id):
    listing = (Listing.query
               .options(joinedload(Listing.car_model).joinedload(CarModel.brand),
                        selectinload(Listing.photos),
                        selectinload(Listing.price_history))
               .filter_by(fb_id=fb_id).first())
    if listing is None:
        return render_template("facebook_scraper/404.html"), 404

    # Gallery images are fetched on first view rather than at scrape time.
    # Facebook's photo URLs expire, so this also refreshes them when stale.
    try:
        from .scrapers.detail import ensure_gallery
        ensure_gallery(listing)
    except Exception:
        logger.debug("Gallery fetch failed for %s", fb_id, exc_info=True)

    similar = []
    if listing.car_model_id:
        similar_q = Listing.query.filter(
            Listing.car_model_id == listing.car_model_id,
            Listing.fb_id != listing.fb_id,
            Listing.is_active.is_(True),
        )
        if listing.year:
            similar_q = similar_q.filter(Listing.year.between(listing.year - 2, listing.year + 2))
        similar = similar_q.order_by(Listing.price_amount.asc().nulls_last()).limit(6).all()

    return render_template(
        "facebook_scraper/listing_detail.html",
        listing=listing, similar=similar, verdict=verdicts.for_listing(fb_id),
        watched=db.session.get(WatchedListing, fb_id), trend=trends.link_for(listing),
        models=(CarModel.query.options(joinedload(CarModel.brand))
                .filter(CarModel.enabled.is_(True)).order_by(CarModel.name).all()),
    )


# ── Claude's verdicts on project cars ─────────────────────────────────────────
VERDICTS_PER_PAGE = 24


@facebook_bp.route("/verdicts", endpoint="verdicts")
def verdicts_page():
    filters = {"show": request.args.get("show") or "good", "channel": request.args.get("channel") or "all",
               "sort": request.args.get("sort") or "score", "ruled_out": bool(request.args.get("ruled_out"))}
    pagination = (verdicts.query(**filters).options(joinedload(ListingAnalysis.listing))
                  .paginate(page=request.args.get("page", 1, type=int), per_page=VERDICTS_PER_PAGE, error_out=False))
    return render_template("facebook_scraper/verdicts.html", filters=filters, pagination=pagination,
                           verdicts=[verdicts.view(row) for row in pagination.items])


# ── For a host's list of notifications ────────────────────────────────────────
NEW_FOR = timedelta(days=7)


@facebook_bp.route("/api/notices")
def notices():
    """Strong buys judged this week and still for sale, and what has happened to the cars
    being watched. A key stays the same for the same news, and changes with the price."""
    now = utcnow()
    out = watchlist.notices(now)
    bought = (verdicts.query(show="strong_buy", sort="newest").options(joinedload(ListingAnalysis.listing))
              .filter(ListingAnalysis.analysed_at >= now - NEW_FOR).limit(12).all())
    for row in bought:
        v, l = verdicts.view(row), row.listing
        out.append({"fb_id": l.fb_id, "key": f"facebook:buy:{l.fb_id}", "text": l.title or "(untitled)",
                    "detail": " · ".join(x for x in ("Strong buy", l.formatted_price, v["profit"] and f"{v['profit']} profit",
                                                     l.auction_ends_in if l.is_auction else None) if x)})
    for n in out:
        n["url"] = url_for("facebook.listing_detail", fb_id=n.pop("fb_id"))
    return jsonify(notices=out)


# ── Price trends ──────────────────────────────────────────────────────────────
@facebook_bp.route("/trends", endpoint="trends")
def trends_page():
    index = trends.models_index()
    make, model = (request.args.get("make") or "").lower(), (request.args.get("model") or "").lower()
    chosen = next((m for m in index if (m["make"], m["model"]) == (make, model)), index[0] if index else None)
    return render_template("facebook_scraper/trends.html", index=index, chosen=chosen,
                           state=(request.args.get("state") or trends.NATIONAL).upper(),
                           year=request.args.get("year", type=int))


@facebook_bp.route("/api/trends", endpoint="trends_data")
def trends_data():
    data = trends.series(request.args.get("make"), request.args.get("model"),
                         request.args.get("state") or trends.NATIONAL)
    if data is None:
        return jsonify(error="No price snapshots for that make and model"), 404
    return jsonify(data)


# ── The watchlist ─────────────────────────────────────────────────────────────
@facebook_bp.route("/watchlist", endpoint="watchlist")
def watchlist_page():
    return render_template("facebook_scraper/watchlist.html", rows=watchlist.rows())


@facebook_bp.route("/listing/<path:fb_id>/watch", methods=["POST"])
def listing_watch(fb_id):
    """on=1 watches it (and saves the note, when one is sent); on=0 stops."""
    listing = db.session.get(Listing, fb_id)
    if listing is None:
        return render_template("facebook_scraper/404.html"), 404
    on = request.form.get("on") != "0"
    if on:
        watchlist.watch(listing, request.form.get("note"))
    else:
        watchlist.unwatch(fb_id)
    if request.headers.get("HX-Request"):
        return render_template("facebook_scraper/_watch_star.html", fb_id=fb_id, on=on)
    if request.form.get("back") == "list":
        return redirect(url_for("facebook.watchlist"))
    return redirect(url_for("facebook.listing_detail", fb_id=fb_id))


@facebook_bp.route("/listing/<path:fb_id>/assign", methods=["POST"])
def listing_assign(fb_id):
    """Manually set (or clear) a listing's model.

    Setting one marks it ``manual``, which every future rebuild skips — the
    matcher will never quietly undo the decision. Clearing hands it back.
    """
    listing = db.session.get(Listing, fb_id)
    if listing:
        model_id = _int_or_none("model_id")
        if model_id:
            listing.car_model_id = model_id
            listing.match_source = "manual"
            listing.review_state = None
            listing.suggested_model_id = None
            flash("Assigned. Rebuilds will leave this listing alone from now on.", "info")
        else:
            # Hand back to the matcher: clear everything and let it re-score.
            listing.car_model_id = None
            listing.match_source = None
            listing.match_score = None
            listing.matched_keyword = None
            flash("Handed back to the matcher — it'll be re-scored on the next rematch.", "info")
        db.session.commit()
    return redirect(url_for("facebook.listing_detail", fb_id=fb_id))


# ── Taxonomy management ───────────────────────────────────────────────────────
@facebook_bp.route("/cars")
def cars():
    return render_template("facebook_scraper/cars.html", **_brand_tree_context())


@facebook_bp.route("/cars/test", methods=["POST"])
def cars_test():
    title = (request.form.get("title") or "").strip()
    candidates = score_title(title) if title else []
    return render_template("facebook_scraper/_test_results.html",
                           candidates=candidates, normalized=normalize(title))


@facebook_bp.route("/cars/brand", methods=["POST"])
def brand_add():
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("Brand name is required.", "error")
    elif CarBrand.query.filter(func.lower(CarBrand.name) == name.lower()).first():
        flash(f"Brand '{name}' already exists.", "warning")
    else:
        aliases = (request.form.get("aliases") or "").replace(",", "\n")
        db.session.add(CarBrand(name=name, aliases=aliases.strip(), enabled=True))
        db.session.commit()
    return redirect(url_for("facebook.cars"))


@facebook_bp.route("/cars/brand/<int:brand_id>/update", methods=["POST"])
def brand_update(brand_id):
    brand = db.session.get(CarBrand, brand_id)
    if brand:
        name = (request.form.get("name") or "").strip()
        if name:
            brand.name = name
        brand.aliases = (request.form.get("aliases") or "").replace(",", "\n").strip()
        brand.enabled = _checkbox("enabled")
        db.session.commit()
    return _render_brand_tree()


@facebook_bp.route("/cars/brand/<int:brand_id>/delete", methods=["POST"])
def brand_delete(brand_id):
    brand = db.session.get(CarBrand, brand_id)
    if brand:
        # Listings keep their row and history; SET NULL on the FK just unassigns
        # them, and the next rebuild re-scores against whatever taxonomy remains.
        # Say how many that is — losing a brand quietly orphans everything it
        # matched, which is easy to do and hard to notice.
        orphaned = Listing.query.filter(Listing.car_model_id.in_(
            db.session.query(CarModel.id).filter(CarModel.brand_id == brand.id))).count()
        name = brand.name
        db.session.delete(brand)
        db.session.commit()
        if orphaned:
            flash(f"Deleted {name}. {orphaned} listing(s) are now unmatched — they're "
                  f"still stored, and re-adding the brand plus a rematch will reclaim them.",
                  "warning")
    return _render_brand_tree()


@facebook_bp.route("/cars/model", methods=["POST"])
def model_add():
    brand = db.session.get(CarBrand, _int_or_none("brand_id") or 0)
    name = (request.form.get("name") or "").strip()
    if brand and name:
        search_term = (request.form.get("search_term") or "").strip()
        db.session.add(CarModel(
            brand_id=brand.id, name=name,
            # A sensible default beats an empty field: the broad
            # "<brand> <model>" search is what you want nine times in ten.
            search_term=search_term or f"{brand.name} {name}".lower(),
            enabled=True,
        ))
        db.session.commit()
    return _render_brand_tree()


@facebook_bp.route("/cars/model/<int:model_id>/update", methods=["POST"])
def model_update(model_id):
    model = db.session.get(CarModel, model_id)
    if model:
        name = (request.form.get("name") or "").strip()
        search_term = (request.form.get("search_term") or "").strip()
        if name:
            model.name = name
        if search_term:
            model.search_term = search_term
        model.aliases = (request.form.get("aliases") or "").replace(",", "\n").strip()
        model.search_with_brand = _checkbox("search_with_brand")
        model.match_threshold = _int_or_none("match_threshold")
        model.review_threshold = _int_or_none("review_threshold")
        model.priority = _int_or_none("priority") or 1
        model.require_brand = _checkbox("require_brand")
        model.enabled = _checkbox("enabled")
        db.session.commit()
    return _render_brand_tree()


@facebook_bp.route("/cars/model/<int:model_id>/delete", methods=["POST"])
def model_delete(model_id):
    model = db.session.get(CarModel, model_id)
    if model:
        db.session.delete(model)
        db.session.commit()
    return _render_brand_tree()


@facebook_bp.route("/cars/keyword", methods=["POST"])
def keyword_add():
    model = db.session.get(CarModel, _int_or_none("model_id") or 0)
    keyword = (request.form.get("keyword") or "").strip()
    if model and keyword:
        exists = ModelKeyword.query.filter_by(model_id=model.id, keyword=keyword).first()
        if not exists:
            db.session.add(ModelKeyword(
                model_id=model.id, keyword=keyword,
                is_negative=bool(request.form.get("is_negative")),
            ))
            db.session.commit()
    return _render_brand_tree()


@facebook_bp.route("/cars/keyword/<int:keyword_id>/delete", methods=["POST"])
def keyword_delete(keyword_id):
    keyword = db.session.get(ModelKeyword, keyword_id)
    if keyword:
        db.session.delete(keyword)
        db.session.commit()
    return _render_brand_tree()


# ── Parts dictionary (global, not per-model) ──────────────────────────────────
@facebook_bp.route("/cars/parts/load-defaults", methods=["POST"])
def parts_load_defaults():
    """Populate the dictionary with the built-in phrase list. Additive — your
    own terms are left alone, and re-running only fills gaps."""
    existing = {t.term.lower() for t in PartTerm.query.all()}
    added = 0
    for term in DEFAULT_PART_TERMS:
        if term.lower() not in existing:
            db.session.add(PartTerm(term=term, enabled=True))
            existing.add(term.lower())
            added += 1
    db.session.commit()
    flash(f"Loaded {added} part term{'' if added == 1 else 's'}. "
          f"Run a rematch to sort existing listings into cars and parts.", "info")
    return redirect(url_for("facebook.cars"))


@facebook_bp.route("/cars/parts/add", methods=["POST"])
def part_term_add():
    term = (request.form.get("term") or "").strip()
    if term and not PartTerm.query.filter(func.lower(PartTerm.term) == term.lower()).first():
        db.session.add(PartTerm(term=term, enabled=True))
        db.session.commit()
    return redirect(url_for("facebook.cars"))


@facebook_bp.route("/cars/parts/<int:term_id>/delete", methods=["POST"])
def part_term_delete(term_id):
    term = db.session.get(PartTerm, term_id)
    if term:
        db.session.delete(term)
        db.session.commit()
    return redirect(url_for("facebook.cars"))


# ── Categories (the second search axis) ───────────────────────────────────────
def _categories_context() -> dict:
    categories = (SearchCategory.query
                  .options(selectinload(SearchCategory.terms),
                           selectinload(SearchCategory.places),
                           joinedload(SearchCategory.location),
                           selectinload(SearchCategory.exclusions)
                           .joinedload(CategoryExclusion.brand),
                           selectinload(SearchCategory.exclusions)
                           .joinedload(CategoryExclusion.model)
                           .joinedload(CarModel.brand))
                  .order_by(SearchCategory.name).all())
    # Anchored on SearchCategory, not on the bare association table. A query
    # with no mapped entity is routed to the DEFAULT bind, which standalone
    # happens to be this database and embedded in the portal is a different
    # file entirely ("no such table: listing_categories"). Exactly the class of
    # bug that only shows up in one of the two run modes.
    member_counts = dict(
        db.session.query(SearchCategory.id, func.count(listing_categories.c.listing_id))
        .join(listing_categories, listing_categories.c.category_id == SearchCategory.id)
        .group_by(SearchCategory.id).all()
    )
    # Enabled anchors decide what a searchable term actually costs, which is the
    # number that makes the budget legible on the page.
    return {
        "categories": categories,
        "member_counts": member_counts,
        "anchor_count": SearchLocation.query.filter_by(enabled=True).count(),
        # Every anchor, enabled or not: pinning a category to one is what
        # enables it for that category.
        "anchors": SearchLocation.query.order_by(SearchLocation.sort_order,
                                                 SearchLocation.name).all(),
        "category_budget": category_budget(),
        "brands": CarBrand.query.order_by(CarBrand.name).all(),
        "models": (CarModel.query.options(joinedload(CarModel.brand))
                   .order_by(CarModel.name).all()),
        "has_defaults": bool(DEFAULT_CATEGORIES),
    }


@facebook_bp.route("/categories")
def categories():
    return render_template("facebook_scraper/categories.html", **_categories_context())


@facebook_bp.route("/categories/load-defaults", methods=["POST"])
def categories_load_defaults():
    """Create the built-in starter categories. Additive and idempotent — an
    existing category of the same name is left completely alone."""
    added = 0
    missing_anchors = []
    for spec in DEFAULT_CATEGORIES:
        if SearchCategory.query.filter(
                func.lower(SearchCategory.name) == spec["name"].lower()).first():
            continue
        # A starter pinned to an anchor this database doesn't have (seed.py not
        # run, or the anchor renamed) is created NATIONAL rather than refused,
        # and says so — a local hunt with no anchor would search nothing.
        anchor = None
        if spec.get("anchor"):
            anchor = SearchLocation.query.filter(
                func.lower(SearchLocation.name) == spec["anchor"].lower()).first()
            if anchor is None:
                missing_anchors.append(spec["anchor"])
        cat = SearchCategory(name=spec["name"], notes=spec.get("notes", ""),
                             min_price=spec.get("min_price"),
                             max_price=spec.get("max_price"),
                             location_id=anchor.id if anchor else None,
                             radius_km=spec.get("radius_km") if anchor else None,
                             exclude_parts=spec.get("exclude_parts", True))
        db.session.add(cat)
        db.session.flush()
        for term in spec.get("search", []):
            db.session.add(CategoryTerm(category_id=cat.id, term=term, search=True))
        for term in spec.get("match", []):
            db.session.add(CategoryTerm(category_id=cat.id, term=term, search=False))
        for term in spec.get("negative", []):
            db.session.add(CategoryTerm(category_id=cat.id, term=term,
                                        is_negative=True, search=False))
        added += 1
    db.session.commit()
    if added:
        flash(f"Created {added} categor{'y' if added == 1 else 'ies'}.", "info")
    else:
        flash("Nothing to add — those categories already exist.", "warning")
    for name in missing_anchors:
        flash(f"No anchor named '{name}'; created without one.", "warning")
    return redirect(url_for("facebook.categories"))


def _fb_scope() -> str:
    """The submitted Facebook scope, constrained to the known values so a
    tampered form can't store something the search code would not understand."""
    scope = request.form.get("fb_scope")
    return scope if scope in FB_SCOPES else "vehicles"


@facebook_bp.route("/categories/add", methods=["POST"])
def category_add():
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("Category name is required.", "error")
    elif SearchCategory.query.filter(
            func.lower(SearchCategory.name) == name.lower()).first():
        flash(f"Category '{name}' already exists.", "warning")
    else:
        location_id = _int_or_none("location_id")
        db.session.add(SearchCategory(
            name=name,
            notes=(request.form.get("notes") or "").strip(),
            min_price=_int_or_none("min_price"),
            max_price=_int_or_none("max_price"),
            location_id=location_id,
            # A radius only means anything for a pinned category.
            radius_km=_int_or_none("radius_km") if location_id else None,
            exclude_parts=_checkbox("exclude_parts"),
            allow_statutory_wo=_checkbox("allow_statutory_wo"),
            fb_scope=_fb_scope(),
            enabled=True,
        ))
        db.session.commit()
    return redirect(url_for("facebook.categories"))


@facebook_bp.route("/categories/<int:category_id>/update", methods=["POST"])
def category_update(category_id):
    cat = db.session.get(SearchCategory, category_id)
    if cat:
        name = (request.form.get("name") or "").strip()
        if name:
            cat.name = name
        cat.notes = (request.form.get("notes") or "").strip()
        cat.min_price = _int_or_none("min_price")
        cat.max_price = _int_or_none("max_price")
        cat.match_threshold = _int_or_none("match_threshold")
        cat.priority = _int_or_none("priority") or 1
        cat.enabled = _checkbox("enabled")
        cat.exclude_parts = _checkbox("exclude_parts")
        cat.allow_statutory_wo = _checkbox("allow_statutory_wo")
        cat.fb_scope = _fb_scope()
        cat.location_id = _int_or_none("location_id")
        cat.radius_km = _int_or_none("radius_km") if cat.location_id else None
        db.session.commit()
    return redirect(url_for("facebook.categories"))


@facebook_bp.route("/categories/<int:category_id>/delete", methods=["POST"])
def category_delete(category_id):
    cat = db.session.get(SearchCategory, category_id)
    if cat:
        # Membership rows go with it via the association's ON DELETE CASCADE.
        # The listings themselves are untouched, exactly as deleting a brand
        # leaves its listings in place and merely unassigned.
        name = cat.name
        db.session.delete(cat)
        db.session.commit()
        flash(f"Deleted '{name}'. Its listings are still there, just no longer "
              f"in that category.", "info")
    return redirect(url_for("facebook.categories"))


@facebook_bp.route("/categories/<int:category_id>/terms", methods=["POST"])
def category_term_add(category_id):
    """Add one or many terms at once.

    Comma- or newline-separated, because pasting in twenty match-only phrases at
    once is the normal way to build a category up.
    """
    cat = db.session.get(SearchCategory, category_id)
    if not cat:
        return redirect(url_for("facebook.categories"))

    is_negative = _checkbox("is_negative")
    # A negative term is never sent to Facebook — searching for "skyline" in
    # order to exclude Skylines would be exactly backwards.
    searchable = _checkbox("search") and not is_negative

    existing = {t.term.lower() for t in cat.terms}
    added = 0
    for term in (t.strip() for t in
                 (request.form.get("term") or "").replace("\n", ",").split(",")):
        if term and term.lower() not in existing:
            db.session.add(CategoryTerm(category_id=cat.id, term=term,
                                        is_negative=is_negative, search=searchable))
            existing.add(term.lower())
            added += 1
    if added:
        db.session.commit()
    return redirect(url_for("facebook.categories"))


@facebook_bp.route("/categories/terms/<int:term_id>/delete", methods=["POST"])
def category_term_delete(term_id):
    term = db.session.get(CategoryTerm, term_id)
    if term:
        db.session.delete(term)
        db.session.commit()
    return redirect(url_for("facebook.categories"))


@facebook_bp.route("/categories/terms/<int:term_id>/toggle-search", methods=["POST"])
def category_term_toggle_search(term_id):
    """Flip a term between searched and match-only. This is the budget dial that
    matters: a searched term costs one query per anchor, every rotation."""
    term = db.session.get(CategoryTerm, term_id)
    if term and not term.is_negative:
        term.search = not term.search
        db.session.commit()
    return redirect(url_for("facebook.categories"))


@facebook_bp.route("/categories/<int:category_id>/exclusions", methods=["POST"])
def category_exclusion_add(category_id):
    """Exclude a brand or a specific model from this category.

    The form posts "brand:12" or "model:34" in one field, so the picker can list
    both in a single grouped <select>.
    """
    cat = db.session.get(SearchCategory, category_id)
    kind, _, raw_id = (request.form.get("target") or "").strip().partition(":")
    if not cat or kind not in ("brand", "model"):
        return redirect(url_for("facebook.categories"))
    try:
        target_id = int(raw_id)
    except ValueError:
        return redirect(url_for("facebook.categories"))

    brand_id = target_id if kind == "brand" else None
    model_id = target_id if kind == "model" else None
    if not CategoryExclusion.query.filter_by(
            category_id=cat.id, brand_id=brand_id, model_id=model_id).first():
        db.session.add(CategoryExclusion(category_id=cat.id, brand_id=brand_id,
                                         model_id=model_id))
        db.session.commit()
    return redirect(url_for("facebook.categories"))


@facebook_bp.route("/categories/exclusions/<int:exclusion_id>/delete", methods=["POST"])
def category_exclusion_delete(exclusion_id):
    exclusion = db.session.get(CategoryExclusion, exclusion_id)
    if exclusion:
        db.session.delete(exclusion)
        db.session.commit()
    return redirect(url_for("facebook.categories"))


# ── Category places (the geography of a local category) ───────────────────────
@facebook_bp.route("/categories/<int:category_id>/places", methods=["POST"])
def category_place_add(category_id):
    """Add "City, STATE" labels by hand, one per line or semicolon-separated.

    Mostly the list is learned from the category's own searches; this is for a
    town the search hasn't happened to return yet. Not comma-separated: the
    labels themselves contain one.
    """
    cat = db.session.get(SearchCategory, category_id)
    if not cat:
        return redirect(url_for("facebook.categories"))
    existing = {place_key(p.label) for p in cat.places}
    added = 0
    for label in (l.strip() for l in
                  (request.form.get("label") or "").replace(";", "\n").split("\n")):
        if label and place_key(label) not in existing:
            db.session.add(CategoryPlace(category_id=cat.id, label=label, source="manual"))
            existing.add(place_key(label))
            added += 1
    if added:
        db.session.commit()
    return redirect(url_for("facebook.categories"))


@facebook_bp.route("/categories/places/<int:place_id>/toggle", methods=["POST"])
def category_place_toggle(place_id):
    """Disable (or re-enable) a place. Disabling is the right move for a learned
    town you don't want — deleting it would only have the next sweep learn it
    back."""
    place = db.session.get(CategoryPlace, place_id)
    if place:
        place.enabled = not place.enabled
        # Re-enabling a place the geocoder switched off is a decision: record
        # it so automation never switches it off again.
        if place.enabled and place.auto_disabled:
            place.user_override = True
        if place.enabled:
            place.auto_disabled = False
        db.session.commit()
    return redirect(url_for("facebook.categories"))


@facebook_bp.route("/categories/places/<int:place_id>/delete", methods=["POST"])
def category_place_delete(place_id):
    place = db.session.get(CategoryPlace, place_id)
    if place:
        db.session.delete(place)
        db.session.commit()
    return redirect(url_for("facebook.categories"))


@facebook_bp.route("/cars/rematch", methods=["POST"])
def rematch():
    """Full re-classification.

    Fast enough to run inline, but it rewrites every listing row — so it goes
    through the same lock as a scrape rather than racing one.
    """
    if start_refresh("rematch"):
        flash("Rematching every listing — manual assignments are left untouched.", "info")
    else:
        flash("A run is already in progress; the rematch will follow it.", "warning")
    return redirect(request.referrer or url_for("facebook.cars"))


# ── Scrape control ────────────────────────────────────────────────────────────
@facebook_bp.route("/refresh", methods=["POST"])
def refresh():
    job = request.form.get("job") or "all"
    if job not in PAGE_JOBS:
        return jsonify({"started": False, "error": "unknown job"}), 400
    started = start_refresh(job)
    if not started:
        return jsonify({"started": False, **get_status()}), 409
    return jsonify({"started": True, **get_status()})


@facebook_bp.route("/refresh/status")
def refresh_status():
    return jsonify(get_status())


# ── Review queue ──────────────────────────────────────────────────────────────
def _review_context(state: str) -> dict:
    listings = (Listing.query
                .options(joinedload(Listing.suggested_model).joinedload(CarModel.brand))
                .filter(Listing.review_state == state)
                .order_by(Listing.match_score.desc(), Listing.first_seen_at.desc())
                .limit(200).all())
    models = (CarModel.query
              .options(joinedload(CarModel.brand))
              .filter(CarModel.enabled.is_(True))
              .order_by(CarModel.name).all())
    counts = dict(
        db.session.query(Listing.review_state, func.count(Listing.fb_id))
        .filter(Listing.review_state.isnot(None))
        .group_by(Listing.review_state).all()
    )
    return {
        "listings": listings, "models": models, "state": state,
        "counts": {"pending": counts.get("pending", 0),
                   "dismissed": counts.get("dismissed", 0)},
    }


@facebook_bp.route("/review")
def review():
    state = request.args.get("state", "pending")
    if state not in ("pending", "dismissed"):
        state = "pending"
    return render_template("facebook_scraper/review.html", **_review_context(state))


@facebook_bp.route("/review/<path:fb_id>/assign", methods=["POST"])
def review_assign(fb_id):
    """Assign to a model, optionally teaching the matcher a keyword on the way.

    The keyword is what makes this converge: one added phrase means the next
    rebuild catches every similar listing without any further clicking.
    """
    listing = db.session.get(Listing, fb_id)
    model = db.session.get(CarModel, _int_or_none("model_id") or 0)
    if listing and model:
        keyword = (request.form.get("keyword") or "").strip()
        if keyword and not ModelKeyword.query.filter_by(model_id=model.id, keyword=keyword).first():
            db.session.add(ModelKeyword(model_id=model.id, keyword=keyword))

        listing.car_model_id = model.id
        listing.match_source = "manual"     # rebuilds must never undo this
        listing.review_state = None
        listing.suggested_model_id = None
        db.session.commit()
        logger.info("Manually assigned %s -> %s", fb_id, model.display_name)

    return render_template("facebook_scraper/_review_items.html",
                           **_review_context(request.args.get("state", "pending")))


@facebook_bp.route("/review/<path:fb_id>/dismiss", methods=["POST"])
def review_dismiss(fb_id):
    """Clear an item, or put a cleared one back. A dismissal survives rebuilds
    while the matcher keeps suggesting the same model."""
    listing = db.session.get(Listing, fb_id)
    target = request.form.get("state") or "dismissed"
    if listing and target in ("dismissed", "pending"):
        listing.review_state = target
        db.session.commit()

    current = "dismissed" if target == "pending" else "pending"
    return render_template("facebook_scraper/_review_items.html", **_review_context(current))


# ── Report switches ───────────────────────────────────────────────────────────
@facebook_bp.route("/reports")
def reports():
    from . import report_toggles
    return render_template("facebook_scraper/reports.html",
                           reports=report_toggles.REPORTS, states=report_toggles.states())


@facebook_bp.route("/reports/<name>/toggle", methods=["POST"])
def report_toggle(name):
    from . import report_toggles
    if name in report_toggles.REPORTS:
        on = not report_toggles.enabled(name)
        report_toggles.set_enabled(name, on)
        label = report_toggles.REPORTS[name].split(":")[0]
        flash(f"{label} switched {'on' if on else 'off'}. The next scheduled run follows it.",
              "success")
    return redirect(url_for("facebook.reports"))


# ── Coverage anchors ──────────────────────────────────────────────────────────
@facebook_bp.route("/locations")
def locations():
    anchors = SearchLocation.query.order_by(SearchLocation.sort_order, SearchLocation.name).all()
    counts = dict(
        db.session.query(Listing.found_via_location_id, func.count(Listing.fb_id))
        .filter(Listing.found_via_location_id.isnot(None))
        .group_by(Listing.found_via_location_id).all()
    )
    enabled_models = CarModel.query.filter_by(enabled=True).count()
    enabled_anchors = sum(1 for a in anchors if a.enabled)
    return render_template(
        "facebook_scraper/locations.html",
        anchors=anchors, counts=counts,
        pair_count=enabled_models * enabled_anchors,
    )


@facebook_bp.route("/locations/add", methods=["POST"])
def location_add():
    name = (request.form.get("name") or "").strip()
    try:
        lat = float(request.form.get("latitude"))
        lng = float(request.form.get("longitude"))
    except (TypeError, ValueError):
        flash("Latitude and longitude must be numbers.", "error")
        return redirect(url_for("facebook.locations"))

    if not name:
        flash("Anchor name is required.", "error")
    elif SearchLocation.query.filter(func.lower(SearchLocation.name) == name.lower()).first():
        flash(f"An anchor named '{name}' already exists.", "warning")
    else:
        db.session.add(SearchLocation(
            name=name, latitude=lat, longitude=lng,
            radius_km=_int_or_none("radius_km") or 500,
            sort_order=_int_or_none("sort_order") or 0,
            enabled=True,
        ))
        db.session.commit()
    return redirect(url_for("facebook.locations"))


@facebook_bp.route("/locations/<int:location_id>/update", methods=["POST"])
def location_update(location_id):
    anchor = db.session.get(SearchLocation, location_id)
    if anchor:
        anchor.radius_km = _int_or_none("radius_km") or anchor.radius_km
        anchor.enabled = _checkbox("enabled")
        db.session.commit()
    return redirect(url_for("facebook.locations"))


@facebook_bp.route("/locations/<int:location_id>/delete", methods=["POST"])
def location_delete(location_id):
    anchor = db.session.get(SearchLocation, location_id)
    if anchor:
        # A local category is defined by its anchor. Deleting the anchor under
        # it would leave a hunt that searches nowhere, so refuse until it has
        # been unpinned or re-pinned on the Categories page.
        pinned = SearchCategory.query.filter_by(location_id=anchor.id).all()
        if pinned:
            names = ", ".join(c.name for c in pinned)
            flash(f"'{anchor.name}' is the anchor for: {names}. Unpin first.", "error")
            return redirect(url_for("facebook.locations"))
        db.session.delete(anchor)
        db.session.commit()
    return redirect(url_for("facebook.locations"))


# ── Errors ────────────────────────────────────────────────────────────────────
@facebook_bp.errorhandler(404)
def not_found(e):
    return render_template("facebook_scraper/404.html"), 404


@facebook_bp.errorhandler(500)
def server_error(e):
    db.session.rollback()
    return render_template("facebook_scraper/500.html"), 500
