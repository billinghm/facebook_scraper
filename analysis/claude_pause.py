"""Pause the analysis reports while the Claude CLI can't be used.

When the owner's subscription is out of usage (5-hour or weekly), the CLI is
logged out on the server, or Anthropic is overloaded, EVERY call fails the same
way. Without this the reports charged each candidate a retry attempt, and after
three strikes (a day, at four fixer runs a day) every pending listing was
abandoned for good, with nobody told.

So a failure of those kinds does three things instead (see :func:`handle_outcome`):
the listing is left exactly as it was, the run stops calling the CLI, and a
small shared file, ``instance/claude_pause.json``, records the pause so the next
run (of EITHER report) skips the CLI without spending a call to find out. The
pause is also recorded as an alert (alerts.py) for the portal's daily digest;
this app sends no email of its own.

State file: ``{kind, until, first_seen, last_seen, message}``, all
times naive UTC ISO. ``until`` is the parsed reset time, else a default per kind;
an auth pause has no ``until`` and ends only on a successful call or
``tasks.py claude-resume``. An expired pause is retried with ONE listing; a
success clears it, another failure of the same kind extends it.

Alerts: ``claude_usage_limit`` / ``claude_logged_out`` / ``claude_overloaded``,
raised while the pause stands and removed when it is cleared.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta

from ..logging_setup import logger
from ..models import utcnow
from .. import alerts
from . import claude_cli
from .claude_cli import AUTH, OVERLOADED, PAUSING_KINDS, USAGE_LIMIT

_INSTANCE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "instance")
PAUSE_PATH = os.path.join(_INSTANCE, "claude_pause.json")

DEFAULT_LIMIT_MINUTES = 60
OVERLOADED_MINUTES = 15
_BRISBANE_OFFSET = timedelta(hours=10)     # no daylight saving; for display only


# -- State file ----------------------------------------------------------------
def _iso(value: datetime | None) -> str | None:
    return value.replace(microsecond=0).isoformat() if value else None


def _parse(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def read_state() -> dict | None:
    """The pause file as a dict (``until``/``first_seen``... as strings), or None
    when absent or unreadable."""
    try:
        with open(PAUSE_PATH, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) and state.get("kind") else None


def _write_state(state: dict) -> None:
    """Atomic: write a temp file beside it, then replace, so a reader (the other
    report, or ``claude-status``) never sees half a file."""
    os.makedirs(os.path.dirname(PAUSE_PATH), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(PAUSE_PATH), prefix=".claude_pause.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)
        os.replace(tmp, PAUSE_PATH)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def clear() -> bool:
    """Remove the pause (and its alerts). True if there was a pause."""
    for key in ALERT_KEYS.values():
        alerts.clear_alert(key)
    try:
        os.unlink(PAUSE_PATH)
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning("couldn't clear %s: %s", PAUSE_PATH, exc)
        return False


def is_expired(state: dict, now: datetime | None = None) -> bool:
    """Auth pauses (no ``until``) never expire by themselves."""
    until = _parse(state.get("until"))
    return until is not None and until <= (now or utcnow())


def active_pause(now: datetime | None = None) -> dict | None:
    """The pause state if the CLI must not be called right now, else None."""
    state = read_state()
    if state and not is_expired(state, now):
        return state
    return None


# -- Describing it ---------------------------------------------------------------
def default_minutes(kind: str) -> int | None:
    if kind == USAGE_LIMIT:
        try:
            return max(1, int(os.environ.get("CLAUDE_PAUSE_LIMIT_MINUTES", DEFAULT_LIMIT_MINUTES)))
        except ValueError:
            return DEFAULT_LIMIT_MINUTES
    if kind == OVERLOADED:
        return OVERLOADED_MINUTES
    return None                                       # auth: until fixed


def brisbane_text(value: datetime | str | None) -> str:
    if isinstance(value, str):
        value = _parse(value)
    if value is None:
        return "until it is fixed"
    local = value + _BRISBANE_OFFSET
    return f"{local:%a %d %b %H:%M} Brisbane time"


ALERT_KEYS = {USAGE_LIMIT: "claude_usage_limit", AUTH: "claude_logged_out",
              OVERLOADED: "claude_overloaded"}


def _alert_text(state: dict) -> tuple[str, str, str, str]:
    """(severity, title, detail, fix) for the alert describing this pause."""
    kind, until = state["kind"], state.get("until")
    if kind == USAGE_LIMIT:
        return (alerts.WARNING, "Claude usage limit reached; analysis paused",
                f"The MX-5 and fixer reports stopped calling the Claude CLI; paused until "
                f"{brisbane_text(until)}. No listing was charged a retry. "
                f"CLI said: {state.get('message') or 'n/a'}",
                "Nothing to do: the first run after the reset tries one listing and "
                "carries on. To retry sooner run `python tasks.py claude-resume`.")
    if kind == AUTH:
        return (alerts.CRITICAL, "Claude CLI is logged out on the server",
                f"The reports cannot analyse anything and are paused. No listing was "
                f"charged a retry. CLI said: {state.get('message') or 'n/a'}",
                "As the service user run `claude`, then `/login` and sign in with the "
                "subscription account; then `python tasks.py claude-resume`.")
    return (alerts.WARNING, "Claude is overloaded; analysis paused briefly",
            f"Anthropic reported an overload or server error; paused until "
            f"{brisbane_text(until)}. CLI said: {state.get('message') or 'n/a'}",
            "Nothing to do; the reports retry automatically.")


def sync_alert(state: dict) -> None:
    """Make the alerts file say exactly this pause (and no other Claude one)."""
    for kind, key in ALERT_KEYS.items():
        if kind != state["kind"]:
            alerts.clear_alert(key)
    severity, title, detail, fix = _alert_text(state)
    alerts.raise_alert(ALERT_KEYS[state["kind"]], severity, title, detail, fix)


# -- Starting a pause --------------------------------------------------------------
def record_failure(outcome: dict, now: datetime | None = None) -> dict:
    """Record a usage_limit/auth/overloaded failure as the pause (and its alert).

    A failure of the same kind as the pause already on file extends it, keeping
    ``first_seen``; a different kind replaces it. Returns the new state.
    """
    now = now or utcnow()
    kind = outcome["error_kind"]
    reset_at = outcome.get("reset_at")
    minutes = default_minutes(kind)
    if reset_at and reset_at > now:
        until = reset_at
    elif minutes is not None:
        until = now + timedelta(minutes=minutes)
    else:
        until = None

    old = read_state()
    same = bool(old) and old.get("kind") == kind
    state = {"kind": kind, "until": _iso(until),
             "first_seen": (old or {}).get("first_seen") if same else _iso(now),
             "last_seen": _iso(now),
             "message": str(outcome.get("error") or "")[:300]}
    if not state["first_seen"]:
        state["first_seen"] = _iso(now)
    _write_state(state)
    sync_alert(state)
    logger.warning("Claude CLI paused (%s) until %s: %s", kind,
                   state["until"] or "fixed", state["message"])
    return state


# -- What the report loops call -------------------------------------------------------
def start_of_run(stats: dict, now: datetime | None = None) -> bool:
    """Call at the top of a report run. Repairs rows an earlier version damaged,
    then returns True (after noting it in ``stats``) if the CLI must not be used."""
    try:
        fixed = repair_rows()
        if fixed:
            stats["repaired"] = fixed
            logger.info("reset retry counts on %d analysis row(s) that had only hit a "
                        "usage/auth/overload failure", fixed)
    except Exception as exc:                   # repair is a courtesy, never fatal
        logger.error("claude pause repair failed: %s", exc)
    state = active_pause(now)
    if not state:
        return False
    sync_alert(state)
    stats["paused"] = state["kind"]
    stats["resume_after"] = state.get("until")
    logger.warning("Claude analysis paused (%s) until %s; skipping every CLI call this run",
                   state["kind"], state.get("until") or "fixed")
    return True


def handle_outcome(outcome: dict, stats: dict, now: datetime | None = None) -> bool:
    """Look at one CLI result. True means STOP the run and do not record this
    outcome on the listing. A success clears any pause that was on file."""
    if outcome.get("ok"):
        if read_state():
            clear()
            logger.info("Claude CLI works again; pause cleared")
        return False
    if outcome.get("error_kind") not in PAUSING_KINDS:
        return False
    state = record_failure(outcome, now)
    stats["aborted"] = state["kind"]
    stats["resume_after"] = state.get("until")
    return True


# -- Repairing earlier damage ------------------------------------------------------------
def repair_rows() -> int:
    """Give back the retries that usage/auth/overload failures took.

    Finds ListingAnalysis rows whose stored error classifies as one of those and
    resets ``attempts`` (0 for an error row, 1 for a stale-but-ok row that only
    failed a re-analysis, whose error is cleared). Idempotent: rows already at
    their reset value are not touched, so a second call returns 0. Needs an app
    context. Returns the number of rows changed.
    """
    from ..db_instance import db
    from ..models import ListingAnalysis

    changed = 0
    rows = (ListingAnalysis.query
            .filter(ListingAnalysis.error.isnot(None), ListingAnalysis.attempts > 0)
            .all())
    for row in rows:
        error = row.error or ""
        if error.startswith("CLI succeeded but returned no structured_output"):
            continue                             # model text, not an API failure
        kind, _ = claude_cli.classify_error(error)
        if kind not in PAUSING_KINDS:
            continue
        if row.status == "error":
            row.attempts = 0
        elif row.status == "ok" and row.result_json:
            if row.attempts <= 1 and not row.error:
                continue
            row.attempts = 1
            row.error = None
        else:
            continue
        changed += 1
    if changed:
        db.session.commit()
    return changed


# -- tasks.py commands ------------------------------------------------------------------------
def describe(state: dict | None, now: datetime | None = None) -> str:
    if not state:
        return "Claude analysis is not paused."
    now = now or utcnow()
    until = _parse(state.get("until"))
    if until is None:
        status = "paused until fixed (clear with `tasks.py claude-resume`)"
    elif until <= now:
        status = "pause expired; the next report run will try one listing"
    else:
        status = f"paused until {brisbane_text(until)}"
    return (f"Claude analysis: {state['kind']}, {status}\n"
            f"  first seen {state.get('first_seen')} UTC, last seen {state.get('last_seen')} UTC\n"
            f"  {state.get('message') or ''}")
