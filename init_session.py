"""One-time interactive login. Run this once per machine, by hand.

    python init_session.py

Opens a real Chrome window on facebook.com. **You** log in — this script never
sees, asks for, or stores your password or your verification code. Doing it
manually is also what makes two-factor auth and Facebook's checkpoint flows
work; an automated login would trip both.

When you're done, come back to the terminal and press Enter. The cookies are
written to ``instance/storage_state.json`` and are typically good for months.

## Why Chrome is started by hand and then attached to

Facebook's two-step verification screen renders a blank page under a browser
Playwright *launched*, whichever build it is. Playwright adds roughly
twenty-five command line flags — ``--enable-automation``, a long
``--disable-features`` list including ``PaintHolding`` and
``ThirdPartyStoragePartitioning`` — and the bundled Chromium additionally
reports ``HeadlessChrome`` in its user agent even with ``headless=False``. The
page's JavaScript runs, logs an ``UNAUTHENTICATED`` subscription failure, and
never mounts.

So Chrome is started as an ordinary subprocess, with only a debugging port and
its own profile directory, and Playwright merely *attaches* to it. That browser
carries six flags rather than twenty-five, no automation flag, a normal user
agent, and ``navigator.webdriver === false``. It is the same thing as the
incognito window that works when you do this by hand.

Use a dedicated secondary Facebook account. Scraping Marketplace is against
Facebook's terms of service, and the realistic consequence is that the account
gets restricted — you don't want that to be your main one.
"""
import os
import socket
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from facebook_scraper.scrapers.session import (STORAGE_STATE_PATH, ensure_instance_dir,
                                               has_storage_state)

# Kept next to the cookies, and gitignored with them. A real profile directory
# is what lets Facebook recognise this device on the next re-auth, instead of
# challenging a brand new browser every few months.
PROFILE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "instance", "browser_profile")
LOGIN_URL = "https://www.facebook.com/login"
CHECK_URL = "https://www.facebook.com/marketplace/"

CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    "/usr/bin/google-chrome",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]


def _find_browser() -> str | None:
    return next((p for p in CHROME_PATHS if p and os.path.exists(p)), None)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_port(port: int, timeout: float = 25.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            return True
        except OSError:
            time.sleep(0.4)
    return False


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

    browser_exe = _find_browser()
    if not browser_exe:
        print("Couldn't find Chrome or Edge in the usual places. Install Chrome, or "
              "set one of the paths in CHROME_PATHS.")
        return 1

    port = _free_port()
    print(f"\nStarting {os.path.basename(browser_exe)} on debugging port {port}.")
    print("  1. Log in to Facebook yourself. 2FA and checkpoints work normally —")
    print("     this is an ordinary Chrome window, not an automated one.")
    print("  2. Tick 'remember this device' if you're offered it.")
    print("  3. Once you can see Marketplace, come back here and press Enter.\n")

    proc = subprocess.Popen(
        [browser_exe, f"--remote-debugging-port={port}",
         f"--user-data-dir={PROFILE_DIR}",
         "--no-first-run", "--no-default-browser-check", LOGIN_URL],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    if not _wait_for_port(port):
        print("The browser never opened its debugging port. If a Chrome window did "
              "appear, close every Chrome window and try again — an already-running "
              "Chrome can swallow the new one.")
        proc.terminate()
        return 1

    exit_code = 1
    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            context = browser.contexts[0]

            input("Press Enter once you're logged in... ")

            # Confirm the session actually works before saving it, so a
            # half-finished login isn't written and then fails mysteriously
            # hours later.
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(CHECK_URL, wait_until="domcontentloaded", timeout=30000)
                landed = page.url
                logged_out = bool(page.query_selector('input[name="pass"]'))
            except Exception as exc:
                print(f"Couldn't load Marketplace to verify the session: {exc}")
                landed, logged_out = "", True

            if "login" in landed or "checkpoint" in landed or logged_out:
                print(f"\nStill not logged in ({landed or 'no page'}).")
                print("Nothing was saved — finish logging in and run this again.")
            else:
                context.storage_state(path=STORAGE_STATE_PATH)
                print(f"\nSaved to {STORAGE_STATE_PATH}")
                print("Next:  python tasks.py bootstrap     (capture GraphQL credentials)")
                print("Then:  python tasks.py all --limit 1 (smoke-test a single search)")
                exit_code = 0

            browser.close()        # detaches; Chrome itself keeps running
    finally:
        proc.terminate()

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
