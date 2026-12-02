"""Turn run signals into alerts (alerts.py): dead Facebook session, failing auction sources.

Each function takes what a runner step already returned, decides, and raises or
clears an alert. They never raise (alert bookkeeping must not fail a run).
The Claude CLI pause raises its own alerts, in analysis/claude_pause.py.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import alerts
from .logging_setup import logger

SESSION_KEY = "fb_session_expired"
# A sweep this big that sees nothing is not a quiet day, it is a dead session.
EMPTY_SWEEP_MIN_PAIRS = 10
EMPTY_RUNS_NEEDED = 2
AUCTION_FAILING_AFTER = timedelta(hours=24)

SESSION_FIX = ("Copy a fresh instance/storage_state.json and instance/gql_session.json to "
               "the server from a machine where init_session.py was run (log in to "
               "Facebook there), or run import_cookies.py with cookies exported from your "
               "browser. Then `python tasks.py bootstrap` to check.")


def _raise_session(detail: str) -> None:
    alerts.raise_alert(SESSION_KEY, alerts.CRITICAL,
                       "Facebook session has expired; scraping is blind", detail, SESSION_FIX)


def session_bootstrap_failed(reason: str) -> None:
    """The credential capture could not even see a search request."""
    try:
        _raise_session(f"Capturing Facebook credentials failed: {reason[:300]}")
    except Exception as exc:
        logger.warning("session alert failed: %s", exc)


def check_session(steps: dict) -> None:
    """After a job: ``steps`` is ``result["steps"]`` (step key -> its stats).

    A sweep over >= 10 pairs that saw no listings, while enrichment (if it ran
    and had work) also got nothing, counts as one dead run; two in a row raise
    the alert. Any sweep that sees listings clears it and resets the count. A
    job without a big enough sweep proves nothing and changes nothing.
    """
    try:
        search = steps.get("search")
        if not isinstance(search, dict):
            return
        if (search.get("seen") or 0) > 0:
            alerts.reset_counter("fb_empty_runs")
            alerts.clear_alert(SESSION_KEY)
            return
        if (search.get("pairs") or 0) < EMPTY_SWEEP_MIN_PAIRS:
            return
        detail = steps.get("detail")
        if isinstance(detail, dict) and (detail.get("enriched") or detail.get("gone")):
            return                      # enrichment still reaches Facebook: not the session
        runs = alerts.bump_counter("fb_empty_runs")
        if runs >= EMPTY_RUNS_NEEDED:
            _raise_session(f"The last {runs} sweeps scanned {search.get('pairs')}+ searches "
                           "and saw no listings, and listing pages could not be fetched "
                           "either.")
    except Exception as exc:
        logger.warning("session check failed: %s", exc)


def check_auctions(stats: dict, attempted_ok: set[str] | None = None,
                   now: datetime | None = None) -> None:
    """After an auction ingest. ``stats["failed"]`` maps source -> error;
    ``attempted_ok`` is the sources that fetched at least one query without
    failing this run. A source failing on every attempt for 24 hours raises
    ``auction_<source>_failing``; its next success clears it."""
    try:
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        for source, error in (stats.get("failed") or {}).items():
            key = f"auction_{source}"
            started = alerts.note_failure(key, now)
            if started and now - started >= AUCTION_FAILING_AFTER:
                alerts.raise_alert(
                    f"{key}_failing", alerts.WARNING,
                    f"Auction source {source} has been failing for over 24 hours",
                    f"Every fetch since {started:%Y-%m-%d %H:%M} UTC failed; latest error: "
                    f"{str(error)[:250]}",
                    f"Check `python tasks.py auction-test {source}`. The site may have "
                    "changed its API or blocked this server; the adapter is "
                    f"scrapers/auctions/{source}.py.", now)
        for source in attempted_ok or ():
            if source in (stats.get("failed") or {}):
                continue
            key = f"auction_{source}"
            alerts.note_success(key)
            alerts.clear_alert(f"{key}_failing")
    except Exception as exc:
        logger.warning("auction alert check failed: %s", exc)
