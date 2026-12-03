"""Claude CLI failure classification, the shared pause, and the report loops.

No network and NO real `claude` calls: the CLI is mocked or fed canned output.
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from io import StringIO
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(HERE))          # apps/

from facebook_scraper import alerts, health, tasks
from facebook_scraper.analysis import claude_cli, claude_pause, fixers, mx5_parts
from facebook_scraper.db_instance import db
from facebook_scraper.models import Listing, ListingAnalysis, utcnow
from facebook_scraper.tests import test_fixers, test_mx5_report
from facebook_scraper.analysis import galleries as galleries_mod

NOW = datetime(2026, 12, 2, 1, 0, 0)       # 11:00 in Brisbane


def failure(kind, error="boom", reset_at=None):
    return {"ok": False, "data": None, "error": error, "error_kind": kind,
            "reset_at": reset_at, "cost_usd": None, "duration_ms": None,
            "raw_session_id": None}


class Classify(unittest.TestCase):
    CASES = [
        ("Claude AI usage limit reached|1764640800", "usage_limit"),
        ("You've hit your limit · resets 3pm (Australia/Brisbane)", "usage_limit"),
        ("You've hit your 5-hour limit · resets 4:50pm (Australia/Brisbane)", "usage_limit"),
        ("You've hit your weekly limit · resets Dec 5, 9am (Australia/Brisbane)", "usage_limit"),
        ("5-hour limit reached", "usage_limit"),
        ("rate_limit_error: Rate limit exceeded", "usage_limit"),
        ("You have exceeded your quota", "usage_limit"),
        ("API Error: 429 Too Many Requests", "usage_limit"),
        ("Limit will reset at 15:00", "usage_limit"),
        ("Not logged in · Please run /login", "auth"),
        ("Invalid API key", "auth"),
        ("authentication_error: invalid x-api-key", "auth"),
        ("OAuth token has expired", "auth"),
        ("API Error: 401 Unauthorized", "auth"),
        ("API Error: 403 forbidden", "auth"),
        ("Overloaded", "overloaded"),
        ("API Error: 529 overloaded_error", "overloaded"),
        ("API Error: 500 Internal server error", "overloaded"),
        ("API Error: 502 Bad Gateway", "overloaded"),
        ("API Error: 503 Service Unavailable", "overloaded"),
        ("claude CLI timed out after 420s", "timeout"),
        ("image file(s) missing: ['x.jpg']", "other"),
        ("max turns reached", "other"),
        ("", "other"),
    ]

    def test_table(self):
        for text, kind in self.CASES:
            self.assertEqual(claude_cli.classify_error(text)[0], kind, text)

    def test_legacy_epoch_is_the_reset_time(self):
        kind, reset = claude_cli.classify_error("Claude AI usage limit reached|1764640800")
        self.assertEqual(kind, "usage_limit")
        self.assertEqual(reset, datetime(2025, 12, 2, 2, 0, 0))

    def test_resets_3pm_defaults_to_brisbane_and_rolls_to_tomorrow(self):
        # 15:00 Brisbane = 05:00 UTC, later today
        self.assertEqual(claude_cli.parse_reset_time("resets 3pm", NOW),
                         datetime(2026, 12, 2, 5, 0))
        # 10am already passed (it is 11:00 there): tomorrow
        self.assertEqual(claude_cli.parse_reset_time("resets 10am", NOW),
                         datetime(2026, 12, 2, 0, 0) + timedelta(days=1))

    def test_the_real_cli_limit_message(self):
        text = "You've hit your 5-hour limit · resets 4:50pm (Australia/Brisbane)"
        # 04:50pm Brisbane = 06:50 UTC, later today (it is 11:00 in Brisbane)
        self.assertEqual(claude_cli.classify_error(text, now=NOW),
                         ("usage_limit", datetime(2026, 12, 2, 6, 50)))
        env = {"type": "result", "is_error": True, "subtype": "success", "result": text,
               "api_error_status": 429}
        out = claude_cli.parse_envelope(json.dumps(env))
        self.assertEqual((out["ok"], out["error_kind"]), (False, "usage_limit"))
        self.assertIsNotNone(out["reset_at"])
        weekly = claude_cli.classify_error(
            "You've hit your weekly limit · resets Dec 5, 9am (Australia/Brisbane)", now=NOW)
        self.assertEqual(weekly, ("usage_limit", datetime(2026, 12, 4, 23, 0)))

    def test_resets_24h_with_zone_and_date(self):
        self.assertEqual(claude_cli.parse_reset_time("resets at 15:00 (Australia/Brisbane)", NOW),
                         datetime(2026, 12, 2, 5, 0))
        self.assertEqual(claude_cli.parse_reset_time("resets Dec 5, 9am (Australia/Brisbane)", NOW),
                         datetime(2026, 12, 4, 23, 0))

    def test_unparseable_or_unknown_reset_is_none(self):
        self.assertIsNone(claude_cli.parse_reset_time("hit your limit", NOW))
        self.assertIsNone(claude_cli.parse_reset_time("resets 5", NOW))
        self.assertEqual(claude_cli.classify_error("some new error"), ("other", None))
        self.assertIsNone(claude_cli.classify_error("Not logged in")[1])

    def test_envelope_and_stderr_paths(self):
        env = {"type": "result", "is_error": True, "subtype": "success",
               "result": "You've hit your limit · resets 3pm"}
        out = claude_cli.parse_envelope(json.dumps(env))
        self.assertEqual((out["ok"], out["error_kind"]), (False, "usage_limit"))
        self.assertIsNotNone(out["reset_at"])
        plain = claude_cli.parse_envelope("Claude AI usage limit reached|1764640800")
        self.assertEqual(plain["error_kind"], "usage_limit")
        status = claude_cli.parse_envelope(json.dumps(
            {"is_error": True, "subtype": "error_during_execution", "result": "x",
             "api_error_status": 529}))
        self.assertEqual(status["error_kind"], "overloaded")
        self.assertEqual(claude_cli.parse_envelope(json.dumps(
            {"is_error": False, "subtype": "success", "result": "hi"}))["error_kind"], "other")

        proc = mock.Mock(stdout="", stderr="Error: Not logged in. Please run /login", returncode=1)
        with mock.patch.object(claude_cli, "claude_binary", return_value="claude"), \
                mock.patch.object(claude_cli.subprocess, "run", return_value=proc):
            self.assertEqual(claude_cli.analyse("p", [], {})["error_kind"], "auth")

    def test_timeout_kind(self):
        with mock.patch.object(claude_cli, "claude_binary", return_value="claude"), \
                mock.patch.object(claude_cli.subprocess, "run",
                                  side_effect=claude_cli.subprocess.TimeoutExpired("c", 1)):
            self.assertEqual(claude_cli.analyse("p", [], {})["error_kind"], "timeout")


class PauseMixin:
    """Points the pause file at the test's temp dir."""
    def pause_setup(self):
        path = os.path.join(self.tmp, "claude_pause.json")
        patcher = mock.patch.object(claude_pause, "PAUSE_PATH", path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.pause_path = path
        for name, value in (("ALERTS_PATH", "alerts.json"), ("STATE_PATH", "alert_state.json"),
                            ("LOCK_PATH", "alerts.lock")):
            patcher = mock.patch.object(alerts, name, os.path.join(self.tmp, value))
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CLAUDE_PAUSE_LIMIT_MINUTES", None)

    def emails(self):
        """Pause handling must never send mail: the digest reads alerts.json."""
        return sorted(f for f in os.listdir(self.outbox) if f.endswith(".txt")) \
            if os.path.isdir(self.outbox) else []

    def keys(self):
        return sorted(a["key"] for a in alerts.active())


class PauseState(PauseMixin, test_fixers.Base):
    def setUp(self):
        super().setUp()
        self.pause_setup()

    def test_default_durations_and_env(self):
        s = claude_pause.record_failure(failure("usage_limit"), NOW)
        self.assertEqual(s["until"], (NOW + timedelta(hours=1)).isoformat())
        os.environ["CLAUDE_PAUSE_LIMIT_MINUTES"] = "90"
        claude_pause.clear()
        s = claude_pause.record_failure(failure("usage_limit"), NOW)
        self.assertEqual(s["until"], (NOW + timedelta(minutes=90)).isoformat())
        claude_pause.clear()
        s = claude_pause.record_failure(failure("overloaded"), NOW)
        self.assertEqual(s["until"], (NOW + timedelta(minutes=15)).isoformat())
        claude_pause.clear()
        reset = NOW + timedelta(hours=3)
        s = claude_pause.record_failure(failure("usage_limit", reset_at=reset), NOW)
        self.assertEqual(s["until"], reset.isoformat())
        self.assertEqual(sorted(s), ["first_seen", "kind", "last_seen", "message", "until"])

    def test_expiry_and_auth_never_expires(self):
        claude_pause.record_failure(failure("usage_limit"), NOW)
        self.assertIsNotNone(claude_pause.active_pause(NOW + timedelta(minutes=59)))
        self.assertIsNone(claude_pause.active_pause(NOW + timedelta(minutes=61)))
        claude_pause.record_failure(failure("auth"), NOW)
        self.assertIsNone(claude_pause.read_state()["until"])
        self.assertIsNotNone(claude_pause.active_pause(NOW + timedelta(days=365)))

    def test_pause_raises_and_clears_alerts_and_sends_no_email(self):
        claude_pause.record_failure(failure("usage_limit"), NOW)
        self.assertEqual(self.keys(), ["claude_usage_limit"])
        alert = alerts.active()[0]
        self.assertEqual(alert["severity"], "warning")
        self.assertIn("claude-resume", alert["fix"])
        since = alert["since"]
        claude_pause.record_failure(failure("usage_limit"), NOW + timedelta(minutes=5))
        self.assertEqual(alerts.active()[0]["since"], since)       # kept while it stays active
        claude_pause.record_failure(failure("auth"), NOW + timedelta(minutes=10))
        self.assertEqual(self.keys(), ["claude_logged_out"])       # kind changed
        self.assertEqual(alerts.active()[0]["severity"], "critical")
        self.assertIn("/login", alerts.active()[0]["fix"])
        claude_pause.record_failure(failure("overloaded"), NOW + timedelta(minutes=20))
        self.assertEqual(self.keys(), ["claude_overloaded"])
        self.assertTrue(claude_pause.clear())
        self.assertEqual(self.keys(), [])
        self.assertEqual(self.emails(), [])

    def test_atomic_write_leaves_no_temp_files(self):
        claude_pause.record_failure(failure("auth"), NOW)
        self.assertEqual([f for f in os.listdir(self.tmp) if f.endswith(".tmp")], [])
        self.assertEqual(json.load(open(self.pause_path))["kind"], "auth")

    def test_success_clears(self):
        claude_pause.record_failure(failure("usage_limit"), NOW)
        stats = {}
        self.assertFalse(claude_pause.handle_outcome({"ok": True}, stats))
        self.assertFalse(os.path.exists(self.pause_path))
        self.assertEqual(self.keys(), [])


class Repair(PauseMixin, test_fixers.Base):
    def setUp(self):
        super().setUp()
        self.pause_setup()

    def row(self, fb_id, error, attempts=3, status="error", kind="fixer", result=None):
        self.add(fb_id)
        r = ListingAnalysis(listing_id=fb_id, kind=kind, status=status, attempts=attempts,
                            error=error, result_json=result)
        db.session.add(r)
        db.session.commit()
        return r

    def test_resets_only_pausing_errors_and_is_idempotent(self):
        limit = self.row("a", "CLI reported failure (subtype=success): You've hit your limit · resets 3pm")
        auth = self.row("b", "claude CLI exited 1: Not logged in")
        over = self.row("c", "CLI reported failure (subtype=x): API Error: 529 overloaded_error")
        timeout = self.row("d", "claude CLI timed out after 420s")
        other = self.row("e", "CLI succeeded but returned no structured_output (result text: 'rate limit')")
        okrow = self.row("f", None, attempts=1, status="ok", result="{}")
        stale = self.row("g", "usage limit reached", attempts=2, status="ok", result="{}")
        self.assertEqual(claude_pause.repair_rows(), 4)
        for r in (limit, auth, over):
            db.session.refresh(r)
            self.assertEqual((r.attempts, r.status), (0, "error"))
            self.assertTrue(mx5_parts.needs_analysis(r))
        db.session.refresh(stale)
        self.assertEqual((stale.attempts, stale.error, stale.status), (1, None, "ok"))
        for r, n in ((timeout, 3), (other, 3), (okrow, 1)):
            db.session.refresh(r)
            self.assertEqual(r.attempts, n)
        self.assertEqual(claude_pause.repair_rows(), 0)


class FixerLoop(PauseMixin, test_fixers.Job):
    def setUp(self):
        super().setUp()
        self.pause_setup()

    def seed_rows(self):
        for n in "123":
            self.add(n, f"2005 Toyota Camry {n}", price_amount=500.0 * int(n))

    def test_usage_limit_aborts_without_touching_attempts(self):
        self.seed_rows()
        stats, calls = self.run_job([failure("usage_limit"), test_fixers.analysis()])
        self.assertEqual(len(calls), 1)                       # stopped after the first failure
        self.assertEqual(ListingAnalysis.query.count(), 0)    # no row, no attempt
        self.assertEqual((stats["analysed"], stats["errors"]), (0, 0))
        self.assertEqual(stats["aborted"], "usage_limit")
        self.assertIn("resume_after", stats)
        self.assertIn("recheck", stats)                       # non-CLI part still ran
        self.assertEqual(claude_pause.read_state()["kind"], "usage_limit")
        self.assertEqual(self.keys(), ["claude_usage_limit"])
        self.assertEqual(self.emails(), [])

    def test_existing_error_row_is_left_exactly_as_it_was(self):
        self.seed_rows()
        db.session.add(ListingAnalysis(listing_id="1", kind="fixer", status="error",
                                       attempts=2, error="old problem"))
        db.session.commit()
        self.run_job([failure("auth")])
        row = ListingAnalysis.query.filter_by(listing_id="1").one()
        self.assertEqual((row.attempts, row.error, row.status), (2, "old problem", "error"))

    def test_timeout_still_counts_an_attempt(self):
        self.seed_rows()
        stats, calls = self.run_job([failure("timeout"), failure("other")])
        self.assertEqual(len(calls), 2)
        self.assertEqual(stats["errors"], 2)
        self.assertNotIn("aborted", stats)
        self.assertEqual({r.attempts for r in ListingAnalysis.query.all()}, {1})
        self.assertFalse(os.path.exists(self.pause_path))

    def test_paused_run_makes_no_cli_calls_then_expiry_resumes(self):
        self.seed_rows()
        claude_pause.record_failure(failure("usage_limit"), utcnow())
        stats, calls = self.run_job([test_fixers.analysis()])
        self.assertEqual(calls, [])
        self.assertEqual(stats["paused"], "usage_limit")
        self.assertIn("recheck", stats)
        self.assertEqual(ListingAnalysis.query.count(), 0)
        self.assertEqual(self.keys(), ["claude_usage_limit"])
        # expire it: one success clears the pause and the run proceeds
        state = claude_pause.read_state()
        state["until"] = (utcnow() - timedelta(minutes=1)).isoformat()
        claude_pause._write_state(state)
        stats, calls = self.run_job([test_fixers.analysis(), test_fixers.analysis()])
        self.assertEqual(len(calls), 2)
        self.assertNotIn("paused", stats)
        self.assertFalse(os.path.exists(self.pause_path))

    def test_start_of_run_repairs_damage(self):
        self.seed_rows()
        db.session.add(ListingAnalysis(listing_id="1", kind="fixer", status="error", attempts=3,
                                       error="CLI reported failure (subtype=success): hit your limit"))
        db.session.commit()
        stats, calls = self.run_job([test_fixers.analysis()] * 3)
        self.assertEqual(stats["repaired"], 1)
        self.assertEqual(len(calls), 2)                       # listing 1 is a candidate again


class Mx5Loop(PauseMixin, test_mx5_report.ReportBase):
    def setUp(self):
        super().setUp()
        self.pause_setup()
        self.seed()
        for n in "123":
            self.add(n, f"MX5 wrecker {n}", found_via_category_id=self.cat.id,
                     first_seen_at=utcnow() - timedelta(minutes=int(n)))

    def run_main(self, outcomes):
        calls = []

        def fake(prompt, photos, schema, **kw):
            calls.append(prompt)
            return outcomes.pop(0)

        with mock.patch.object(mx5_parts, "prepare_photos", return_value=[]), \
                mock.patch.object(claude_cli, "analyse", fake), \
                mock.patch.dict(os.environ, {"MX5_MAX_PER_RUN": "5"}):
            return mx5_parts.main(), calls

    def test_usage_limit_aborts_without_touching_attempts(self):
        stats, calls = self.run_main([failure("usage_limit"), {"ok": True}])
        self.assertEqual(len(calls), 1)
        self.assertEqual(ListingAnalysis.query.count(), 0)
        self.assertEqual((stats["analysed"], stats["errors"], stats["aborted"]),
                         (0, 0, "usage_limit"))
        self.assertIn("emailed_matches", stats)               # digest step still ran
        self.assertEqual(self.keys(), ["claude_usage_limit"])

    def test_timeout_still_counts_an_attempt(self):
        stats, calls = self.run_main([failure("timeout")] * 3)
        self.assertEqual(len(calls), 3)
        self.assertEqual(stats["errors"], 3)
        self.assertEqual({r.attempts for r in ListingAnalysis.query.all()}, {1})

    def test_paused_skips_cli_and_auth_stays_paused(self):
        claude_pause.record_failure(failure("auth"), utcnow() - timedelta(days=30))
        stats, calls = self.run_main([])
        self.assertEqual(calls, [])
        self.assertEqual((stats["paused"], stats["resume_after"]), ("auth", None))
        self.assertEqual(stats["candidates"], 0)


class Commands(PauseMixin, test_fixers.Base):
    def setUp(self):
        super().setUp()
        self.pause_setup()

    def run_cmd(self, cmd):
        buf = StringIO()
        with mock.patch("sys.stdout", buf):
            code = tasks.main([cmd])
        return code, buf.getvalue()

    def test_status_is_read_only_and_resume_clears(self):
        code, out = self.run_cmd("claude-status")
        self.assertEqual((code, "not paused" in out), (0, True))
        claude_pause.record_failure(failure("auth"), NOW)
        before = open(self.pause_path).read()
        code, out = self.run_cmd("claude-status")
        self.assertIn("auth", out)
        self.assertEqual(open(self.pause_path).read(), before)
        self.add("1")
        db.session.add(ListingAnalysis(listing_id="1", kind="fixer", status="error", attempts=3,
                                       error="Not logged in"))
        db.session.commit()
        from facebook_scraper import app as app_mod
        with mock.patch.object(app_mod, "app", self.app):
            code, out = self.run_cmd("claude-resume")
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(self.pause_path))
        self.assertEqual(self.keys(), [])
        self.assertIn("1 analysis row", out)
        self.assertEqual(ListingAnalysis.query.one().attempts, 0)
        self.assertIn("no pause", self.run_cmd("claude-resume")[1])

    def test_check_config_shows_pause(self):
        from facebook_scraper import config_check
        claude_pause.record_failure(failure("usage_limit"), utcnow())
        lines = []
        config_check.check_config(environ={}, out=lines.append, run=lambda c, t=20: (None, "x"),
                                  platform="win32")
        self.assertTrue(any("usage_limit" in l for l in lines))
        self.assertTrue(any("claude_usage_limit" in l for l in lines))   # alerts section


