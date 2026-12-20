"""Single-writer scrape runner shared by every entry point.

All scrapes — the dashboard buttons, the systemd timers and the ``tasks.py``
CLI — funnel through :func:`run_job`, which holds a cross-process file lock for
the whole run. That guarantees only ONE process writes the (shared, WAL-mode)
SQLite database at a time, regardless of who triggered it.

Coordination happens entirely through files in ``instance/`` (next to the DB,
computed relative to this package so standalone and portal resolve to the same
paths):

* ``scrape.lock``            — OS-level exclusive lock (auto-released on crash)
* ``scrape_status.json``     — current/last run state, read by the dashboard
* ``manual_refresh.pending`` — marker so repeated button clicks / multiple
                               gunicorn workers coalesce into one queued run
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone

from .analysis.fixers import backfill_and_rescore as run_fixer_rescore
from .analysis.fixers import main as run_fixers_report, refresh_searches as run_fixers_refresh
from .analysis.mx5_parts import main as run_mx5_report, refresh_searches as run_mx5_refresh
from .geo import main as run_geocode_places
from . import health, pacing
from .logging_setup import logger
from .valuation import main as run_market_prices
from .watchlist import run as run_watchlist
from .maintenance import purge_unmatched, purge_unmatched_anyway, run_backfill
from .matcher import run_matching
from .pricing import take_snapshot as run_price_snapshot
from .scrapers.auctions.ingest import main as run_auctions, main_photos as run_auction_photos
from .scrapers.auctions.slattery_sold import main as run_slattery_sold
from .scrapers.auctions.last_bids import main as run_last_bids
from .scrapers.detail import main as run_detail, recheck as run_recheck
from .scrapers.detail import report_fill as run_report_fill
from .scrapers.search import main as run_search

# Cross-process lock. Imported defensively (this codebase keeps optional deps
# soft so the app still imports), but scraping FAILS CLOSED without it rather
# than risk two writers corrupting the DB — see run_job.
try:
    from filelock import FileLock, Timeout
    _HAVE_FILELOCK = True
except Exception:  # pragma: no cover - depends on the environment
    FileLock = None
    Timeout = Exception
    _HAVE_FILELOCK = False


_INSTANCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "instance")
LOCK_PATH = os.path.join(_INSTANCE, "scrape.lock")
STATUS_PATH = os.path.join(_INSTANCE, "scrape_status.json")
MARKER_PATH = os.path.join(_INSTANCE, "manual_refresh.pending")

# Longest a queued run waits for the active one before giving up. A full sweep
# with pacing can take many minutes; a queued manual refresh waits it out.
LOCK_TIMEOUT = 3600
# A manual marker older than this is treated as stale (its subprocess died
# without clearing it) so the button can never wedge permanently.
MARKER_STALE_AFTER = 3600


# ── Pipeline definition ───────────────────────────────────────────────────────
STEPS = {
    "search":  ("Marketplace sweep", run_search),
    "detail":  ("Listing enrichment", run_detail),
    "recheck": ("Availability recheck", run_recheck),
    "match":   ("Taxonomy matching", run_matching),
    # Fills fb_category_id from the raw search payloads when any are missing
    # (pricing comparables need it). A single indexed lookup when there is
    # nothing to do.
    "backfill_categories": ("Category backfill", run_backfill),
    # Geocodes the "Town, STATE" labels local categories learned and switches off
    # the ones far outside their radius. Network (Nominatim, 1 req/s) but capped
    # by FB_GEOCODE_BUDGET and never raises: it must not fail or delay a run.
    "geocode_places": ("Place geocoding", run_geocode_places),
    # Price history. DB-only and idempotent per day (a second run updates
    # that day's rows), so it can ride along with every scrape.
    "price_snapshot": ("Price history snapshot", run_price_snapshot),
    # What each car for sale is worth, for the "below market" mark. DB-only.
    "market_prices": ("Market prices", run_market_prices),
    # The watchlist's email: price drops, auctions about to end, cars gone.
    "watchlist": ("Watchlist", run_watchlist),
    # Not a scrape: it spends the owner's Claude usage on listings already in
    # the DB. It lives here anyway because it writes the DB, and everything that
    # writes the DB goes through the one lock.
    "mx5_report": ("MX-5 parts report", run_mx5_report),
    # Fresh Facebook searches for exactly what the MX-5 report reads (MX-5s,
    # the MX-5 Parts category, Skylines), outside the
    # daily search allowance.
    "mx5_refresh": ("MX-5 / Skyline search refresh", run_mx5_refresh),
    "fixers_report": ("Fixer prospect report", run_fixers_report),
    "fixers_refresh": ("Fixer Cars search refresh", run_fixers_refresh),
    # Enrich what a report refresh just found, before matching and the report.
    "report_fill": ("Listing enrichment before a report", run_report_fill),
    # One-off after a scoring change: the cheap model fills in the job type for
    # stored analyses that predate it, then every stored score is recomputed.
    "fixer_rescore": ("Fixer re-score", run_fixer_rescore),
    # Auction sources (Pickles, Manheim, Grays, Slattery): lots become Listing
    # rows with source != 'facebook'. Writes the DB, hence the lock.
    "auctions": ("Auction sources", run_auctions),
    "auction_photos": ("Auction thumbnails", run_auction_photos),
    # Sold prices of ended Slattery lots (public lot pages), into AuctionSale.
    # Capped by SLATTERY_SOLD_BUDGET page fetches; never raises.
    "slattery_sold": ("Slattery sold prices", run_slattery_sold),
    # The last real bid seen on lots that have now closed (Grays shows bids;
    # nobody but Slattery shows a sale price). Lower-bound evidence; never raises.
    "last_bids": ("Auction last bids", run_last_bids),
    # The one bulk delete. Rewrites the DB, hence the lock.
    "purge": ("Delete unmatched listings", purge_unmatched),
    "purge_anyway": ("Delete unmatched listings", purge_unmatched_anyway),
}

# Named jobs = ordered lists of steps.
#   search  → sweep + classify, without the per-listing enrichment cost
#   detail  → enrichment + reclassify (attributes sharpen the match)
#   rematch → DB-only rebuild, for after a keyword edit
#   all     → the full pipeline; what the timers run
JOBS = {
    "search":  ["search", "match"],
    "detail":  ["detail", "match"],
    # recheck: re-fetch classified listings' pages (still for sale? price now?)
    # then rematch, since a price change can move a listing in or out of a
    # category's bounds.
    "recheck": ["recheck", "match"],
    "rematch": ["match"],
    # all: also snapshots prices. It is the job that runs whenever the server
    # is up, so history accrues on every day the box is on — a dedicated
    # daily timer would just miss the days it happened to be off.
    "all":     ["backfill_categories", "search", "geocode_places", "detail", "recheck", "match", "price_snapshot",
                "market_prices", "watchlist"],
    # market-prices: just the estimates (tasks.py market-prices).
    "market-prices": ["market_prices"],
    # geocode-places: manual backfill (tasks.py geocode-places [--limit N]).
    "geocode-places": ["geocode_places"],
    "price-snapshot": ["price_snapshot"],
    # report-mx5: analyse unanalysed MX-5 candidates with the Claude CLI, then
    # email the matches. Deliberately NOT part of "all" — it costs usage, so it
    # runs on its own timer, capped by MX5_MAX_PER_RUN.
    # Its searches and their fill-ins run first, so the report sees listings
    # found minutes ago: search, match (a model match ranks a listing for
    # enrichment), enrich, match again (descriptions sharpen it), report.
    "report-mx5": ["mx5_refresh", "match", "report_fill", "match", "mx5_report"],
    # report-fixers: recheck the shortlist, analyse new Brisbane fixer prospects
    # with the Claude CLI, email them. Not in "all" for the same reason. The
    # Fixer Cars searches and their fill-ins first, as for the MX-5 report.
    "report-fixers": ["fixers_refresh", "match", "report_fill", "match", "fixers_report"],
    "fixer-rescore": ["fixer_rescore"],
    # auctions: fetch lots from the auction sites, classify them, then download
    # thumbnails for the ones that matched. Deliberately NOT part of "all": it
    # has its own six-hourly timer and its own budget (FB_AUCTION_BUDGET), and
    # the Facebook pipeline must not wait on, or be slowed by, a third-party site.
    # slattery_sold records what the Slattery lots that have ended since sold for.
    "auctions": ["auctions", "slattery_sold", "last_bids", "match", "watchlist", "auction_photos"],
    # slattery-sold: manual run (tasks.py slattery-sold [--limit N] [--backfill N]).
    "slattery-sold": ["slattery_sold"],
    # purge: delete the listings matching no model (tasks.py purge-unmatched --yes).
    # purge-anyway skips its "that's nearly everything" check.
    "purge": ["purge"],
    "purge-anyway": ["purge_anyway"],
}
# What a page may start by name (/refresh). Not the reports, which spend the owner's
# Claude usage, nor the deletes: those have their own buttons or the command line.
PAGE_JOBS = ("all", "search", "detail", "recheck", "rematch")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── Status file (read by the dashboard, written only by the lock holder) ──────
def _atomic_write(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)   # atomic on POSIX and Windows


def _write_status(**fields) -> None:
    try:
        _atomic_write(STATUS_PATH, fields)
    except Exception:
        logger.exception("Failed to write scrape status file")


def _run_died() -> bool:
    """True when the status file says "running" but nobody holds the run lock: the run
    was killed (a power cut, a restart) before it could write its ending. The holder
    writes the file before letting go, so it is read again once the lock proves free."""
    if not _HAVE_FILELOCK:
        return False
    lock = FileLock(LOCK_PATH)
    try:
        lock.acquire(timeout=0)
    except (Timeout, OSError):
        return False
    try:
        with open(STATUS_PATH, encoding="utf-8") as fh:
            return bool(json.load(fh).get("running"))
    except (OSError, ValueError, AttributeError):
        return False
    finally:
        lock.release()


def read_status() -> dict:
    """Current run state for the dashboard. Never raises."""
    try:
        with open(STATUS_PATH, encoding="utf-8") as fh:
            status = json.load(fh)
    except (FileNotFoundError, ValueError):
        status = {"running": False, "result": None}
    if status.get("running") and _run_died():
        status.update(running=False,
                      result={"success": False, "new_listings": 0, "error": "The run stopped before it finished.",
                                "warnings": [], "job": status.get("job"), "steps": {}})
    # A fresh manual marker means a run is queued even before its subprocess has
    # taken the lock and written running=True — reflect that so the UI keeps
    # spinning instead of briefly reporting idle.
    status["running"] = bool(status.get("running")) or manual_marker_active()
    status.setdefault("result", None)
    return status


# ── Manual marker (dedupe button clicks across the gunicorn workers) ──────────
def create_manual_marker() -> bool:
    """Atomically claim the single manual-refresh slot.

    Returns True if THIS caller created the marker (and should launch the run),
    False if one is already pending/active. Atomic via O_EXCL, so concurrent
    workers and double-clicks can't double-spawn.
    """
    os.makedirs(_INSTANCE, exist_ok=True)
    if manual_marker_active():
        return False
    try:
        fd = os.open(MARKER_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(_now_iso())
    return True


def note_manual_pid(pid: int) -> None:
    """Record which process the marker stands for, so it stops counting if that dies.
    Only into an existing marker: a quick run may already have finished and cleared it."""
    try:
        with open(MARKER_PATH, "r+", encoding="utf-8") as fh:
            fh.seek(0)
            fh.write(str(int(pid)))
            fh.truncate()
    except OSError:
        pass


def _marker_process_gone() -> bool:
    """True when the marker names a process that is no longer our job. Only where /proc
    can say so (Linux); elsewhere the marker's age decides, as before."""
    try:
        with open(MARKER_PATH, encoding="utf-8") as fh:
            pid = int(fh.read())                    # a date until the process is known
    except (OSError, ValueError):
        return False
    if not os.path.isdir("/proc/self"):
        return False
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return b"tasks.py" not in fh.read()     # empty for a process that was killed
    except FileNotFoundError:
        return True
    except OSError:
        return False


