"""Report on/off switches (report_toggles.py): the file, the Reports page, and
what each report does while switched off."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from facebook_scraper import report_toggles, runner
from facebook_scraper.analysis import claude_cli, fixers
from facebook_scraper.db_instance import db
from facebook_scraper.models import ListingAnalysis
from facebook_scraper.tests.test_fixer_categories import make_app
from facebook_scraper.tests import test_fixers


def reset():
    if os.path.exists(report_toggles.PATH):
        os.remove(report_toggles.PATH)


class Switches(unittest.TestCase):
    def setUp(self):
        reset()
        self.addCleanup(reset)

    def test_everything_is_on_until_switched_off(self):
        self.assertEqual(report_toggles.states(), {"fixers": True, "mx5": True, "r33": True, "watchlist": True})
        report_toggles.set_enabled("fixers", False)
        self.assertFalse(report_toggles.enabled("fixers"))
        self.assertTrue(report_toggles.enabled("mx5"))
        with open(report_toggles.PATH, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"fixers": False})
        report_toggles.set_enabled("fixers", True)
        self.assertTrue(report_toggles.enabled("fixers"))
        with self.assertRaises(ValueError):
            report_toggles.set_enabled("nope", False)

    def test_an_unreadable_file_means_on(self):
        with open(report_toggles.PATH, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        self.assertTrue(report_toggles.enabled("fixers"))

    def test_which_jobs_are_skipped(self):
        report_toggles.set_enabled("fixers", False)
        self.assertTrue(report_toggles.job_enabled("report-fixers"))    # watch list still goes
        report_toggles.set_enabled("mx5", False)
        report_toggles.set_enabled("r33", False)
        self.assertFalse(report_toggles.job_enabled("report-fixers"))
        self.assertFalse(report_toggles.job_enabled("report-mx5"))
        self.assertTrue(report_toggles.job_enabled("all"))              # not a report

    def test_a_switched_off_job_returns_before_the_lock(self):
        for name in ("mx5", "r33"):
            report_toggles.set_enabled(name, False)
        with mock.patch.object(runner, "FileLock", side_effect=AssertionError("locked")):
            out = runner.run_job("report-mx5")
        self.assertEqual((out["success"], out["skipped"], out["steps"]), (True, "switched off", {}))


class Page(unittest.TestCase):
    def setUp(self):
        reset()
        self.addCleanup(reset)
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            for engine in db.engines.values():
                engine.dispose()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_page_lists_and_flips_each_report(self):
        html = self.client.get("/facebook/reports").get_data(as_text=True)
        for label in ("Fixer report", "MX-5 parts", "R33 Skylines"):
            self.assertIn(label, html)
        self.assertEqual(html.count("Switch off"), 4)
        r = self.client.post("/facebook/reports/fixers/toggle")
        self.assertEqual(r.status_code, 302)
        self.assertFalse(report_toggles.enabled("fixers"))
        html = self.client.get("/facebook/reports").get_data(as_text=True)
        self.assertEqual((html.count("Switch off"), html.count("Switch on")), (3, 1))
        self.client.post("/facebook/reports/fixers/toggle")
        self.assertTrue(report_toggles.enabled("fixers"))
        self.client.post("/facebook/reports/bogus/toggle")              # ignored
        self.assertEqual(report_toggles.states(), {"fixers": True, "mx5": True, "r33": True, "watchlist": True})


class FixersOff(test_fixers.Base):
    def setUp(self):
        super().setUp()
        reset()
        self.addCleanup(reset)

    def test_no_recheck_no_analysis_no_fixer_cars(self):
        self.add("a")
        report_toggles.set_enabled("fixers", False)
        boom = AssertionError("should not be called")
        with mock.patch.object(claude_cli, "analyse", side_effect=boom), \
                mock.patch.object(fixers.detail, "fetch_detail", side_effect=boom), \
                mock.patch.object(fixers, "record_watch_lots", return_value=0):
            stats = fixers.main()
        self.assertTrue(stats["switched_off"])
        self.assertEqual(ListingAnalysis.query.count(), 0)
        self.assertFalse(os.path.exists(self.outbox))


if __name__ == "__main__":
    unittest.main()