class Alerts(PauseMixin, test_fixers.Base):
    def setUp(self):
        super().setUp()
        self.pause_setup()

    def test_shape_since_kept_and_removal(self):
        self.assertEqual(alerts.active(), [])
        alerts.raise_alert("k", "warning", "T", "D", "F", NOW)
        doc = json.load(open(alerts.ALERTS_PATH, encoding="utf-8"))
        self.assertEqual((doc["app"], sorted(doc["alerts"][0])),
                         ("facebook_scraper", ["detail", "fix", "key", "last_seen",
                                               "severity", "since", "title"]))
        self.assertIn("updated_at", doc)
        alerts.raise_alert("k", "critical", "T2", "D2", "F2", NOW + timedelta(hours=2))
        alerts.raise_alert("other", "warning", "T", "D", "F", NOW)
        got = {a["key"]: a for a in alerts.active()}
        self.assertEqual(got["k"]["since"], "2026-12-02T01:00:00+00:00")
        self.assertEqual(got["k"]["last_seen"], "2026-12-02T03:00:00+00:00")
        self.assertEqual((got["k"]["severity"], got["k"]["title"]), ("critical", "T2"))
        self.assertTrue(alerts.clear_alert("k"))
        self.assertEqual([a["key"] for a in alerts.active()], ["other"])
        self.assertFalse(alerts.clear_alert("k"))
        self.assertFalse(any(f.endswith(".tmp") for f in os.listdir(self.tmp)))   # atomic

    def test_corrupt_or_missing_file_is_tolerated_and_never_raises(self):
        self.assertEqual(alerts.active(), [])
        open(alerts.ALERTS_PATH, "w").write("{not json")
        self.assertEqual(alerts.active(), [])
        alerts.raise_alert("k", "warning", "T", "D", "F")        # overwrites the corrupt file
        self.assertEqual(len(alerts.active()), 1)
        with mock.patch.object(alerts, "_write_json", side_effect=OSError("disk full")):
            alerts.raise_alert("z", "warning", "T", "D", "F")
            alerts.clear_alert("k")
            self.assertIsNone(alerts.note_failure("x"))

    def test_session_alert_needs_two_empty_big_sweeps_and_clears_on_listings(self):
        empty = {"search": {"pairs": 12, "seen": 0}, "detail": {"attempted": 5, "enriched": 0,
                                                                  "gone": 0, "missed": 5}}
        health.check_session(empty)
        self.assertEqual(self.keys(), [])                         # one run is not enough
        health.check_session({"search": {"pairs": 3, "seen": 0}})  # too small to prove anything
        self.assertEqual(self.keys(), [])
        health.check_session(empty)
        self.assertEqual(self.keys(), ["fb_session_expired"])
        alert = alerts.active()[0]
        self.assertEqual(alert["severity"], "critical")
        self.assertIn("storage_state.json", alert["fix"])
        health.check_session({"search": {"pairs": 12, "seen": 40}})
        self.assertEqual(self.keys(), [])
        health.check_session(empty)                               # count restarted
        self.assertEqual(self.keys(), [])

    def test_search_block_with_working_enrichment_is_its_own_alert(self):
        """Item pages load but search sees nothing: the login is alive and
        Facebook is blocking search. Not "session expired"; its own alert."""
        blocked = {"search": {"pairs": 12, "seen": 0},
                   "detail": {"attempted": 5, "enriched": 2, "gone": 0}}
        health.check_session(blocked)
        self.assertEqual(self.keys(), [])
        self.assertFalse(health.search_throttled())
        health.check_session(blocked)
        self.assertEqual(self.keys(), ["fb_search_throttled"])
        self.assertTrue(health.search_throttled())
        self.assertEqual(alerts.active()[0]["severity"], "critical")
        self.assertIn("gql_session.json", alerts.active()[0]["fix"])
        health.check_session({"search": {"pairs": 0, "seen": 0, "throttled": True}})
        self.assertEqual(self.keys(), ["fb_search_throttled"])    # a skipped run changes nothing
        health.check_session({"search": {"pairs": 12, "seen": 40}})
        self.assertEqual(self.keys(), [])
        self.assertFalse(health.search_throttled())
        health.check_session(blocked)                             # count restarted
        self.assertEqual(self.keys(), [])

    def test_bootstrap_failure_raises_session_alert(self):
        health.session_bootstrap_failed("Loaded Marketplace but never saw a search GraphQL request")
        self.assertEqual(self.keys(), ["fb_session_expired"])
        self.assertIn("never saw", alerts.active()[0]["detail"])

    def test_auction_alert_after_24h_of_failures_and_clears_on_success(self):
        failed = {"failed": {"grays": "HTTP 403"}}
        health.check_auctions(failed, now=NOW)
        health.check_auctions(failed, now=NOW + timedelta(hours=23))
        self.assertEqual(self.keys(), [])
        health.check_auctions(failed, now=NOW + timedelta(hours=25))
        self.assertEqual(self.keys(), ["auction_grays_failing"])
        self.assertIn("HTTP 403", alerts.active()[0]["detail"])
        health.check_auctions({"failed": {"grays": "x"}}, {"pickles"}, now=NOW + timedelta(hours=26))
        self.assertEqual(self.keys(), ["auction_grays_failing"])  # other source's success is irrelevant
        health.check_auctions({"failed": {}}, {"grays"}, now=NOW + timedelta(hours=30))
        self.assertEqual(self.keys(), [])
        health.check_auctions(failed, now=NOW + timedelta(hours=31))   # a new streak starts over
        self.assertEqual(self.keys(), [])

    def test_runner_wires_session_check_and_it_cannot_fail_a_run(self):
        from facebook_scraper import runner
        with mock.patch.object(runner, "STEPS", {"search": ("s", lambda: {"pairs": 12, "seen": 0, "new": 0})}), \
                mock.patch.dict(runner.JOBS, {"t": ["search"]}), \
                mock.patch.object(runner, "LOCK_PATH", os.path.join(self.tmp, "l.lock")), \
                mock.patch.object(runner, "STATUS_PATH", os.path.join(self.tmp, "s.json")):
            runner.run_job("t")
            self.assertEqual(self.keys(), [])
            res = runner.run_job("t")
            self.assertEqual(self.keys(), ["fb_session_expired"])
            with mock.patch.object(alerts, "_write_json", side_effect=OSError("x")):
                self.assertTrue(runner.run_job("t")["success"])
            self.assertTrue(res["success"])
        self.assertEqual(runner.JOBS["all"][0], "backfill_categories")


