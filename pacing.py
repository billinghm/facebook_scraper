"""How the scraper paces its Facebook requests: quiet hours, random gaps
between requests, and the small daily allowance of logged-in requests.

* **Quiet hours** (``FB_QUIET_HOURS``, default ``23:30-06:30`` server time):
  no Facebook request at all, scheduled or not, except in a run started by
  hand from the dashboard. Each edge moves by up to ``FB_QUIET_JITTER_MIN``
  minutes (20), differently every day, so the first and last request of the
  day don't land on the same minute. An empty ``FB_QUIET_HOURS`` turns it off.
* **Gaps:** every Facebook request (search or listing page) waits a random
  ``FB_MIN_INTERVAL``..``FB_MAX_INTERVAL`` seconds (3..12) after the one
  before it, whichever module made it.
* **Logged-in allowance** (``FB_LOGGED_IN_PER_DAY``, 15): the logged-in
  searches the report refreshes may make, a token bucket like the search
  allowance, holding at most ``FB_LOGGED_IN_BURST`` (6).
"""
from __future__ import annotations

import json
import os
import random
import time
from datetime import datetime

from .logging_setup import logger

_INSTANCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "instance")
LOGGED_IN_PATH = os.path.join(_INSTANCE, "logged_in_budget.json")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# ── Quiet hours ───────────────────────────────────────────────────────────────
_manual = False


def set_manual(on: bool) -> None:
    """A run started by hand: quiet hours don't apply to it."""
    global _manual
    _manual = bool(on)


def _parse_hhmm(text: str) -> int:
    h, m = text.strip().split(":")
    return int(h) * 60 + int(m)


def _jitter(day, edge: str) -> int:
    span = int(_env_float("FB_QUIET_JITTER_MIN", 20))
    if span <= 0:
        return 0
    return random.Random(f"{day.isoformat()}/{edge}").randint(-span, span)


def quiet_window(day) -> tuple[int, int] | None:
    """(start, end) of the quiet hours on ``day`` in minutes after midnight,
    jitter included, or None when there are none."""
    spec = os.environ.get("FB_QUIET_HOURS", "23:30-06:30").strip()
    if not spec:
        return None
    try:
        start, end = (_parse_hhmm(p) for p in spec.split("-"))
    except ValueError:
        logger.warning("FB_QUIET_HOURS %r isn't HH:MM-HH:MM; no quiet hours", spec)
        return None
    return start + _jitter(day, "start"), end + _jitter(day, "end")


def is_quiet(now: datetime | None = None) -> bool:
    """Whether ``now`` (local server time) falls in the quiet hours."""
    now = now or datetime.now()
    window = quiet_window(now.date())
    if window is None:
        return False
    start, end = window
    minute = now.hour * 60 + now.minute
    if start <= end:
        return start <= minute < end
    return minute >= start or minute < end


def quiet_now() -> bool:
    """True when this process must not contact Facebook now."""
    return not _manual and is_quiet()


# ── Gaps between requests ─────────────────────────────────────────────────────
_last_request_at = 0.0


def min_interval() -> float:
    return max(0.0, _env_float("FB_MIN_INTERVAL", 3.0))


def max_interval() -> float:
    lo = min_interval()
    return max(lo, _env_float("FB_MAX_INTERVAL", lo * 4))


def wait() -> None:
    """Sleep out a random gap since the last Facebook request, then note this one."""
    global _last_request_at
    gap = random.uniform(min_interval(), max_interval())
    remaining = gap - (time.monotonic() - _last_request_at)
    if remaining > 0:
        time.sleep(remaining)
    _last_request_at = time.monotonic()


# ── The logged-in allowance ───────────────────────────────────────────────────
def logged_in_per_day() -> float:
    return max(0.0, _env_float("FB_LOGGED_IN_PER_DAY", 15))


def logged_in_burst() -> float:
    return max(1.0, _env_float("FB_LOGGED_IN_BURST", 6))


def logged_in_available(now: datetime | None = None) -> float:
    now = now or datetime.utcnow()
    try:
        with open(LOGGED_IN_PATH, encoding="utf-8") as fh:
            state = json.load(fh)
        tokens, last = float(state["tokens"]), datetime.fromisoformat(state["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return logged_in_burst()
    hours = max(0.0, (now - last).total_seconds() / 3600.0)
    return min(logged_in_burst(), tokens + hours * logged_in_per_day() / 24.0)


def spend_logged_in(count: int, now: datetime | None = None) -> None:
    now = now or datetime.utcnow()
    tokens = logged_in_available(now) - count
    try:
        os.makedirs(os.path.dirname(LOGGED_IN_PATH), exist_ok=True)
        tmp = LOGGED_IN_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"tokens": round(tokens, 3), "at": now.isoformat()}, fh)
        os.replace(tmp, LOGGED_IN_PATH)
    except OSError as exc:
        logger.warning("Couldn't save the logged-in allowance: %s", exc)


__all__ = ["set_manual", "is_quiet", "quiet_now", "quiet_window", "wait",
           "min_interval", "max_interval", "logged_in_available", "spend_logged_in"]
