"""Replay the captured GraphQL request with our own search variables.

The expensive part (driving a browser) happens once in bootstrap.py. From then
on this posts plain HTTP, which is what makes a 60-pair sweep take minutes
rather than an hour.

Two things make it survive Facebook's churn:

* **The request body is a template, not a construction.** We take the exact form
  Facebook's own page sent and overwrite only the ``variables`` field. Fields we
  don't understand ride along untouched.
* **Variables are patched by key, not rebuilt.** :func:`build_variables` walks
  the captured variables structure and sets the keys it recognises wherever they
  appear, at whatever depth. If Facebook moves ``filter_radius_km`` one level
  deeper, this still finds it.

Requests go through ``curl_cffi`` with a Chrome impersonation profile. That
matters for the same reason it did in congressional_trading: a plain ``requests``
call presents a server-typical TLS fingerprint that gets challenged, while the
same call with a real browser's fingerprint passes.
"""
from __future__ import annotations

import json
import time
from typing import Any

from ..logging_setup import logger
from ..models import VEHICLE_CATEGORY_ID
from . import bootstrap
from .session import clear_gql_session, load_gql_session

try:
    from curl_cffi import requests as _http
    _IMPERSONATE = {"impersonate": "chrome"}
except ImportError:      # pragma: no cover - depends on the environment
    import requests as _http
    _IMPERSONATE = {}
    logger.warning("curl_cffi not installed — falling back to plain requests, "
                   "which Facebook is more likely to challenge.")

DEFAULT_TIMEOUT = 45

# Variable keys we know how to set. Everything else in the captured template is
# left exactly as Facebook sent it.
_KEY_QUERY = "query"
_KEY_LAT = "filter_location_latitude"
_KEY_LNG = "filter_location_longitude"
_KEY_RADIUS = "filter_radius_km"
_KEY_CURSOR = "cursor"
_KEY_COUNT = "count"
_KEY_PRICE_MIN = "filter_price_lower_bound"
_KEY_PRICE_MAX = "filter_price_upper_bound"

# The category filter, and the one that actually does anything. Seeding the
# bootstrap from a vehicles URL puts the vehicles id into
# custom_request_params.serp_landing_settings.virtual_category_id, which is
# cosmetic: a sweep captured that way still returned a houseplant, a solar
# inverter and six bonnets for a "hail damage" search. This is the field the
# search is really filtered on, and the template leaves it empty.
_KEY_CATEGORY = "commerce_search_and_rp_category_id"
# Cars are not posted. Anything offering shipping is a part, an accessory or
# merchandise, and shipping is enabled in every template Facebook hands out.
_KEY_SHIPPING = "commerce_enable_shipping"
# Marketplace's "Availability: Available / Sold" filter. The web page's
# ?availability=out%20of%20stock puts False here (read off the page's own
# preloaded query, 2026-12-03); True is the ordinary for-sale search.
_KEY_AVAILABLE = "commerce_search_and_rp_available"

# Facebook's "no upper bound" sentinel, taken from a real request.
_PRICE_UNBOUNDED = 214748364700


class GraphQLError(RuntimeError):
    """Raised when a request fails in a way a retry won't fix."""


def _set_deep(node: Any, key: str, value: Any) -> int:
    """Set ``key`` everywhere it already exists in a nested structure.

    Only touches keys that are already present — we never invent fields, since
    an unexpected key is more likely to get the request rejected than accepted.
    Returns how many places were updated.
    """
    hits = 0
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                node[k] = value
                hits += 1
            else:
                hits += _set_deep(v, key, value)
    elif isinstance(node, list):
        for item in node:
            hits += _set_deep(item, key, value)
    return hits


# First-page cursor handling — settled by evidence, not reasoning.
#
# The captured cursor is opaque, stateful and bound to the search that produced
# it (its `br` blob encodes the bootstrap browser's own query, coordinates and
# radius), so it cannot be replayed for a different search.
#
# The tempting fix is to keep its structure and blank the stateful parts. That
# was tried and Facebook rejected it with `field_exception` on
# `marketplace_search.feed_units`. A plain null is what actually works — it
# scraped 4,000+ listings across every anchor before the "improvement" broke it.
# Do not reintroduce a synthesised cursor without testing against live search.
_FIRST_PAGE_CURSOR = None


