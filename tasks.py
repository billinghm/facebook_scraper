"""CLI entry point for scheduled / manual scrapes.

Runs one named pipeline as a standalone process — OUTSIDE gunicorn/gevent —
under the shared cross-process lock in runner.py. Used by the systemd timers on
the server, and launched as a detached subprocess by the dashboard buttons.

Works whether invoked by absolute path (``python tasks.py all``, how systemd
calls it) or as a module (``python -m facebook_scraper.tasks all``).

Usage:
    python tasks.py all              # sweep + enrich + match  (what the timers run)
    python tasks.py search           # sweep + match only
    python tasks.py detail           # enrich + match only
    python tasks.py recheck          # re-verify classified listings are still for sale, + match
    python tasks.py rematch          # re-classify, no network
    python tasks.py bootstrap        # (re)capture the GraphQL credentials
    python tasks.py all --manual     # also clears the dashboard marker
    python tasks.py all --limit 1    # scan a single pair, for a first smoke test
    python tasks.py purge-unmatched         # dry run: count listings matching no model
    python tasks.py purge-unmatched --yes   # delete them (disk reclamation only)
    python tasks.py wait-idle        # block until no scrape is running, then exit
    python tasks.py price-snapshot   # record today's resale prices (also runs in "all")
    python tasks.py price honda jazz 2009   # resale estimate from Facebook comparables
    python tasks.py setup-mx5        # create the "MX-5 Parts" category (idempotent)
    python tasks.py report-mx5       # analyse new MX-5 candidates with the Claude CLI,
                                     # email the matches (MX5_MAX_PER_RUN caps usage)
    python tasks.py report-fixers    # recheck shortlist, analyse new Brisbane fixer prospects,
                                     # email them (FIXER_MAX_PER_RUN caps usage)
"""
import os
import sys

