"""Server configuration: the env template, check-config, test-email, setup files.

No network, no database, no real SMTP, no Claude call (the CLI probes are faked).
"""
import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.dirname(HERE)
sys.path.insert(0, os.path.dirname(APP_DIR))          # apps/

from facebook_scraper import config_check
from facebook_scraper.notify import mailer

EXAMPLE = os.path.join(APP_DIR, "deploy", "facebook_scraper.env.example")

SECRETS = {
    "SMTP_HOST": "smtp.example.test",
    "SMTP_USER": "user-sentinel-7731",
    "SMTP_PASSWORD": "pw-sentinel-9f2c1",
    "MAIL_FROM": "from-sentinel@example.test",
    "MAIL_TO": "to-sentinel@example.test",
}


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def example_assignments():
    """KEY -> value for every uncommented KEY=value line; and the commented keys."""
    live, commented = {}, set()
    for raw in read(EXAMPLE).splitlines():
        m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", raw)
        if m:
            live[m.group(1)] = m.group(2)
            continue
        m = re.match(r"^#\s*([A-Z][A-Z0-9_]*)=", raw)
        if m:
            commented.add(m.group(1))
    return live, commented


def fake_run(cmd, timeout=20):
    if "--version" in cmd:
        return 0, "9.9.9 (Claude Code)\n"
    if "auth" in cmd:
        # What the real command returns includes the account email; check-config
        # must not echo it.
        return 0, ('{"loggedIn": true, "authMethod": "claude.ai", '
                   '"subscriptionType": "team", "email": "owner-sentinel@example.test"}')
    return 1, ""


def report(environ, run=fake_run, platform="win32"):
    lines = []
    with mock.patch.object(config_check.shutil, "which", return_value="/fake/claude"):
        code = config_check.check_config(environ=environ, out=lines.append,
                                         run=run, platform=platform)
    return code, "\n".join(lines)


class EnvExample(unittest.TestCase):
    def test_lists_every_key_the_mailer_reads(self):
        live, commented = example_assignments()
        listed = set(live) | commented
        for key in mailer.ENV_KEYS:
            self.assertIn(key, listed, f"{key} missing from the env example")

    def test_mailer_env_keys_matches_its_source(self):
        src = read(os.path.join(APP_DIR, "notify", "mailer.py"))
        used = set(re.findall(r'environ(?:\.get)?[\[(]\s*"((?:SMTP|MAIL)_[A-Z]+)"', src))
        self.assertEqual(used, set(mailer.ENV_KEYS))

    def test_template_holds_no_secrets(self):
        live, _ = example_assignments()
        for key in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "MAIL_FROM", "MAIL_TO"):
            self.assertEqual(live.get(key), "", f"{key} must be empty in the template")
        self.assertNotIn("ANTHROPIC_API_KEY", live)
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", live)
        self.assertIn("ANTHROPIC_API_KEY MUST NOT BE SET", read(EXAMPLE))

    def test_knob_keys_in_code_defaults_are_documented(self):
        # The analysis caps the owner is most likely to tune.
        _, commented = example_assignments()
        for key in ("MX5_MAX_PER_RUN", "FIXER_MAX_PER_RUN", "FIXER_MAX_PRICE",
                    "FB_AUCTION_BUDGET", "FB_GEOCODE_BUDGET", "CLAUDE_BIN"):
            self.assertIn(key, commented)

    def test_template_parses_with_dotenv(self):
        try:
            from dotenv import dotenv_values
        except ImportError:
            self.skipTest("python-dotenv not installed")
        values = dotenv_values(EXAMPLE)
        self.assertEqual(values["SMTP_PORT"], "587")
        self.assertEqual(values["SMTP_PASSWORD"], "")


