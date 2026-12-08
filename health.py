"""Turn run signals into alerts (alerts.py): dead Facebook session, failing auction sources.

Each function takes what a runner step already returned, decides, and raises or
clears an alert. They never raise (alert bookkeeping must not fail a run).
The Claude CLI pause raises its own alerts, in analysis/claude_pause.py.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from . import alerts
from .logging_setup import logger

SESSION_KEY = "fb_session_expired"
THROTTLE_KEY = "fb_search_throttled"
# This many searched pairs in a row with no listings at all is not a quiet day,
# it is a dead session or a blocked account. Counted across runs, since a run
# on the daily search allowance searches only a pair or two.
EMPTY_PAIRS_NEEDED = 20
AUCTION_FAILING_AFTER = timedelta(hours=24)

SESSION_FIX = ("Copy a fresh instance/storage_state.json and instance/gql_session.json to "
               "the server from a machine where init_session.py was run (log in to "
               "Facebook there), or run import_cookies.py with cookies exported from your "
               "browser. Then `python tasks.py bootstrap` to check.")


THROTTLE_FIX = ("Facebook is still logged in (listing pages load) but returns no search "
                "results for this account, which it does after heavy search volume. Check "
                "by searching Marketplace in a browser logged in as the same account: if "
                "that is empty too, the block is on the account and a fresh login will not "
                "help; it lifts on its own (usually within days). Until search answers, "
                "each run sends one probe search instead of the full sweep. If search works "
                "in the browser, log in again (init_session.py or import_cookies.py) and "
                "copy instance/storage_state.json and instance/gql_session.json to the "
                "server. Lowering FB_SWEEP_BUDGET / FB_CATEGORY_BUDGET makes a repeat "
                "less likely.")


# While the login is dead, how often a run tries it again (a fresh login file
# is tried at once). Every half hour would keep showing Facebook dead cookies.
LOGIN_RETRY_HOURS = 6


def session_dead() -> bool:
    """True while the fb_session_expired alert is up: search runs logged out."""
    try:
        return any(a.get("key") == SESSION_KEY for a in alerts.active())
    except Exception:
        return False


def session_failed(reason: str) -> None:
    """A logged-in search found the login dead (expired, checkpoint). Search
    carries on logged out; the alert says what to do."""
    try:
        _raise_session(f"Logged-in search failed, so search is running logged out "
                       f"(first page only): {reason[:300]}")
    except Exception as exc:
        logger.warning("session alert failed: %s", exc)


def session_recovered() -> None:
    alerts.clear_alert(SESSION_KEY)
    alerts.reset_counter("fb_empty_runs")


def should_retry_login(now: datetime | None = None) -> bool:
    """Whether this run should try the dead login again: at once when the
    login file has changed since the last try (a fresh init_session.py copy),
    else every LOGIN_RETRY_HOURS. Records the try."""
    from .scrapers.session import STORAGE_STATE_PATH
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        mtime = os.path.getmtime(STORAGE_STATE_PATH)
    except OSError:
        mtime = None

    def mutate(state):
        last = state.get("login_retry") or {}
        at = last.get("at")
        due = (mtime is not None and mtime != last.get("mtime")) or at is None or (
            now - datetime.fromisoformat(at) >= timedelta(hours=LOGIN_RETRY_HOURS))
        if due:
            state["login_retry"] = {"at": now.isoformat(), "mtime": mtime}
        return due
    return bool(alerts._update_state(mutate))


def search_throttled() -> bool:
    """True while the fb_search_throttled alert is up (search.main backs off)."""
    try:
        return any(a.get("key") == THROTTLE_KEY for a in alerts.active())
    except Exception:
        return False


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

    Searched pairs that saw no listings add up across runs. When 20 in a row
    have come back empty: if listing pages still loaded this run (enrichment or
    the recheck reached Facebook), the account is blocked from search
    (``fb_search_throttled``); otherwise the session is dead
    (``fb_session_expired``). Any sweep that sees listings clears both and resets
    the counts. A run that searched nothing proves nothing and changes nothing.
    """
    try:
        search = steps.get("search")
        if not isinstance(search, dict):
            return
        if search.get("throttled") or search.get("logged_out"):
            # A run that swept logged out (account blocked, or login dead):
            # what it saw says nothing about the account. Its probe decides.
            return
        if (search.get("seen") or 0) > 0:
            alerts.reset_counter("fb_empty_runs")
            alerts.reset_counter("fb_search_empty_runs")
            alerts.clear_alert(SESSION_KEY)
            alerts.clear_alert(THROTTLE_KEY)
            return
        pairs = int(search.get("pairs") or 0)
        if pairs <= 0:
            return
        detail, recheck = steps.get("detail"), steps.get("recheck")
        pages_load = ((isinstance(detail, dict) and (detail.get("enriched") or detail.get("gone")))
                      or (isinstance(recheck, dict) and (recheck.get("live") or recheck.get("gone"))))
        if pages_load:
            # Item pages still load, so the login is alive, but search sees
            # nothing: Facebook is blocking search for this account.
            empty = alerts.bump_counter("fb_search_empty_runs", pairs)
            if empty >= EMPTY_PAIRS_NEEDED:
                alerts.raise_alert(
                    THROTTLE_KEY, alerts.CRITICAL,
                    "Facebook search returns nothing for this login",
                    f"The last {empty} searches saw no listings, while listing pages "
                    "still loaded.", THROTTLE_FIX)
            return
        empty = alerts.bump_counter("fb_empty_runs", pairs)
        if empty >= EMPTY_PAIRS_NEEDED:
            _raise_session(f"The last {empty} searches saw no listings, and listing "
                           "pages could not be fetched either.")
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
