"""``tasks.py check-config`` and ``tasks.py test-email``: server readiness, read-only.

Nothing here builds the Flask app, touches the database, takes the scrape lock or
spends any Claude usage. It reports what the server is configured with, so the
owner can fill in ``.env`` and see what is still missing. Secret VALUES are never
printed: the SMTP user, password and addresses show only as set / not set.
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(HERE, ".env")
DEPLOY_DIR = os.path.join(HERE, "deploy")
INSTANCE = os.path.join(HERE, "instance")

# Settings that move the Claude CLI onto per-token API billing. Must be absent.
BILLING_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

_OK, _WARN, _FAIL, _INFO = "ok  ", "WARN", "FAIL", "    "


def _run(cmd, timeout=20):
    """(returncode, stdout), or (None, reason) if the command can't run."""
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, type(exc).__name__
    return done.returncode, done.stdout


def check_config(environ=None, out=print, run=_run, platform=None) -> int:
    """Print the report. Returns 1 if anything is a FAIL, else 0."""
    from facebook_scraper.notify import mailer

    environ = os.environ if environ is None else environ
    platform = platform or sys.platform
    fails = 0

    def line(level, text):
        nonlocal fails
        if level == _FAIL:
            fails += 1
        out(f"  [{level}] {text}")

    out("facebook_scraper configuration (secret values are never printed)")

    # ── .env ────────────────────────────────────────────────────────────────
    out("\n.env")
    if os.path.exists(ENV_PATH):
        line(_OK, f"{ENV_PATH} exists")
        if hasattr(os, "getuid"):
            mode = os.stat(ENV_PATH).st_mode & 0o777
            if mode & 0o077:
                line(_WARN, f".env is mode {mode:o}; run: chmod 600 {ENV_PATH}")
    else:
        line(_WARN, f"no {ENV_PATH}; copy deploy/facebook_scraper.env.example to it")

    # ── mail ────────────────────────────────────────────────────────────────
    out("\nEmail (notify/mailer.py)")
    present = {k: bool((environ.get(k) or "").strip()) for k in mailer.ENV_KEYS}
    for key in mailer.ENV_KEYS:
        if key in ("SMTP_HOST", "SMTP_PORT", "SMTP_STARTTLS"):
            shown = (environ.get(key) or "").strip() or "not set (default)"
        else:
            shown = "set" if present[key] else "not set"
        out(f"  {key:<14} {shown}")
    required = [k for k in ("SMTP_HOST", "MAIL_FROM", "MAIL_TO") if not present[k]]
    if required:
        line(_WARN, "mail is a DRY RUN (written to instance/outbox/, not sent); "
                    f"missing: {', '.join(required)}")
    else:
        line(_OK, "mail will be sent for real")
        if present["SMTP_USER"] != present["SMTP_PASSWORD"]:
            line(_WARN, "SMTP_USER and SMTP_PASSWORD should be set together")
        if not present["SMTP_USER"]:
            line(_INFO, "no SMTP login set (fine for a local relay, not for a provider)")

    # ── Claude CLI ──────────────────────────────────────────────────────────
    out("\nClaude CLI (reports use the subscription, never the API)")
    for var in BILLING_VARS:
        if (environ.get(var) or "").strip():
            line(_FAIL, f"{var} is set: the CLI would bill the API instead of the "
                        "subscription. Remove it from .env, the unit files and the "
                        "service user's environment")
    claude = environ.get("CLAUDE_BIN") or shutil.which("claude")
    if not claude:
        line(_FAIL, "claude CLI not found on PATH (set CLAUDE_BIN, or install it)")
    else:
        code, text = run([claude, "--version"], 15)
        version = text.strip() if code == 0 else "version unknown"
        line(_OK, f"claude at {claude} ({version})")
        code, text = run([claude, "auth", "status", "--json"], 30)
        status = None
        if code is not None:
            try:
                status = json.loads(text)
            except ValueError:
                status = None
        if status is None:
            line(_WARN, "couldn't read `claude auth status`; run `claude` once "
                        "interactively and /login as the service user")
        elif status.get("loggedIn"):
            # Deliberately not printing the account email or org.
            method = status.get("authMethod") or "?"
            note = "" if method == "claude.ai" else " (expected claude.ai, the subscription login)"
            line(_OK if method == "claude.ai" else _WARN,
                 f"logged in via {method}, plan {status.get('subscriptionType') or '?'}{note}")
        else:
            line(_FAIL, "not logged in: run `claude` as the service user and /login")

    from facebook_scraper.analysis import claude_pause
    state = claude_pause.read_state()
    if state:
        line(_WARN, claude_pause.describe(state).replace("\n", "\n         "))
    else:
        line(_OK, "analysis is not paused (instance/claude_pause.json absent)")

    from facebook_scraper import alerts
    active = alerts.active()
    out("\nActive alerts (instance/alerts.json, read by the portal digest)")
    if active:
        for text in alerts.describe(active):
            line(_WARN, text)
    else:
        line(_OK, "none")

    # ── Facebook session + browser ──────────────────────────────────────────
    out("\nFacebook session")
    for name, hint in (("storage_state.json", "init_session.py or import_cookies.py"),
                       ("gql_session.json", "tasks.py bootstrap")):
        if os.path.exists(os.path.join(INSTANCE, name)):
            line(_OK, f"instance/{name} present")
        else:
            line(_WARN, f"instance/{name} missing ({hint})")
    try:
        import playwright  # noqa: F401
        have_pw = True
    except ImportError:
        have_pw = False
    if not have_pw:
        line(_WARN, "playwright not installed (pip install -r requirements.txt)")
    else:
        root = environ.get("PLAYWRIGHT_BROWSERS_PATH") or (
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "ms-playwright")
            if platform.startswith("win") else os.path.expanduser("~/.cache/ms-playwright"))
        if glob.glob(os.path.join(root, "chromium*")):
            line(_OK, "Playwright Chromium installed (Grays and credential capture need it)")
        else:
            line(_WARN, "Playwright Chromium not installed: playwright install chromium")

    # ── timers ──────────────────────────────────────────────────────────────
    out("\nsystemd timers")
    if not platform.startswith("linux") or not shutil.which("systemctl"):
        line(_INFO, "skipped (systemd only exists on the Linux server)")
    else:
        code, text = run(["systemctl", "list-timers", "fb-*", "--all", "--no-legend"], 15)
        have = {w for w in (text or "").split() if w.endswith(".timer")} if code == 0 else set()
        for timer in sorted(f for f in os.listdir(DEPLOY_DIR) if f.endswith(".timer")):
            if timer in have:
                line(_OK, f"{timer} armed")
            else:
                line(_WARN, f"{timer} not installed or not enabled: run deploy/server_setup.sh")

    out("\n" + ("Problems found above (FAIL)." if fails else "No blocking problems."))
    return 1 if fails else 0


def test_email(out=print) -> int:
    """Send one line through the real mailer, or write the dry-run files."""
    from facebook_scraper.notify import mailer

    subject = "facebook_scraper test email"
    text = "If you can read this, SMTP is configured correctly on the server."
    result = mailer.send(subject, f"<p>{text}</p>", text)
    if result["error"]:
        out(f"Send FAILED: {result['error']}")
        return 1
    if result["dry_run"]:
        out("SMTP is not configured (needs SMTP_HOST, MAIL_FROM and MAIL_TO), so this was "
            "a DRY RUN. Written to:")
        for path in result["paths"].values():
            out(f"  {path}")
        return 0
    out(f"Sent to {len(mailer._recipients())} recipient(s). Check the inbox (and spam).")
    return 0
