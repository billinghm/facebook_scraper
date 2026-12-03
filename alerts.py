"""Active problems, for the portal's daily digest to read.

facebook_scraper does NOT email about its own failures. It records what is wrong
right now in ``instance/alerts.json`` and removes each entry when the problem
resolves; a separate portal job reads the file and builds one digest::

    {"app": "facebook_scraper", "updated_at": "<ISO>",
     "alerts": [{"key", "severity" ("critical"|"warning"), "title", "detail",
                 "fix", "since", "last_seen"}]}

``since`` is kept while the same key stays active; ``last_seen`` moves on every
re-raise. All times are timezone-aware UTC ISO strings.

Everything here is best effort and NEVER raises: alert bookkeeping must not fail
a scrape or a report. Reads tolerate a missing or corrupt file. Writes are
atomic (temp file + ``os.replace``) and the read-modify-write is serialised with
a file lock, so a report and a scrape running together cannot lose an update.

A second small file, ``instance/alert_state.json``, holds the counters the
checks need ("failing since", "empty sweeps in a row"); it is not part of the
digest contract.
"""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
from datetime import datetime, timezone

from .logging_setup import logger

try:
    from filelock import FileLock
except Exception:          # pragma: no cover - depends on the environment
    FileLock = None

APP = "facebook_scraper"
_INSTANCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "instance")
ALERTS_PATH = os.path.join(_INSTANCE, "alerts.json")
STATE_PATH = os.path.join(_INSTANCE, "alert_state.json")
LOCK_PATH = os.path.join(_INSTANCE, "alerts.lock")

CRITICAL, WARNING = "critical", "warning"


def _stamp(now: datetime | None = None) -> str:
    """ISO-8601 UTC. ``now`` may be a naive UTC datetime (this app's convention)."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc).isoformat(timespec="seconds")


def _read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".alerts.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def _locked():
    if FileLock is None:
        yield
        return
    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    with FileLock(LOCK_PATH, timeout=10):
        yield


def _alert_list(doc: dict) -> list[dict]:
    items = doc.get("alerts")
    return [a for a in items if isinstance(a, dict) and a.get("key")] if isinstance(items, list) else []


def _save_alerts(items: list[dict], now: datetime | None) -> None:
    _write_json(ALERTS_PATH, {"app": APP, "updated_at": _stamp(now), "alerts": items})


# -- Alerts ---------------------------------------------------------------------
def active() -> list[dict]:
    """The alerts on file (empty if none, or the file is missing/corrupt)."""
    try:
        return _alert_list(_read_json(ALERTS_PATH))
    except Exception:
        return []


def raise_alert(key: str, severity: str, title: str, detail: str, fix: str,
                now: datetime | None = None) -> None:
    """Record (or refresh) one active problem. ``since`` survives a re-raise."""
    try:
        with _locked():
            items = _alert_list(_read_json(ALERTS_PATH))
            stamp = _stamp(now)
            old = next((a for a in items if a["key"] == key), None)
            entry = {"key": key,
                     "severity": severity if severity in (CRITICAL, WARNING) else WARNING,
                     "title": title, "detail": detail, "fix": fix,
                     "since": (old or {}).get("since") or stamp, "last_seen": stamp}
            items = [a for a in items if a["key"] != key] + [entry]
            _save_alerts(items, now)
    except Exception as exc:
        logger.warning("couldn't record alert %s: %s", key, exc)


def clear_alert(key: str, now: datetime | None = None) -> bool:
    """Remove a resolved alert. True if one was removed. No file is created when
    there is nothing to clear."""
    try:
        with _locked():
            items = _alert_list(_read_json(ALERTS_PATH))
            kept = [a for a in items if a["key"] != key]
            if len(kept) == len(items):
                return False
            _save_alerts(kept, now)
            return True
    except Exception as exc:
        logger.warning("couldn't clear alert %s: %s", key, exc)
        return False


# -- Counters the checks use --------------------------------------------------------
def _update_state(mutate) -> object:
    try:
        with _locked():
            state = _read_json(STATE_PATH)
            result = mutate(state)
            _write_json(STATE_PATH, state)
            return result
    except Exception as exc:
        logger.warning("couldn't update alert state: %s", exc)
        return None


def note_failure(key: str, now: datetime | None = None) -> datetime | None:
    """Mark ``key`` as failing and return when it STARTED failing (now, the
    first time; the stored time afterwards). Naive UTC. None if unrecordable."""
    def mutate(state):
        entry = state.setdefault("failing_since", {})
        entry.setdefault(key, _stamp(now))
        return datetime.fromisoformat(entry[key]).astimezone(timezone.utc).replace(tzinfo=None)
    return _update_state(mutate)


def note_success(key: str) -> None:
    def mutate(state):
        state.get("failing_since", {}).pop(key, None)
        state.get("counters", {}).pop(key, None)
    _update_state(mutate)


def bump_counter(key: str, by: int = 1) -> int:
    """Add ``by`` to a consecutive-occurrence counter and return it (0 if unrecordable)."""
    def mutate(state):
        counters = state.setdefault("counters", {})
        counters[key] = int(counters.get(key, 0)) + int(by)
        return counters[key]
    return _update_state(mutate) or 0


def reset_counter(key: str) -> None:
    note_success(key)


def describe(alerts: list[dict] | None = None) -> list[str]:
    """One human line per active alert, for ``check-config``."""
    alerts = active() if alerts is None else alerts
    return [f"{a.get('severity', '?').upper()} {a['key']}: {a.get('title', '')} "
            f"(since {a.get('since')})\n      {a.get('detail', '')}\n      fix: {a.get('fix', '')}"
            for a in alerts]
