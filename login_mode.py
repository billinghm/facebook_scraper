"""Logged-out-only mode: never use the Facebook account, for anything.

For when the account is locked or flagged and every logged-in request (a
search, a login retry, a probe, a detail page with cookies) risks making that
worse. While it is on:

* every search runs logged out (scrapers.public_search: first page only, from
  the big-city anchors), comparables and sold searches included;
* listing detail pages are fetched without cookies (they carry the same data);
* no login retry, probe, credential capture (bootstrap) or GraphQL request is
  made at all; the session and search-blocked alerts are cleared, since they
  are about an account that is no longer used.

On when either is set:
    FB_LOGGED_OUT_ONLY=1 in the environment, or
    the file instance/logged_out_only exists (the portal's ops page toggles it).
"""
from __future__ import annotations

import os

_HERE = os.path.dirname(os.path.abspath(__file__))
FLAG_PATH = os.path.join(_HERE, "instance", "logged_out_only")


def _env_on() -> bool:
    return os.environ.get("FB_LOGGED_OUT_ONLY", "").strip().lower() in ("1", "true", "yes", "on")


def logged_out_only() -> bool:
    return _env_on() or os.path.exists(FLAG_PATH)


def set_logged_out_only(on: bool) -> None:
    """Turn the file switch on or off (the environment variable, if set, still wins)."""
    if on:
        os.makedirs(os.path.dirname(FLAG_PATH), exist_ok=True)
        with open(FLAG_PATH, "a", encoding="utf-8"):
            pass
    else:
        try:
            os.remove(FLAG_PATH)
        except FileNotFoundError:
            pass


class LoggedOutOnly(RuntimeError):
    """A logged-in request was attempted while logged-out-only mode is on."""
