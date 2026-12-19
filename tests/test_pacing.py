"""Pacing (pacing.py) and what uses it: quiet hours, the login-redirect rule
for removed listings, the recheck age, and the report refresh's logged-in
top-up. No network: requests and searches are mocked."""
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from facebook_scraper import alerts, health, pacing
from facebook_scraper.db_instance import db
from facebook_scraper.models import (CarBrand, CarModel, Listing, SOURCE_FACEBOOK, utcnow)
from facebook_scraper.scrapers import detail, search
from facebook_scraper.tests.test_fixer_categories import anchor, make_app


class QuietHours(unittest.TestCase):
    def at(self, hh, mm, day=date(2026, 12, 19)):
        return datetime(day.year, day.month, day.day, hh, mm)

    @mock.patch.dict(os.environ, {"FB_QUIET_HOURS": "23:30-06:30", "FB_QUIET_JITTER_MIN": "0"})
    def test_the_window_wraps_midnight(self):
        self.assertTrue(pacing.is_quiet(self.at(23, 45)))
        self.assertTrue(pacing.is_quiet(self.at(3, 0)))
        self.assertFalse(pacing.is_quiet(self.at(6, 30)))
        self.assertFalse(pacing.is_quiet(self.at(12, 0)))
        self.assertFalse(pacing.is_quiet(self.at(23, 29)))

    @mock.patch.dict(os.environ, {"FB_QUIET_HOURS": "23:30-06:30", "FB_QUIET_JITTER_MIN": "20"})
    def test_the_edges_move_by_day_within_the_jitter(self):
        starts = {pacing.quiet_window(date(2026, 12, d))[0] for d in range(1, 29)}
        self.assertGreater(len(starts), 3)
        self.assertTrue(all(23 * 60 + 10 <= s <= 23 * 60 + 50 for s in starts))
        # The same day always gives the same window.
        self.assertEqual(pacing.quiet_window(date(2026, 12, 5)),
                         pacing.quiet_window(date(2026, 12, 5)))

    @mock.patch.dict(os.environ, {"FB_QUIET_HOURS": ""})
    def test_empty_turns_it_off(self):
        self.assertFalse(pacing.is_quiet(self.at(3, 0)))

    def test_a_hand_started_run_ignores_it(self):
        with mock.patch.object(pacing, "is_quiet", return_value=True):
            self.assertTrue(pacing.quiet_now())
            pacing.set_manual(True)
            try:
                self.assertFalse(pacing.quiet_now())
            finally:
                pacing.set_manual(False)

    def test_nothing_reaches_facebook_in_quiet_hours(self):
        with mock.patch.object(pacing, "quiet_now", return_value=True), \
                mock.patch.object(detail._http, "get") as get, \
                mock.patch.object(search, "gql_search") as gql, \
                mock.patch.object(search.public_search, "search") as pub:
            self.assertEqual(detail.fetch_detail("123"), (None, False))
            self.assertEqual(search._scan_term("toyota", mock.Mock()), (0, 0))
            self.assertTrue(search.main()["quiet"])
        get.assert_not_called()
        gql.assert_not_called()
        pub.assert_not_called()

    @mock.patch.dict(os.environ, {"FB_MIN_INTERVAL": "3", "FB_MAX_INTERVAL": "12"})
    def test_gaps_are_random_within_the_bounds(self):
        slept = []
        with mock.patch.object(pacing.time, "sleep", slept.append), \
                mock.patch.object(pacing.time, "monotonic", return_value=1000.0):
            pacing._last_request_at = 1000.0
            for _ in range(30):
                pacing.wait()
        self.assertTrue(all(3 <= s <= 12 for s in slept))
        self.assertGreater(len({round(s, 3) for s in slept}), 10)


class DbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.brisbane = anchor("Brisbane", -27.47, 153.03)
        brand = CarBrand(name="Mazda")
        db.session.add(brand)
        db.session.flush()
        self.mx5 = CarModel(brand_id=brand.id, name="MX-5", search_term="mx5",
                            min_price=1000, max_price=20000)
        db.session.add(self.mx5)
        db.session.commit()
        detail._walls_unreliable = False
        alerts.clear_alert(health.THROTTLE_KEY)
        alerts.clear_alert(health.SESSION_KEY)

    def tearDown(self):
        detail._walls_unreliable = False
        alerts.clear_alert(health.THROTTLE_KEY)
        alerts.clear_alert(health.SESSION_KEY)
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add(self, fb_id, seen_days_ago, **extra):
        now = utcnow()
        row = Listing(fb_id=fb_id, title="2001 Mazda MX-5", price_amount=5000.0,
                      source=SOURCE_FACEBOOK, location_text="Brisbane, QLD",
                      first_seen_at=now - timedelta(days=30),
                      last_seen_at=now - timedelta(days=seen_days_ago), **extra)
        db.session.add(row)
        db.session.commit()
        return row