# Put apps/ on sys.path so `facebook_scraper` imports whether run standalone or
# from within the portal tree (same trick as app.py).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from facebook_scraper.logging_setup import logger


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    source = "scheduled"
    if "--manual" in argv:
        argv.remove("--manual")
        source = "manual"

    # --limit N caps the sweep budget for this run. The reason it's an env var
    # rather than a parameter: the budget is read at import time by search.py,
    # and every entry point should honour the same knob.
    if "--limit" in argv:
        i = argv.index("--limit")
        try:
            os.environ["FB_SWEEP_BUDGET"] = str(int(argv[i + 1]))
            del argv[i:i + 2]
        except (IndexError, ValueError):
            logger.error("--limit needs a number, e.g. --limit 1")
            return 2

    cmd = argv[0] if argv else "all"

    # Resale estimate for one make/model[/year]. Read-only: it never searches
    # Facebook (that's ensure_comps, which needs the lock), so it's safe to run
    # any time, including while a scrape is going.
    if cmd == "price":
        if len(argv) < 3:
            logger.error("Usage: tasks.py price <make> <model> [year]")
            return 2
        from facebook_scraper.app import app
        from facebook_scraper.pricing import estimate_resale
        year = None
        if len(argv) > 3:
            try:
                year = int(argv[3])
            except ValueError:
                logger.error("Year must be a number, e.g. 2009")
                return 2
        with app.app_context():
            est = estimate_resale(argv[1], argv[2], year)
        for key in ("make", "model", "year", "n", "median", "p25", "p75",
                    "est_sold_median", "confidence", "year_window", "method"):
            print(f"  {key:<16} {est.get(key)}")
        return 0

    # wait-idle deliberately does NOT build the Flask app or touch the DB.
    if cmd == "wait-idle":
        from facebook_scraper.runner import wait_until_idle
        return 0 if wait_until_idle() else 1

    # Credential capture needs no app context or DB either. Exposed here rather
    # than as `python -m ...` because that only resolves when the *parent*
    # directory is the working directory, which is a trap.
    if cmd == "bootstrap":
        from facebook_scraper.scrapers.bootstrap import main as run_bootstrap
        return run_bootstrap()

    # Bring an existing database up to date with columns added since it was
    # created. Runs automatically on app startup; exposed here for the server,
    # where the portal's own app.py is what boots the database.
    if cmd == "migrate":
        from facebook_scraper.app import app
        from facebook_scraper.models import ensure_schema
        with app.app_context():
            applied = ensure_schema()
        print(f"Added: {', '.join(applied)}" if applied else "Schema already up to date.")
        return 0

    # Seed the "MX-5 Parts" hunt. Idempotent: an existing category is left alone.
    if cmd == "setup-mx5":
        from facebook_scraper.analysis.mx5_parts import setup_category
        from facebook_scraper.app import app
        with app.app_context():
            outcome = setup_category()
        if outcome["created"]:
            print(f"Created category 'MX-5 Parts' (id {outcome['id']}, {outcome['terms']} terms).")
        else:
            print(f"Category 'MX-5 Parts' already exists (id {outcome['id']}, "
                  f"{outcome['terms']} terms); left alone.")
        return 0

    # Re-derive columns from payloads already on disk. No network, no
    # re-scrape: raw_search_json was kept precisely so a field nobody thought
    # to extract could be filled in later.
    if cmd == "backfill":
        import json as _json
        from facebook_scraper.app import app
        from facebook_scraper.db_instance import db
        from facebook_scraper.models import Listing, VEHICLE_CATEGORY_ID

        with app.app_context():
            rows = Listing.query.filter(Listing.raw_search_json.isnot(None),
                                        Listing.fb_category_id.is_(None)).all()
            filled = 0
            for listing in rows:
                try:
                    cat = _json.loads(listing.raw_search_json).get(
                        "marketplace_listing_category_id")
                except ValueError:
                    continue
                if cat:
                    listing.fb_category_id = str(cat)
                    filled += 1
            db.session.commit()

            total = Listing.query.count()
            known = Listing.query.filter(Listing.fb_category_id.isnot(None)).count()
            cars = Listing.query.filter(
                Listing.fb_category_id == VEHICLE_CATEGORY_ID).count()
            print(f"Back-filled fb_category_id on {filled} listing(s).")
            print(f"  {known:,} of {total:,} now carry a category")
            if known:
                print(f"  {cars:,} are vehicles ({cars / known * 100:.1f}%), "
                      f"{known - cars:,} are not")
        return 0

    # Deletion is the one irreversible thing here, so it reports first and acts
    # only when explicitly told to.
    if cmd == "purge-unmatched":
        from facebook_scraper.app import app
        from facebook_scraper.db_instance import db
        from facebook_scraper.models import Listing
        from facebook_scraper.routes import unassigned_filter
        from facebook_scraper.scrapers.images import delete_images

        with app.app_context():
            doomed = unassigned_filter(Listing.query).all()
            pending = Listing.query.filter_by(review_state="pending").count()
            print(f"{len(doomed)} unmatched listing(s) would be deleted "
                  f"({pending} awaiting review are excluded).")
            if "--yes" not in argv:
                print("Dry run. Re-run with --yes to delete.")
                return 0

            paths = [l.thumbnail_path for l in doomed]
            for listing in doomed:
                paths.extend(p.local_path for p in listing.photos)
                db.session.delete(listing)
            db.session.commit()
            files = delete_images(paths)
            print(f"Deleted {len(doomed)} listing(s) and {files} cached image(s).")
        return 0

    from facebook_scraper.runner import JOBS, run_job
    if cmd not in JOBS:
        logger.error("Unknown command '%s'. Valid: %s, wait-idle", cmd, ", ".join(JOBS))
        return 2

    # Build the app (and DB) only for a real run.
    from facebook_scraper.app import app
    with app.app_context():
        result = run_job(cmd, source=source)

    # Non-zero exit on failure so systemd marks the unit failed (visible in
    # `systemctl status` / journalctl).
    return 0 if result.get("success") else 1


if __name__ == "__main__":
    sys.exit(main())
