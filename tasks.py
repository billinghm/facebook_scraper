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
    python tasks.py geocode-places [--limit N]   # geocode learned place labels, auto-disable far ones
    python tasks.py price honda jazz 2009   # resale estimate from Facebook comparables
    python tasks.py setup-mx5        # create the "MX-5 Parts" category (idempotent)
    python tasks.py report-mx5       # analyse new MX-5 candidates with the Claude CLI,
                                     # email the matches (MX5_MAX_PER_RUN caps usage)
    python tasks.py report-fixers    # recheck shortlist, analyse new Brisbane fixer prospects,
                                     # email them (FIXER_MAX_PER_RUN caps usage)
    python tasks.py auctions         # fetch auction lots (Pickles, Manheim, Grays, Slattery) + match
    python tasks.py auctions --source pickles --limit 2   # smoke test: one source, two queries
    python tasks.py auction-test pickles mazda mx-5       # one adapter fetch, printed, nothing written
    python tasks.py slattery-sold [--limit N] [--backfill N]   # record sold prices of ended Slattery lots
                                     # (--backfill N: also N never-seen lot ids from the sitemap; opt-in)
    python tasks.py sold mazda mx-5 [year]   # auction sold history (read-only)
    python tasks.py check-config     # read-only: SMTP, Claude CLI login, sessions, timers (no secrets printed)
    python tasks.py test-email       # send one test email (or write the dry-run file if SMTP is unset)
    python tasks.py claude-status    # read-only: is analysis paused (usage limit / logged out / overloaded)?
    python tasks.py claude-resume    # clear that pause and give back retries it cost; next run tries again