class RepoFiles(unittest.TestCase):
    def test_gitattributes_forces_lf_for_server_files(self):
        attrs = read(os.path.join(APP_DIR, ".gitattributes"))
        for pattern in ("*.sh", "deploy/*.service", "deploy/*.timer", "deploy/*.env.example"):
            self.assertRegex(attrs, re.escape(pattern) + r"\s+text\s+eol=lf")

    def test_gitignore_covers_env_but_not_the_template(self):
        patterns = [l.strip() for l in read(os.path.join(APP_DIR, ".gitignore")).splitlines()]
        self.assertIn(".env", patterns)
        self.assertIn("!deploy/*.env.example", patterns)

    def test_setup_script_is_lf_and_strict(self):
        with open(os.path.join(APP_DIR, "deploy", "server_setup.sh"), "rb") as fh:
            raw = fh.read()
        self.assertNotIn(b"\r", raw)
        self.assertTrue(raw.startswith(b"#!/usr/bin/env bash"))
        self.assertIn(b"set -euo pipefail", raw)
        self.assertIn(b"--dry-run", raw)

    def test_tasks_loads_dotenv_before_importing_the_package(self):
        src = read(os.path.join(APP_DIR, "tasks.py"))
        self.assertLess(src.index("load_dotenv("),
                        src.index("from facebook_scraper.logging_setup"))
        self.assertIn('"check-config"', src)
        self.assertIn('"test-email"', src)

    def test_units_do_not_set_an_api_key(self):
        deploy = os.path.join(APP_DIR, "deploy")
        for name in os.listdir(deploy):
            if name.endswith((".service", ".timer")):
                for line in read(os.path.join(deploy, name)).splitlines():
                    self.assertFalse(re.match(r"\s*Environment=.*ANTHROPIC_", line), name)


class CheckConfig(unittest.TestCase):
    def test_never_prints_secret_values(self):
        env = dict(SECRETS, SMTP_PORT="587", SMTP_STARTTLS="1")
        code, text = report(env)
        for value in list(SECRETS.values())[1:] + ["owner-sentinel@example.test"]:
            self.assertNotIn(value, text)
        self.assertIn("mail will be sent for real", text)
        self.assertEqual(code, 0)

    def test_unconfigured_mail_is_a_dry_run_and_names_the_missing_keys(self):
        code, text = report({})
        self.assertIn("DRY RUN", text)
        for key in ("SMTP_HOST", "MAIL_FROM", "MAIL_TO"):
            self.assertIn(key, text.split("missing:")[1].splitlines()[0])
        self.assertEqual(code, 0)

    def test_api_key_is_a_failure_and_its_value_is_hidden(self):
        code, text = report({"ANTHROPIC_API_KEY": "sk-ant-sentinel-123"})
        self.assertEqual(code, 1)
        self.assertIn("ANTHROPIC_API_KEY is set", text)
        self.assertNotIn("sk-ant-sentinel-123", text)

    def test_logged_out_claude_fails(self):
        def run(cmd, timeout=20):
            return (0, "9.9.9") if "--version" in cmd else (1, '{"loggedIn": false}')
        code, text = report({}, run=run)
        self.assertEqual(code, 1)
        self.assertIn("not logged in", text)

    def test_missing_claude_fails(self):
        lines = []
        with mock.patch.object(config_check.shutil, "which", return_value=None):
            code = config_check.check_config(environ={}, out=lines.append,
                                             run=fake_run, platform="win32")
        self.assertEqual(code, 1)
        self.assertIn("not found", "\n".join(lines))

    def test_timers_are_skipped_off_linux(self):
        _, text = report({}, platform="win32")
        self.assertIn("skipped", text)


class TestEmail(unittest.TestCase):
    def test_dry_run_writes_the_outbox_files(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        clean = {k: "" for k in mailer.ENV_KEYS}
        lines = []
        with mock.patch.dict(os.environ, clean), \
                mock.patch.object(mailer, "OUTBOX_DIR", tmp):
            code = config_check.test_email(out=lines.append)
        self.assertEqual(code, 0)
        self.assertIn("DRY RUN", "\n".join(lines))
        self.assertEqual(sorted(os.path.splitext(f)[1] for f in os.listdir(tmp)),
                         [".html", ".txt"])

    def test_failure_returns_nonzero_without_leaking_the_password(self):
        env = dict(SECRETS, SMTP_PORT="2525", SMTP_STARTTLS="0")
        lines = []
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(mailer.smtplib, "SMTP", side_effect=OSError("refused")):
            code = config_check.test_email(out=lines.append)
        self.assertEqual(code, 1)
        text = "\n".join(lines)
        self.assertIn("FAILED", text)
        self.assertNotIn(SECRETS["SMTP_PASSWORD"], text)

    def test_success_path(self):
        env = dict(SECRETS, SMTP_PORT="2525", SMTP_STARTTLS="0")
        lines = []
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(mailer.smtplib, "SMTP") as smtp:
            code = config_check.test_email(out=lines.append)
        self.assertEqual(code, 0)
        smtp.return_value.__enter__.return_value.send_message.assert_called_once()
        self.assertNotIn(SECRETS["SMTP_PASSWORD"], "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
