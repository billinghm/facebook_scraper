"""One-time interactive login. Run this once per machine, by hand.

    python init_session.py

Opens a real, visible Chromium window on facebook.com. **You** log in — this
script never sees, asks for, or stores your password. Doing it manually is also
what makes two-factor auth and Facebook's checkpoint flows work; an automated
login would trip both.

When you're done, come back to the terminal and press Enter. The cookies are
written to ``instance/storage_state.json`` and are typically good for months.

Use a dedicated secondary Facebook account. Scraping Marketplace is against
Facebook's terms of service, and the realistic consequence is that the account
gets restricted — you don't want that to be your main one.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from facebook_scraper.scrapers.session import (STORAGE_STATE_PATH, ensure_instance_dir,
                                               has_storage_state)

# Kept next to the cookies, and gitignored with them. Holds the logged-in
# browser profile so Facebook can recognise this device on the next re-auth.
PROFILE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "instance", "browser_profile")
LOGIN_URL = "https://www.facebook.com/login"
CHECK_URL = "https://www.facebook.com/marketplace/"


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is not installed. Run:\n"
              "    pip install -r requirements.txt\n"
              "    playwright install chromium")
        return 1

    ensure_instance_dir()

    if has_storage_state():
        answer = input(f"A session already exists at\n  {STORAGE_STATE_PATH}\n"
                       "Replace it? [y/N] ").strip().lower()
        if answer != "y":
            print("Left the existing session alone.")
            return 0

    print("\nOpening a browser window.")
    print("  1. Log in to Facebook yourself (2FA and checkpoints all work normally).")
    print("  2. Once you can see Marketplace, come back here and press Enter.\n")

    with sync_playwright() as p:
        # A persistent profile, an ordinary user agent, and automation flags
        # off. Not cosmetic: Facebook's two-step verification page is the most
        # heavily guarded screen on the site, and against a default Playwright
        # Chromium — navigator.webdriver true, a HeadlessChrome-derived UA,
        # a blank profile — it renders as a white page with a spinner that
        # never resolves. The login form itself is more forgiving, so this only
        # bites once you have 2FA switched on.
        #
        # The profile directory also makes "remember this device" mean
        # something. Without it every re-auth is a fresh browser to Facebook
        # and you get challenged every time.
        context = None
        # Your real Chrome first. Playwright's bundled Chromium is a different
        # build with a different user agent, and no amount of flag-setting makes
        # it indistinguishable; installed Chrome simply is the thing Facebook
        # expects. Spoofing a user agent is only done on the fallback, where
        # the alternative is a UA that says HeadlessChrome — on real Chrome a
        # spoof would be a mismatch, and so a signal in itself.
        for channel in ("chrome", "msedge", None):
            options = dict(
                user_data_dir=PROFILE_DIR,
                headless=False,
                viewport={"width": 1280, "height": 900},
                locale="en-AU",
                timezone_id="Australia/Brisbane",
                args=["--disable-blink-features=AutomationControlled"],
            )
            if channel:
                options["channel"] = channel
            else:
                options["user_agent"] = (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                )
            try:
                context = p.chromium.launch_persistent_context(**options)
                print(f"Using {channel or 'the bundled Chromium'}.")
                break
            except Exception:
                continue

        if context is None:
            print("Couldn't launch a browser at all. Run `playwright install chromium`.")
            return 1

        # The CDP-level flag survives navigation, unlike patching it per page.
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(LOGIN_URL)

        print("If a verification screen hangs on a blank page, reload it once "
              "(F5) — the profile is persistent, so you keep your place.\n")
        input("Press Enter once you're logged in... ")

        # Confirm the session actually works before saving it, so a half-finished
        # login doesn't get written and then fail mysteriously hours later.
        try:
            page.goto(CHECK_URL, wait_until="domcontentloaded", timeout=30000)
            landed = page.url
        except Exception as exc:
            print(f"Couldn't load Marketplace to verify the session: {exc}")
            landed = ""

        if "login" in landed or "checkpoint" in landed:
            print(f"\nStill on a login/checkpoint page ({landed}).")
            print("Nothing was saved — finish logging in and run this again.")
            context.close()
            return 1

        context.storage_state(path=STORAGE_STATE_PATH)
        context.close()

    print(f"\nSaved to {STORAGE_STATE_PATH}")
    print("Next:  python tasks.py bootstrap     (capture the GraphQL credentials)")
    print("Then:  python tasks.py all --limit 1 (smoke-test a single search)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
