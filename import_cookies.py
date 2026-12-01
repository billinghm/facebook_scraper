"""Build a session from cookies exported out of a browser you logged in with.

    python import_cookies.py cookies.json

The fallback for when the login can't be done under automation at all. Facebook
puts an image CAPTCHA in front of a fresh login, and that challenge does not
render in a browser Playwright is driving — which is the anti-bot check working
as designed, not a bug to be worked around. So the login happens in an ordinary
browser, a person completes the challenge, and only the resulting cookies come
back here.

To get the file: log in to Facebook in your normal browser, then export the
cookies for facebook.com with any cookie-export extension (Cookie-Editor's
"Export" button produces exactly this shape). A Playwright storage_state file
is also accepted, so a session copied from another machine works too.

Only facebook.com cookies are kept; anything else in the export is discarded
rather than written to disk. This script prints names, never values.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from facebook_scraper.scrapers.session import STORAGE_STATE_PATH, ensure_instance_dir

# Without these two there is no session, whatever else the export contains.
REQUIRED = {"c_user", "xs"}
_SAME_SITE = {"no_restriction": "None", "unspecified": "Lax", "lax": "Lax",
              "strict": "Strict", "none": "None"}


def _normalise(raw: dict) -> dict | None:
    """One exported cookie → the shape Playwright's storage_state expects."""
    name, value = raw.get("name"), raw.get("value")
    domain = raw.get("domain") or ""
    if not name or value is None or "facebook.com" not in domain:
        return None

    # Cookie-Editor uses expirationDate (float, seconds); Playwright uses
    # expires, with -1 meaning a session cookie.
    expires = raw.get("expires", raw.get("expirationDate", -1))
    try:
        expires = float(expires)
    except (TypeError, ValueError):
        expires = -1

    same_site = raw.get("sameSite")
    same_site = _SAME_SITE.get(str(same_site).lower(), "Lax") if same_site else "Lax"

    return {
        "name": name,
        "value": value,
        "domain": domain if domain.startswith(".") else "." + domain.lstrip("."),
        "path": raw.get("path") or "/",
        "expires": expires,
        "httpOnly": bool(raw.get("httpOnly")),
        "secure": bool(raw.get("secure", True)),
        "sameSite": same_site,
    }


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print(__doc__.strip())
        return 2

    path = argv[0]
    try:
        with open(path, encoding="utf-8-sig") as fh:
            payload = json.load(fh)
    except FileNotFoundError:
        print(f"No such file: {path}")
        return 1
    except ValueError as exc:
        print(f"{path} isn't valid JSON: {exc}")
        return 1

    # A bare array from a cookie exporter, or a whole storage_state file.
    raw_cookies = payload.get("cookies") if isinstance(payload, dict) else payload
    if not isinstance(raw_cookies, list):
        print("Expected a list of cookies, or an object with a 'cookies' list.")
        return 1

    cookies = [c for c in (_normalise(r) for r in raw_cookies if isinstance(r, dict)) if c]
    if not cookies:
        print("No facebook.com cookies in that file. Make sure you exported while "
              "on facebook.com, with the domain column included.")
        return 1

    names = {c["name"] for c in cookies}
    missing = REQUIRED - names
    if missing:
        print(f"Missing {', '.join(sorted(missing))} — that's the session itself, so "
              f"this wouldn't authenticate.")
        print("Export again with httpOnly cookies included; most extensions have a "
              "toggle for that.")
        return 1

    ensure_instance_dir()
    with open(STORAGE_STATE_PATH, "w", encoding="utf-8") as fh:
        json.dump({"cookies": cookies, "origins": []}, fh, indent=1)

    print(f"Wrote {len(cookies)} facebook.com cookie(s) to {STORAGE_STATE_PATH}")
    print(f"  names: {', '.join(sorted(names))}")
    print("\nNext:  python tasks.py bootstrap     (capture GraphQL credentials)")
    print("Then:  python tasks.py all --limit 1 (smoke-test a single search)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