def build_variables(template_json: str, *, query: str, latitude: float,
                    longitude: float, radius_km: int, cursor: str | None = None,
                    count: int = 24, price_min: int | None = None,
                    price_max: int | None = None,
                    category_ids: list[str] | None = None,
                    available: bool = True) -> str:
    """Clone the captured variables and patch in this search's parameters.

    ``available=False`` asks for SOLD listings instead of ones for sale. If the
    captured template has no availability key to set, that raises rather than
    quietly running the for-sale search: its results would be stored as sold.

    ``category_ids`` are the Facebook categories to filter to. ``None`` (the
    model sweep, and any category scoped to vehicles) means vehicles only, as it
    always has. An empty list means no category filter, and anything else is
    sent as given. Shipping is only switched off for the vehicles-only filter:
    once parts are in scope, sellers of parts often ship, and excluding
    shipping-enabled listings would throw away exactly the ones wanted.
    """
    if category_ids is None:
        category_ids = [VEHICLE_CATEGORY_ID]
    vehicles_only = list(category_ids) == [VEHICLE_CATEGORY_ID]
    try:
        variables = json.loads(template_json)
    except ValueError as exc:
        raise GraphQLError(f"Captured variables aren't valid JSON: {exc}") from exc

    updates = {
        _KEY_QUERY: query,
        _KEY_LAT: float(latitude),
        _KEY_LNG: float(longitude),
        _KEY_RADIUS: int(radius_km),
        _KEY_COUNT: int(count),
        # Filtering price at the source means less junk to score and store —
        # but the bounds are in CENTS, and passing dollars does not merely
        # narrow the search, it poisons it. Asking for 1500-6000 meaning
        # dollars is read as $15-$60, and Facebook then abandons the category
        # scope as well: a "needs work" search returned 0 cars out of 24, among
        # them a printer, a climbing shoe and some antique chairs. In cents the
        # same search returns 24 cars out of 24.
        _KEY_PRICE_MIN: int((price_min or 0) * 100),
        _KEY_PRICE_MAX: int(price_max * 100) if price_max else _PRICE_UNBOUNDED,
        # Scope every search to vehicles. This is a car scraper, and the
        # alternative is measured: on an unscoped corpus only 52% of results
        # were vehicles at all.
        _KEY_CATEGORY: list(category_ids),
        _KEY_SHIPPING: not vehicles_only,
    }
    for key, value in updates.items():
        if _set_deep(variables, key, value) == 0:
            # Not fatal — Facebook varies its variable shape between query
            # versions, and a missing filter just means a broader search.
            logger.debug("Variable %r not present in the captured template", key)

    if _set_deep(variables, _KEY_AVAILABLE, bool(available)) == 0 and not available:
        raise GraphQLError(f"The captured search has no {_KEY_AVAILABLE!r} filter, so it "
                           "can't be asked for sold listings; recapture with "
                           "`tasks.py bootstrap`.")

    if cursor:
        if _set_deep(variables, _KEY_CURSOR, cursor) == 0:
            variables[_KEY_CURSOR] = cursor
    else:
        _set_deep(variables, _KEY_CURSOR, _FIRST_PAGE_CURSOR)

    return json.dumps(variables, separators=(",", ":"))


def parse_response_text(text: str) -> dict:
    """Decode a GraphQL response body.

    Facebook returns three different things from the same endpoint:

    * plain JSON;
    * JSON behind a ``for (;;);`` XSSI guard;
    * **newline-delimited JSON** — one object per line — when the query uses
      ``@defer``/``@stream``, which the paginated Marketplace search does. A
      plain ``json.loads`` throws "Expecting value: line 2" on those, which
      would look exactly like an auth failure and trigger a pointless
      re-bootstrap loop.

    Multi-chunk responses are returned as ``{"data": [chunk, ...]}``. The parser
    walks by shape, so a list of chunks needs no special handling downstream.
    """
    text = (text or "").strip()
    if text.startswith("for (;;);"):
        text = text[len("for (;;);"):].strip()
    if not text:
        raise GraphQLError("Empty response body")

    try:
        return json.loads(text)
    except ValueError:
        pass

    chunks = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            chunks.append(json.loads(line))
        except ValueError:
            continue

    if not chunks:
        raise GraphQLError(f"Response wasn't JSON ({text[:160]!r})")
    if len(chunks) == 1:
        return chunks[0]
    return {"data": chunks}


