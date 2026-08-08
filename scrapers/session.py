"""Where the two session artefacts live, and how they're read/written.

Two separate things, with different lifetimes:

``storage_state.json``
    Real Facebook cookies, written once by ``init_session.py`` when the user
    logs in by hand. Lasts months. This file is the account — never commit it.

``gql_session.json``
    A captured GraphQL request: the query id, the CSRF token, and the exact
    form body Facebook's own page sent. Written by ``bootstrap.py``, and
    disposable — when Facebook rotates its query ids this goes stale and gets
    recaptured automatically.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTANCE_DIR = os.path.join(_HERE, "instance")

STORAGE_STATE_PATH = os.path.join(INSTANCE_DIR, "storage_state.json")
GQL_SESSION_PATH = os.path.join(INSTANCE_DIR, "gql_session.json")
# Bootstrap dumps one real request/response pair here. Not used at runtime —
# it exists so the payload shape can be inspected when parsing drifts.
SAMPLE_PATH = os.path.join(INSTANCE_DIR, "sample_search_response.json")

MARKETPLACE_URL = "https://www.facebook.com/marketplace/"


def ensure_instance_dir() -> None:
    os.makedirs(INSTANCE_DIR, exist_ok=True)


def has_storage_state() -> bool:
    return os.path.exists(STORAGE_STATE_PATH)


def load_gql_session() -> dict | None:
    """Cached GraphQL credentials, or None if absent/corrupt."""
    try:
        with open(GQL_SESSION_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError):
        return None
    if not data.get("doc_id") or not data.get("body"):
        return None
    return data


def save_gql_session(data: dict) -> None:
    ensure_instance_dir()
    data = dict(data, captured_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    tmp = f"{GQL_SESSION_PATH}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, GQL_SESSION_PATH)   # atomic on POSIX and Windows


def clear_gql_session() -> None:
    """Drop the cache so the next call re-bootstraps."""
    try:
        os.remove(GQL_SESSION_PATH)
    except OSError:
        pass


def save_sample(payload) -> None:
    """Best-effort debug dump; never allowed to break a scrape.

    Accepts a dict or the raw response text. Non-JSON is saved verbatim on
    purpose — when a scrape returns nothing, an HTML error page or a login
    redirect is exactly what you want to be able to read.
    """
    try:
        ensure_instance_dir()
        with open(SAMPLE_PATH, "w", encoding="utf-8") as fh:
            if isinstance(payload, (dict, list)):
                json.dump(payload, fh, indent=2)
            else:
                fh.write(str(payload))
    except Exception:
        pass
