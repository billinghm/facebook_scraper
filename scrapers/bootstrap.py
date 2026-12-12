"""Capture a live Marketplace GraphQL request so it can be replayed cheaply.

Facebook's GraphQL endpoint needs a ``doc_id`` (which query to run), an
``fb_dtsg`` CSRF token, and a dozen other opaque form fields. All of them rotate
on Facebook's schedule, and none of them are documented.

Rather than hardcode values that will be wrong within weeks, this drives a real
browser through a real search and records the request Facebook's own page sent.
That captured form body then becomes a **template**: the harvester replays it
verbatim and swaps only the ``variables`` field. Anything Facebook adds to the
request in future is carried along automatically, because we never claimed to
understand it in the first place.

Run directly to (re)capture:

    python -m facebook_scraper.scrapers.bootstrap
"""
from __future__ import annotations

import json
import os
import sys
import urllib.parse

if __name__ == "__main__" and __package__ is None:      # allow direct execution
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    __package__ = "facebook_scraper.scrapers"

from ..logging_setup import logger
from .session import (STORAGE_STATE_PATH, has_storage_state, save_gql_session,
                      save_sample)

GRAPHQL_PATH = "/api/graphql/"
# A search that is guaranteed to return results, so the page definitely issues
# the query we're trying to observe.
#
# Scoped to VEHICLES, which matters more than it looks. Every search the app
# ever makes replays this captured template, swapping only the query, location,
# radius and price — so whatever category scope is captured here is the scope
# of the whole system, permanently. Seeded from an unscoped search, a hunt for
# "needs work" asks all of Marketplace and comes back half car parts and Hot
# Wheels: measured on a real corpus, only 52% of retrieved listings were
# vehicles at all.
#
# Overridable so the captured template can be checked against alternatives
# without editing code — see `tasks.py bootstrap` and deploy.md.
# Tried in order, first one that yields a search request wins. The vehicles
# URL is preferred but not guaranteed: a category page may browse rather than
# search, and Facebook moves these around. Falling back to the unscoped search
# keeps bootstrap working — a broad scope is worse than a narrow one, but both
# beat no credentials at all.
SEED_SEARCH_URLS = [
    # /category/cars is the one that actually fires a search request and comes
    # back scoped — 23 of 24 results were vehicles against a captured template.
    # /category/vehicles browses instead of searching and captures nothing.
    "https://www.facebook.com/marketplace/category/cars?query=toyota",
    "https://www.facebook.com/marketplace/category/vehicles?query=toyota",
    "https://www.facebook.com/marketplace/search/?query=toyota",
]
if os.environ.get("FB_SEED_SEARCH_URL"):
    SEED_SEARCH_URLS = [os.environ["FB_SEED_SEARCH_URL"]]
SEED_SEARCH_URL = SEED_SEARCH_URLS[0]
NAV_TIMEOUT_MS = 45_000
CAPTURE_TIMEOUT_MS = 30_000


def _looks_like_search_request(form: dict) -> bool:
    """Is this the marketplace search query, rather than one of the ~40 other
    GraphQL calls a Facebook page fires on load?

    Deliberately shape-based, not name-based: Facebook renames its queries
    freely, but a search request always carries location/query filters in its
    variables.
    """
    friendly = (form.get("fb_api_req_friendly_name") or "").lower()
    variables = form.get("variables") or ""

    if "marketplace" in friendly and "search" in friendly:
        return True
    markers = ("filter_location_latitude", "marketplace_search",
               "commerce_search", "marketplace_seo_search")
    return any(m in variables for m in markers)


def _looks_logged_out(page) -> bool:
    """Is Facebook serving the anonymous Marketplace rather than the real one?

    Checked by DOM, not by URL: the logged-out page keeps the /marketplace/
    path (adding a default US city slug) and renders listings, so it reads as
    success until you notice nothing was ever requested over GraphQL.
    """
    try:
        if page.query_selector('input[name="pass"]'):
            return True
        # /marketplace/search/ becomes /marketplace/<city>/search/ when there is
        # no session to infer a location from.
        return "/marketplace/" in page.url and bool(
            page.query_selector('form[action*="login"]'))
    except Exception:
        return False


def _parse_form_body(post_data: str) -> dict:
    """GraphQL requests are form-encoded, not JSON."""
    return {k: v[0] for k, v in urllib.parse.parse_qs(post_data, keep_blank_values=True).items()}


class SessionExpired(RuntimeError):
    """The saved login no longer works: no cookies, a login or checkpoint
    redirect, or a logged-out page. Search falls back to logging out
    (scrapers.search) rather than failing the run."""