class LoginWall(DbCase):
    def wall(self):
        resp = mock.Mock(status_code=200, text="<html>log in</html>",
                         url="https://www.facebook.com/login/?next=%2Fmarketplace%2F")
        return mock.patch.object(detail._http, "get", return_value=resp)

    def test_two_redirects_a_day_apart_on_an_unseen_listing_mean_gone(self):
        row = self.add("111", seen_days_ago=5)
        with self.wall():
            self.assertEqual(detail.fetch_detail("111"), (None, False))     # first: noted
            self.assertIsNotNone(row.login_wall_at)
            self.assertEqual(detail.fetch_detail("111"), (None, False))     # same day: not yet
            row.login_wall_at = utcnow() - timedelta(hours=21)
            self.assertEqual(detail.fetch_detail("111"), (None, True))      # a day later: gone

    def test_a_listing_a_search_saw_lately_is_never_gone_and_stops_the_rule(self):
        fresh = self.add("222", seen_days_ago=0)
        stale = self.add("333", seen_days_ago=5,
                         login_wall_at=utcnow() - timedelta(days=2))
        with self.wall():
            self.assertEqual(detail.fetch_detail("222"), (None, False))
            self.assertIsNone(fresh.login_wall_at)
            # Facebook is walling live listings: nothing is gone this process.
            self.assertEqual(detail.fetch_detail("333"), (None, False))

    def test_recently_seen_but_unchecked_listing_is_not_gone(self):
        row = self.add("444", seen_days_ago=2, login_wall_at=utcnow() - timedelta(days=2))
        with self.wall():
            self.assertEqual(detail.fetch_detail("444"), (None, False))
        self.assertTrue(row.is_active)

    def test_a_page_that_loads_clears_the_mark(self):
        row = self.add("555", seen_days_ago=5, login_wall_at=utcnow())
        detail.apply_detail(row, {"description": "fine"})
        self.assertIsNone(row.login_wall_at)


class RecheckAge(DbCase):
    @mock.patch.dict(os.environ, {"FB_RECHECK_MIN_AGE_HOURS": "48", "FB_RECHECK_BUDGET": "10"})
    def test_only_listings_neither_checked_nor_seen_for_two_days(self):
        old = utcnow() - timedelta(days=3)
        self.add("1", seen_days_ago=3, car_model_id=self.mx5.id, detail_fetched_at=old)
        self.add("2", seen_days_ago=0, car_model_id=self.mx5.id, detail_fetched_at=old)
        self.add("3", seen_days_ago=3, car_model_id=self.mx5.id, detail_fetched_at=old,
                 last_checked_at=utcnow() - timedelta(hours=5))
        asked = []
        with mock.patch.object(detail, "fetch_detail",
                               lambda fb: (asked.append(fb), (None, False))[1]):
            detail.recheck()
        self.assertEqual(asked, ["1"])


class TopUp(DbCase):
    def setUp(self):
        super().setUp()
        pacing.spend_logged_in(-100)          # a full allowance
        self.addCleanup(lambda: os.path.exists(pacing.LOGGED_IN_PATH)
                        and os.remove(pacing.LOGGED_IN_PATH))

    def run_refresh(self, first_page, logged_in=(48, 30), dead=False):
        calls = []

        def fake_scan(term, location, **kw):
            calls.append(kw)
            if kw.get("public") is False:
                if dead:
                    raise search.SessionExpired("checkpoint")
                search._requests += 2
                return logged_in
            search._requests += 1
            return first_page

        with mock.patch.object(search, "_scan_term", fake_scan):
            out = search.refresh([(self.mx5, self.brisbane)], [])
        return out, calls

    def test_a_full_new_first_page_is_searched_deeper_logged_in(self):
        out, calls = self.run_refresh((24, 24))
        self.assertEqual([c.get("public") for c in calls], [None, False])
        self.assertEqual(calls[1]["min_pages"], 2)
        self.assertEqual(out["logged_in"]["requests"], 2)
        self.assertEqual(out["new"], 24 + 30)
        self.assertLess(pacing.logged_in_available(), pacing.logged_in_burst())

    def test_a_first_page_with_little_new_stays_logged_out(self):
        out, calls = self.run_refresh((24, 3))
        self.assertEqual(len(calls), 1)
        self.assertEqual(out["logged_in"]["requests"], 0)

    def test_the_first_pass_is_logged_out(self):
        with mock.patch.object(search, "_scan_term_public", return_value=(5, 1)) as pub, \
                mock.patch.object(search, "gql_search") as gql:
            search.refresh([(self.mx5, self.brisbane)], [])
        pub.assert_called_once()
        gql.assert_not_called()

    def test_not_in_logged_out_only_mode(self):
        with mock.patch("facebook_scraper.login_mode.logged_out_only", return_value=True):
            out, calls = self.run_refresh((24, 24))
        self.assertEqual(len(calls), 1)

    def test_not_once_the_allowance_is_spent(self):
        pacing.spend_logged_in(100)
        out, calls = self.run_refresh((24, 24))
        self.assertEqual(len(calls), 1)

    def test_an_empty_logged_in_search_raises_the_blocked_alert(self):
        out, _ = self.run_refresh((24, 24), logged_in=(0, 0))
        self.assertTrue(health.search_throttled())

    def test_a_dead_login_stops_the_top_up(self):
        out, _ = self.run_refresh((24, 24), dead=True)
        self.assertEqual(out["logged_in"]["pairs"], 0)


if __name__ == "__main__":
    unittest.main()