class AutoBackfill(test_fixers.Base):
    def test_fills_null_category_ids_in_batches_and_is_idempotent(self):
        from facebook_scraper import maintenance
        for n in range(7):
            self.add(f"x{n}", fb_category_id=None,
                     raw_search_json=json.dumps({"marketplace_listing_category_id": f"{100 + n}"}))
        self.add("nocat", fb_category_id=None, raw_search_json=json.dumps({"other": 1}))
        self.add("junk", fb_category_id=None, raw_search_json="not json")
        self.add("noraw", fb_category_id=None, raw_search_json=None)
        self.add("has", fb_category_id="999", raw_search_json=json.dumps(
            {"marketplace_listing_category_id": "1"}))
        stats = maintenance.backfill_fb_category_ids(batch=3)
        self.assertEqual(stats["filled"], 7)
        self.assertEqual(Listing.query.get("x4").fb_category_id, "104")
        self.assertEqual(Listing.query.get("has").fb_category_id, "999")     # never overwritten
        self.assertIsNone(Listing.query.get("nocat").fb_category_id)
        again = maintenance.backfill_fb_category_ids(batch=3)
        self.assertEqual(again["filled"], 0)

    def test_nothing_to_do_is_one_lookup(self):
        from facebook_scraper import maintenance
        self.assertEqual(maintenance.backfill_fb_category_ids(), {"scanned": 0, "filled": 0})

    def test_runs_at_the_start_of_the_all_job(self):
        from facebook_scraper import runner
        self.assertEqual(runner.JOBS["all"][0], "backfill_categories")
        self.assertIn("backfill_categories", runner.STEPS)


if __name__ == "__main__":
    unittest.main()