def manual_marker_active() -> bool:
    try:
        age = time.time() - os.path.getmtime(MARKER_PATH)
    except OSError:
        return False
    if age > MARKER_STALE_AFTER or _marker_process_gone():
        clear_manual_marker()
        return False
    return True


def clear_manual_marker() -> None:
    try:
        os.remove(MARKER_PATH)
    except OSError:
        pass


# ── The single entry point every scrape goes through ──────────────────────────
def run_job(job_name: str, source: str = "scheduled") -> dict:
    """Run a named pipeline under the cross-process lock.

    Must be called inside an active Flask application context (the steps use
    db). ``source`` is free-text for logging; use "manual" for dashboard runs so
    the marker is cleared on completion.
    """
    steps = JOBS.get(job_name)
    if steps is None:
        raise ValueError(f"Unknown job '{job_name}'. Valid: {', '.join(JOBS)}")

    result = {"success": True, "new_listings": 0, "error": None,
              "warnings": [], "job": job_name, "steps": {}}

    from . import report_toggles
    if not report_toggles.job_enabled(job_name):
        # Switched off on the Reports page: not an error, nothing to wait for.
        logger.info("Job '%s' skipped: its report is switched off", job_name)
        result["skipped"] = "switched off"
        if source == "manual":
            clear_manual_marker()
        return result

    if not _HAVE_FILELOCK:
        result["success"] = False
        result["error"] = ("filelock is not installed — refusing to scrape to avoid "
                           "concurrent DB corruption. Run `pip install -r requirements.txt`.")
        logger.error(result["error"])
        _write_status(running=False, result=result, finished_at=_now_iso())
        if source == "manual":
            clear_manual_marker()
        return result

    os.makedirs(_INSTANCE, exist_ok=True)
    lock = FileLock(LOCK_PATH)
    acquired = False
    try:
        logger.info("Job '%s' (%s) waiting for scrape lock...", job_name, source)
        lock.acquire(timeout=LOCK_TIMEOUT)
        acquired = True
        logger.info("=== Scrape job '%s' started (%s) ===", job_name, source)
        pacing.set_manual(source == "manual")      # quiet hours don't stop a hand-started run
        _write_status(running=True, job=job_name, source=source,
                      started_at=_now_iso(), result=None)

        for key in steps:
            label, fn = STEPS[key]
            try:
                logger.info("--- %s ---", label)
                ret = fn() or {}
                result["steps"][key] = ret
                if key == "search":
                    result["new_listings"] = ret.get("new", 0)
            except Exception as exc:
                # One failing step shouldn't lose the others' work.
                logger.exception("%s failed", label)
                result["warnings"].append(f"{label}: {exc}")

        health.check_session(result["steps"])      # never raises
        if result["warnings"]:
            result["success"] = False
            result["error"] = result["warnings"][0]
        logger.info("=== Scrape job '%s' complete: %s ===", job_name, result)
        return result

    except Timeout:
        # Never acquired → do NOT touch the status file (the active run owns it).
        result["success"] = False
        result["error"] = (f"another scrape held the lock for over {LOCK_TIMEOUT}s; "
                           f"job '{job_name}' skipped")
        logger.error(result["error"])
        return result
    finally:
        if acquired:
            _write_status(running=False, result=result, finished_at=_now_iso())
            lock.release()
        if source == "manual":
            clear_manual_marker()


def wait_until_idle(timeout: float = LOCK_TIMEOUT) -> bool:
    """Block until no scrape holds the lock, then return True. Used by deploy
    scripts to wait out an in-flight scrape before pulling code."""
    if not _HAVE_FILELOCK:
        logger.warning("wait_until_idle: filelock unavailable — assuming idle")
        return True
    os.makedirs(_INSTANCE, exist_ok=True)
    lock = FileLock(LOCK_PATH)
    try:
        logger.info("wait_until_idle: waiting for any running scrape to finish...")
        lock.acquire(timeout=timeout)
        lock.release()
        logger.info("wait_until_idle: no scrape running")
        return True
    except Timeout:
        logger.error("wait_until_idle: a scrape held the lock for over %ss", timeout)
        return False