def capture(headless: bool = True) -> dict:
    """Drive a browser through one search and record the request it makes.

    Returns the session dict (also persisted). Raises RuntimeError with an
    actionable message on any failure — callers surface it rather than retrying.
    """
    from ..login_mode import LoggedOutOnly, logged_out_only
    if logged_out_only():
        raise LoggedOutOnly("Logged-out-only mode is on: the Facebook login is not used "
                            "(turn it off to capture credentials).")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is not installed. Run `pip install -r requirements.txt` "
            "then `playwright install chromium`."
        ) from exc

    if not has_storage_state():
        raise SessionExpired(
            f"No saved Facebook session at {STORAGE_STATE_PATH}. "
            "Run `python init_session.py` first and log in by hand."
        )

    captured: dict = {}
    captured_request = []      # the Request object, so its response can be matched

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context(
            storage_state=STORAGE_STATE_PATH,
            viewport={"width": 1400, "height": 1000},
        )
        page = context.new_page()

        def on_request(request):
            if captured or GRAPHQL_PATH not in request.url or request.method != "POST":
                return
            try:
                body = request.post_data
                if not body:
                    return
                form = _parse_form_body(body)
                if not form.get("doc_id") or not _looks_like_search_request(form):
                    return
                captured["doc_id"] = form["doc_id"]
                captured["url"] = request.url
                captured["body"] = form
                captured["headers"] = {
                    k: v for k, v in request.headers.items()
                    # Drop hop-by-hop and length headers; the HTTP client
                    # recomputes those and stale values cause silent 400s.
                    if k.lower() not in ("content-length", "host", "connection",
                                         "accept-encoding", ":authority", ":method",
                                         ":path", ":scheme")
                }
                captured_request.append(request)
                logger.info("Captured GraphQL request: doc_id=%s friendly_name=%s",
                            form["doc_id"], form.get("fb_api_req_friendly_name"))
            except Exception:
                logger.exception("Failed while inspecting a GraphQL request")

        def on_response(response):
            # Save the page's OWN response rather than replaying the request.
            # A replay has to reproduce the exact header/cookie context and
            # tends to come back as an HTML error page; this is the real thing.
            if not captured_request or "sample" in captured:
                return
            if response.request is not captured_request[0]:
                return
            try:
                captured["sample"] = response.text()
            except Exception:
                logger.debug("Couldn't read the sample response body", exc_info=True)

        page.on("request", on_request)
        page.on("response", on_response)

        for attempt, url in enumerate(SEED_SEARCH_URLS):
            if captured:
                break
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            except Exception as exc:
                if attempt == len(SEED_SEARCH_URLS) - 1:
                    browser.close()
                    raise RuntimeError(f"Couldn't load Marketplace: {exc}") from exc
                continue

            if "login" in page.url or "checkpoint" in page.url:
                browser.close()
                raise SessionExpired(
                    f"Facebook redirected to {page.url} — the saved session has expired. "
                    "Re-run `python init_session.py`."
                )

            # A logged-OUT Marketplace does not redirect to /login. It serves a
            # perfectly normal-looking search page with a login form bolted on,
            # defaulted to a US city, rendered server-side — and it issues no
            # GraphQL at all. Without this check that lands on the "changed its
            # request shape" error below, which sends you debugging Facebook's
            # API when the real answer is that the session died.
            if _looks_logged_out(page):
                browser.close()
                raise SessionExpired(
                    f"Facebook served a logged-out page ({page.url}). The saved session "
                    "has expired — cookie expiry dates are not a reliable guide, since "
                    "Facebook invalidates server-side. Re-run `python init_session.py` "
                    "and log in by hand."
                )

            # Scrolling forces the paginated search query if the initial render
            # was served from an inline cache rather than a live request.
            deadline = CAPTURE_TIMEOUT_MS // len(SEED_SEARCH_URLS)
            while not captured and deadline > 0:
                page.mouse.wheel(0, 2000)
                page.wait_for_timeout(1000)
                deadline -= 1000
            if not captured:
                logger.info("No search request from %s — trying the next seed URL", url)

        # Give the matching response a moment to arrive after the request.
        waited = 0
        while captured and "sample" not in captured and waited < 5000:
            page.wait_for_timeout(250)
            waited += 250

        cookies = context.cookies()
        browser.close()

    # The sample is the only record of the real payload shape, which is what
    # parse.py has to cope with. Saved even when it isn't JSON — an error page
    # is exactly the thing you want to read when a scrape returns nothing.
    sample = captured.pop("sample", None)
    if sample:
        save_sample(sample)

    if not captured:
        message = ("Loaded Marketplace but never saw a search GraphQL request. Facebook may "
                   "have changed its request shape — re-run with headless=False to watch, "
                   "and check instance/ for a sample response.")
        # Usually an expired login (Marketplace shows a login wall): tell the digest.
        from ..health import session_bootstrap_failed
        session_bootstrap_failed(message)
        raise RuntimeError(message)

    captured["cookies"] = {c["name"]: c["value"] for c in cookies}
    save_gql_session(captured)
    return captured


def main() -> int:
    try:
        session = capture(headless=True)
    except RuntimeError as exc:
        print(f"Bootstrap failed: {exc}")
        return 1

    print("Captured a live Marketplace GraphQL request.")
    print(f"  doc_id        : {session['doc_id']}")
    print(f"  friendly name : {session['body'].get('fb_api_req_friendly_name')}")
    print(f"  form fields   : {len(session['body'])}")
    print(f"  cookies       : {len(session['cookies'])}")
    variables = session["body"].get("variables", "")
    print(f"  variables     : {len(variables)} chars")
    try:
        print(json.dumps(json.loads(variables), indent=2)[:900])
    except ValueError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
