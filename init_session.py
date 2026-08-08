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
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()
        page.goto(LOGIN_URL)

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
            browser.close()
            return 1

        context.storage_state(path=STORAGE_STATE_PATH)
        browser.close()

    print(f"\nSaved to {STORAGE_STATE_PATH}")
    print("Next:  python tasks.py bootstrap     (capture the GraphQL credentials)")
    print("Then:  python tasks.py all --limit 1 (smoke-test a single search)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