"""
import os
import sys

# Put apps/ on sys.path so `facebook_scraper` imports whether run standalone or
# from within the portal tree (same trick as app.py).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Load this app's .env BEFORE anything from the package is imported. Several
# modules read environment variables at import time (models.py thresholds,
# pricing.py), and not every command builds the app (bootstrap, auction-test,
# check-config), so relying on app.py to load it is too late and too narrow.
# Values already in the environment (systemd Environment= lines) win over .env.
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:
    pass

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
            # The auction run has its own budget; one flag caps whichever
            # command is being smoke-tested.
            os.environ["FB_AUCTION_BUDGET"] = os.environ["FB_SWEEP_BUDGET"]
            os.environ["FB_GEOCODE_BUDGET"] = os.environ["FB_SWEEP_BUDGET"]
            os.environ["SLATTERY_SOLD_BUDGET"] = os.environ["FB_SWEEP_BUDGET"]
            del argv[i:i + 2]
        except (IndexError, ValueError):
            logger.error("--limit needs a number, e.g. --limit 1")
            return 2

    # --backfill N: also look at N lot ids from Slattery's sitemap we never saw.
    if "--backfill" in argv:
        i = argv.index("--backfill")
        try:
            os.environ["SLATTERY_SOLD_BACKFILL"] = str(int(argv[i + 1]))
            del argv[i:i + 2]
        except (IndexError, ValueError):
            logger.error("--backfill needs a number, e.g. --backfill 20")
            return 2

    # --source X limits an `auctions` run to one source.
    if "--source" in argv:
        i = argv.index("--source")
        try:
            os.environ["FB_AUCTION_SOURCES"] = argv[i + 1]
            del argv[i:i + 2]
        except IndexError:
            logger.error("--source needs a name, e.g. --source pickles")
            return 2

    cmd = argv[0] if argv else "all"

    # Server readiness. Neither builds the app, touches the DB or takes the lock.
    if cmd == "check-config":
        from facebook_scraper.config_check import check_config
        return check_config()
    if cmd == "test-email":
        from facebook_scraper.config_check import test_email
        return test_email()

    # Report on/off switches (report_toggles.py): `reports`, `reports off fixers`.
    if cmd == "reports":
        from facebook_scraper import report_toggles
        if len(argv) >= 3 and argv[1] in ("on", "off"):
            try:
                report_toggles.set_enabled(argv[2], argv[1] == "on")
            except ValueError as exc:
                print(exc)
                return 2
        elif len(argv) > 1:
            print("Usage: tasks.py reports [on|off <" + "|".join(report_toggles.REPORTS) + ">]")
            return 2
        for name, on in report_toggles.states().items():
            print(f"{'ON ' if on else 'OFF'}  {name:7} {report_toggles.REPORTS[name]}")
        return 0

    # Claude CLI pause (analysis/claude_pause.py). Status is read-only and needs
    # no app; resume also repairs retry counts, so it builds the app.
    if cmd == "claude-status":
        from facebook_scraper.analysis import claude_pause
        print(claude_pause.describe(claude_pause.read_state()))
        return 0
    if cmd == "claude-resume":
        from facebook_scraper.analysis import claude_pause
        from facebook_scraper.app import app
        had = claude_pause.clear()
        with app.app_context():
            fixed = claude_pause.repair_rows()
        print("Pause cleared." if had else "There was no pause.")
        print(f"Reset retries on {fixed} analysis row(s) that had only hit a usage/login/overload failure.")
        return 0

    # A manual backfill should clear the whole backlog, not one run's budget.
    if cmd == "geocode-places":
        os.environ.setdefault("FB_GEOCODE_BUDGET", "1000")

    # One adapter fetch, printed. Read-only and lock-free: no app, no DB, so it
    # is safe beside a running scrape and is how an adapter is checked by hand.
    if cmd == "auction-test":
        if len(argv) < 2:
            logger.error("Usage: tasks.py auction-test <source> [make] [model] [state]")
            return 2
        import importlib
        from facebook_scraper.scrapers.auctions.base import (AuctionQuery,
                                                             AuctionSourceError, SOURCES)
        name = argv[1].lower()
        if name not in SOURCES:
            logger.error("Unknown source '%s'. Valid: %s", name, ", ".join(SOURCES))
            return 2
        try:
            adapter = importlib.import_module(
                f"facebook_scraper.scrapers.auctions.{name}")
        except Exception as exc:
            logger.error("Adapter '%s' can't be loaded: %s: %s", name, type(exc).__name__, exc)
            return 1
        query = AuctionQuery(
            make=argv[2] if len(argv) > 2 else None,
            model=argv[3] if len(argv) > 3 else None,
            state=argv[4].upper() if len(argv) > 4 else None, max_pages=1)
        try:
            lots = adapter.fetch(query)
        except AuctionSourceError as exc:
            logger.error("%s fetch failed: %s", name, exc)
            return 1
        print(f"{len(lots)} lot(s) from {name} for {query}")
        for lot in lots:
            price = "no price" if lot.price is None else f"${lot.price:,.0f}"
            end = lot.auction_end.strftime("%d %b %H:%M UTC") if lot.auction_end else "no end"
            where = f"{lot.location_text or '?'}" + ("" if lot.lat is not None else " (no coords)")
            print(f"  {lot.listing_id:<22} {price:>9} [{lot.price_kind or '-'}] {end:<17} "
                  f"{(lot.title or '')[:48]:<48} {where}")
            cond = [x for x in (lot.damage, lot.wovr) if x]
            if cond or lot.driveable is False or lot.starts is False:
                print(f"      {' | '.join(cond)}  driveable={lot.driveable} starts={lot.starts} "
                      f"keys={lot.has_keys}  photos={len(lot.image_urls)}")
        return 0

    # Auction sold history for one make/model[/year]. Read-only and lock-free,
    # like `price`. Wholesale hammer prices: never part of the resale estimate.
    if cmd == "sold":
        if len(argv) < 3:
            logger.error("Usage: tasks.py sold <make> <model> [year]")
            return 2
        from facebook_scraper.app import app
        from facebook_scraper.pricing import (AUCTION_NOTE, auction_sold_rows,
                                              auction_sold_summary)
        year = None
        if len(argv) > 3:
            try:
                year = int(argv[3])
            except ValueError:
                logger.error("Year must be a number, e.g. 2009")
                return 2
        with app.app_context():
            summary = auction_sold_summary(argv[1], argv[2], year)
            rows = auction_sold_rows(argv[1], argv[2], year)
        print(f"  {AUCTION_NOTE}")
        span = f"year +/-{summary['window']} of {year}" if year is not None else "all years"
        print(f"  {'sold':<16} {summary['n']} ({span}; passed in: {summary['passed_in']})")
        for label in ("clean", "damaged"):
            b = summary[label]
            if b["n"]:
                print(f"  {label:<16} n={b['n']} median ${b['median']:,} "
                      f"(IQR ${b['p25']:,}-${b['p75']:,}, range ${b['min']:,}-${b['max']:,})")
            else:
                print(f"  {label:<16} none")
        for r in rows:
            cond = " ".join(x for x in (r.damage, r.wovr) if x) or "clean"
            if r.driveable is False:
                cond += " (not driveable)"
            price = f"${r.sold_price:,}" if r.sold_price else r.outcome.replace("_", " ")
            km = f"{r.odometer_km:,} km" if r.odometer_km else "km ?"
            when = f"{r.ended_at:%Y-%m-%d}" if r.ended_at else "----------"
            print(f"    {when}  {r.year or '----'}  {km:>11}  {r.state or '--':<3} "
                  f"{cond[:38]:<38} {price:>10}  {r.make or ''} {r.model or ''} {r.variant or ''}"[:150])
        return 0

    # Resale estimate for one make/model[/year]. Read-only: it never searches
    # Facebook (that's ensure_comps, which needs the lock), so it's safe to run
    # any time, including while a scrape is going.
    if cmd == "price":
        if len(argv) < 3:
            logger.error("Usage: tasks.py price <make> <model> [year]")
            return 2
        from facebook_scraper.app import app
        from facebook_scraper.pricing import auction_sold_summary, estimate_resale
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
                    "est_sold_median", "confidence", "year_window", "scope", "method"):
            print(f"  {key:<16} {est.get(key)}")
        # Both prices: the Brisbane-biased figure above is the one that matters;
        # the national one is every comparable, unweighted and unadjusted.
        def money(value):
            return "n/a" if value is None else f"${value:,.0f}"
        for name, block in (("Brisbane", est.get("home")), ("National", est.get("national"))):
            if block:
                print(f"  {name:<16} {money(block['median'])} (IQR {money(block['p25'])}-"
                      f"{money(block['p75'])}, est. sold {money(block['est_sold_median'])}, "
                      f"n={block['n']})")
            else:
                print(f"  {name:<16} no estimate")
        tiers = est.get("tiers") or {}
        print(f"  {'tiers':<16} Brisbane {tiers.get('home', 0)}, QLD {tiers.get('state', 0)}, "
              f"interstate {tiers.get('interstate', 0)}")
        proxy = est.get("sold_proxy") or {}
        print(f"  {'sold proxy':<16} {money(proxy.get('median'))} from {proxy.get('n', 0)} "
              f"sold/gone listing(s) (last asking price), {proxy.get('unconfirmed', 0)} "
              "unconfirmed")
        factor = est.get("regional_factor") or {}
        print(f"  {'regional factor':<16} {factor.get('factor')} ({factor.get('reason')})")
        # Context only: wholesale auction hammer prices, not part of the estimate.
        from facebook_scraper.pricing import auction_sold_line
        with app.app_context():
            auction = auction_sold_summary(argv[1], argv[2], year)
        print(f"  {'auction sold':<16} {auction_sold_line(auction) or 'none recorded'}"
              "  [wholesale; not in the estimate]")
        return 0

    # What the fixer report would send now, written to the outbox, never sent.
    if cmd == "fixer-preview":
        from facebook_scraper.analysis import fixers
        from facebook_scraper.app import app
        limit = int(argv[1]) if len(argv) > 1 and argv[1].isdigit() else 30
        with app.app_context():
            out = fixers.preview(limit)
        for new, old, title, price, line in out["rows"]:
            old_txt = f"{old:.0f}" if isinstance(old, (int, float)) else "-"
            print(f"{new:5.0f} (was {old_txt:>3})  {title}  ${price or 0:,.0f}")
            print(f"        {line}")
        print(f"{out['facebook']} Facebook, {out['auction']} auction -> {out['paths'].get('html')}")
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
                  f"{outcome['terms']} terms); left alone"
                  + (", except that statutory write-offs are now allowed." if
                     outcome.get("allow_statutory_wo_set") else "."))
        return 0

    # Re-derive columns from payloads already on disk. No network, no
    # re-scrape: raw_search_json was kept precisely so a field nobody thought
    # to extract could be filled in later.
    if cmd == "backfill":
        from facebook_scraper.app import app
        from facebook_scraper.maintenance import backfill_fb_category_ids
        from facebook_scraper.models import Listing, VEHICLE_CATEGORY_ID

        with app.app_context():
            # The same step the `all` job runs automatically.
            filled = backfill_fb_category_ids()["filled"]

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