def _post(session: dict, variables_json: str) -> dict:
    body = dict(session["body"])
    body["variables"] = variables_json

    resp = _http.post(
        session["url"],
        data=body,
        headers=session.get("headers") or {},
        cookies=session.get("cookies") or {},
        timeout=DEFAULT_TIMEOUT,
        **_IMPERSONATE,
    )
    if resp.status_code != 200:
        raise GraphQLError(f"HTTP {resp.status_code} from Facebook")

    payload = parse_response_text(resp.text)

    # GraphQL returns `data` and `errors` TOGETHER for partial failures, and on
    # a 24-listing page that is routine: one seller with an unresolvable
    # location fails `edges.N.node.listing.location.reverse_geocode` while the
    # other 23 resolve perfectly. Treating any `errors` key as fatal threw away
    # whole good pages — and looked enough like an auth failure to trigger a
    # pointless recapture. Only fail when there is genuinely nothing usable.
    if isinstance(payload, dict) and payload.get("errors"):
        if payload.get("data"):
            paths = [".".join(str(p) for p in (e.get("path") or []))
                     for e in payload["errors"][:3] if isinstance(e, dict)]
            logger.debug("Partial GraphQL errors, keeping the usable results: %s",
                         "; ".join(p for p in paths if p) or "unspecified")
        else:
            raise GraphQLError(f"GraphQL errors: {payload['errors']}")
    return payload


# Recapturing means launching a browser (~40s). Never do it more than once per
# window, no matter how many pairs fail — a bad signal used to spawn a browser
# per search and turn a 6-minute sweep into an hour.
_RECAPTURE_COOLDOWN = 600
_last_recapture_at = 0.0


def _is_stale(payload) -> bool:
    """Do these credentials look dead?

    Deliberately narrow. An empty result set is NOT staleness — plenty of
    (model, anchor) pairs legitimately return nothing, and treating that as a
    credential problem is what caused the browser-spawn storm. Genuinely dead
    credentials come back as an HTML login page, which fails JSON parsing and
    raises before reaching here.
    """
    if isinstance(payload, list):
        return not payload
    if not isinstance(payload, dict):
        return True
    if "data" not in payload:
        return True
    return payload.get("data") is None


def _may_recapture() -> bool:
    return (time.monotonic() - _last_recapture_at) > _RECAPTURE_COOLDOWN


def search(*, query: str, latitude: float, longitude: float, radius_km: int,
           cursor: str | None = None, count: int = 24,
           price_min: int | None = None, price_max: int | None = None,
           category_ids: list[str] | None = None,
           allow_bootstrap: bool = True, available: bool = True) -> dict:
    """Run one Marketplace search and return the raw GraphQL payload.
    ``available=False`` searches sold listings (see :func:`build_variables`).

    Re-bootstraps **once** if the cached credentials look stale, then gives up —
    so a genuine Facebook outage fails the step instead of spawning browsers in
    a loop.
    """
    from ..login_mode import logged_out_only
    if logged_out_only():
        # Backstop: every caller should already have searched logged out.
        raise GraphQLError("Logged-out-only mode is on: no logged-in search.")
    session = load_gql_session()
    if session is None:
        if not allow_bootstrap:
            raise GraphQLError("No cached GraphQL session and bootstrapping is disabled.")
        logger.info("No cached GraphQL session — bootstrapping.")
        session = bootstrap.capture()

    variables = build_variables(
        session["body"].get("variables", "{}"),
        query=query, latitude=latitude, longitude=longitude,
        radius_km=radius_km, cursor=cursor, count=count,
        price_min=price_min, price_max=price_max, category_ids=category_ids,
        available=available,
    )

    try:
        payload = _post(session, variables)
        stale = _is_stale(payload)
    except GraphQLError as exc:
        logger.warning("GraphQL request failed (%s)", exc)
        payload, stale = None, True

    if not stale:
        return payload

    if not allow_bootstrap:
        raise GraphQLError("Cached GraphQL session is stale and bootstrapping is disabled.")

    if not _may_recapture():
        # Fail this pair rather than launching another browser. The sweep logs
        # it and moves on, so one bad patch can't stall the whole run.
        raise GraphQLError(
            "Request failed and the credentials were recaptured recently — "
            "skipping this pair rather than re-launching a browser."
        )

    global _last_recapture_at
    _last_recapture_at = time.monotonic()
    logger.info("Cached GraphQL session looks stale — recapturing once.")
    clear_gql_session()
    session = bootstrap.capture()
    variables = build_variables(
        session["body"].get("variables", "{}"),
        query=query, latitude=latitude, longitude=longitude,
        radius_km=radius_km, cursor=cursor, count=count,
        price_min=price_min, price_max=price_max, category_ids=category_ids,
        available=available,
    )
    payload = _post(session, variables)
    if _is_stale(payload):
        raise GraphQLError("Still getting an empty payload after recapturing — "
                           "Facebook may have changed its search query shape.")
    return payload
