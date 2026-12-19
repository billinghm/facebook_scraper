"""Facebook's Sold filter: the request variable, storing sold rows, the daily
sold rotation, and backing off while search is blocked for the login.

No network: the GraphQL call and the payload parser are mocked."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from facebook_scraper import alerts, health
from facebook_scraper.db_instance import db
from facebook_scraper.models import (CarBrand, CarModel, CategoryTerm, Listing, ScanState,
                                     SearchCategory, SearchLocation, utcnow)
from facebook_scraper.scrapers import gql_client, search
from facebook_scraper.tests.test_fixer_categories import anchor, make_app

TEMPLATE = json.dumps({
    "count": 24, "cursor": None,
    "params": {"bqf": {"callsite": "COMMERCE_MKTPLACE_WWW", "query": "x"},
               "browse_request_params": {
                   "commerce_search_and_rp_available": True,
                   "commerce_search_and_rp_category_id": [],
                   "filter_location_latitude": 0, "filter_location_longitude": 0,
                   "filter_radius_km": 1, "filter_price_lower_bound": 0,
                   "filter_price_upper_bound": 214748364700}}})


def brp(variables_json):
    return json.loads(variables_json)["params"]["browse_request_params"]


class Variables(unittest.TestCase):
    def build(self, template=TEMPLATE, **kw):
        return gql_client.build_variables(template, query="impreza", latitude=-27.4,
                                          longitude=153.0, radius_km=300, **kw)

    def test_for_sale_is_the_default(self):
        self.assertIs(brp(self.build())["commerce_search_and_rp_available"], True)

    def test_sold_sets_the_availability_filter_false(self):
        out = brp(self.build(available=False))
        self.assertIs(out["commerce_search_and_rp_available"], False)
        self.assertEqual(out["filter_radius_km"], 300)

    def test_sold_without_the_filter_in_the_template_refuses(self):
        template = json.loads(TEMPLATE)
        del template["params"]["browse_request_params"]["commerce_search_and_rp_available"]
        with self.assertRaises(gql_client.GraphQLError):
            self.build(json.dumps(template), available=False)
        # A for-sale search doesn't need it.
        self.build(json.dumps(template))


class SoldSearch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.brisbane = anchor("Brisbane", -27.47, 153.03)
        self.sydney = anchor("Sydney", -33.87, 151.21)
        brand = CarBrand(name="Subaru")
        db.session.add(brand)
        db.session.flush()
        self.impreza = CarModel(brand_id=brand.id, name="Impreza", search_term="subaru impreza",
                                min_price=1000, max_price=20000)
        db.session.add(self.impreza)
        db.session.commit()
        os.environ.pop("FB_SOLD_BUDGET", None)
        alerts.clear_alert(health.THROTTLE_KEY)

    def tearDown(self):
        alerts.clear_alert(health.THROTTLE_KEY)
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def row(self, fb_id, sold, price=5000):
        return {"fb_id": fb_id, "title": "2009 Subaru Impreza", "price_amount": float(price),
                "location_text": "Brisbane, QLD", "location_state": "QLD", "is_sold": sold,
                "fb_category_id": "807311116002614", "year": 2009}

    def run_scan(self, pages_of_rows, **kw):
        calls = []
        pages = iter(pages_of_rows)

        def fake_search(**kwargs):
            calls.append(kwargs)
            return {}

        def fake_parse(_payload):
            rows = next(pages, [])
            return rows, {"has_next_page": True, "end_cursor": "c"}

        with mock.patch.object(search, "gql_search", fake_search), \
                mock.patch.object(search, "parse_search_payload", fake_parse), \
                mock.patch.object(search, "_throttle"), \
                mock.patch.object(search.images, "cache_image", return_value=None):
            result = search._scan_term("subaru impreza", self.brisbane, **kw)
        return result, calls

    def test_sold_rows_are_stored_sold_and_inactive(self):
        live = Listing(fb_id="old", title="2009 Subaru Impreza", price_amount=6000,
                       is_active=True, is_sold=False)
        db.session.add(live)
        db.session.commit()
        (seen, new), calls = self.run_scan(
            [[self.row("old", True, 5500), self.row("s2", True), self.row("x", False)],
             [self.row("s3", True)]], sold=True, pages=2)
        self.assertEqual((seen, new), (3, 2))     # the unflagged row is dropped
        self.assertTrue(all(c["available"] is False for c in calls))
        self.assertEqual(len(calls), 2)            # fixed pages, even with nothing new
        for fb_id in ("old", "s2", "s3"):
            row = db.session.get(Listing, fb_id)
            self.assertTrue(row.is_sold, fb_id)
            self.assertFalse(row.is_active, fb_id)
        self.assertIsNone(db.session.get(Listing, "x"))
        self.assertEqual(db.session.get(Listing, "old").price_amount, 5500)

    def test_a_sold_page_with_nothing_marked_sold_is_ignored(self):
        """If Facebook ignored the filter, the rows are live cars: storing them
        as sold would poison the sold-price comparison."""
        (seen, new), calls = self.run_scan([[self.row("a", False), self.row("b", False)]],
                                           sold=True)
        self.assertEqual((seen, new), (0, 0))
        self.assertEqual(Listing.query.count(), 0)

    def test_ordinary_search_still_asks_for_sale_and_keeps_rows_active(self):
        (seen, _), calls = self.run_scan([[self.row("a", False)]], pages=1)
        self.assertEqual(seen, 1)
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0]["available"], True)
        self.assertTrue(db.session.get(Listing, "a").is_active)

    def test_refresh_searches_the_given_pairs_and_stamps_them(self):
        with mock.patch.object(search, "_scan_term", return_value=(5, 1)) as scan:
            out = search.refresh([(self.impreza, self.brisbane)], [])
        self.assertEqual((out["pairs"], out["seen"]), (1, 5))
        self.assertFalse(any(c.kwargs.get("sold") for c in scan.call_args_list))
        state = db.session.get(ScanState, (self.impreza.id, self.brisbane.id))
        self.assertIsNotNone(state.last_scanned_at)

    def test_refresh_still_runs_while_search_is_blocked(self):
        """It goes logged out (inside _scan_term) rather than skipping."""
        self.raise_throttle()
        with mock.patch.object(search, "_scan_term", return_value=(4, 1)) as scan:
            out = search.refresh([(self.impreza, self.brisbane)], [])
        self.assertTrue(scan.called)
        self.assertEqual(out["seen"], 4)

    def test_blocked_account_searches_logged_out(self):
        self.raise_throttle()
        rows = [self.row("p1", False), self.row("p2", False)]
        with mock.patch.object(search.public_search, "search", return_value=rows) as pub, \
                mock.patch.object(search, "gql_search") as gql, \
                mock.patch.object(search, "_throttle"), \
                mock.patch.object(search.images, "cache_image", return_value=None):
            seen, new = search._scan_term("subaru impreza", self.brisbane, price_min=1000,
                                          price_max=20000)
            sold_seen, _ = search._scan_term("subaru impreza", self.brisbane, sold=True)
        gql.assert_not_called()
        self.assertEqual((seen, new), (2, 2))
        self.assertEqual(sold_seen, 0)                 # nothing marked sold: ignored
        first = pub.call_args_list[0].kwargs
        self.assertEqual((first["location_name"], first["price_max"], first["available"]),
                         ("Brisbane", 20000, True))
        self.assertIs(pub.call_args_list[1].kwargs["available"], False)
        self.assertTrue(db.session.get(Listing, "p1").is_active)

    def test_logged_out_skips_an_anchor_with_no_city_page(self):
        nowhere = anchor("Oodnadatta", -27.55, 135.45)
        with mock.patch.object(search.public_search, "search") as pub, \
                mock.patch.object(search, "_throttle"):
            out = search._scan_term("r33", nowhere, public=True)
        self.assertEqual(out, (0, 0))
        pub.assert_not_called()

    def test_mx5_report_refresh_picks_what_the_report_reads(self):
        from facebook_scraper.analysis import mx5_parts
        nissan = CarBrand(name="Nissan")
        mazda = CarBrand(name="Mazda")
        db.session.add_all([nissan, mazda])
        db.session.flush()
        mx5 = CarModel(brand_id=mazda.id, name="MX-5", search_term="mazda mx-5, mazda miata")
        r33 = CarModel(brand_id=nissan.id, name="R33 Skyline",
                       search_term="nissan r33 skyline, r33")
        anchor("Melbourne", -37.81, 144.96)
        anchor("Perth", -31.95, 115.86)
        cat = SearchCategory(name="MX-5 Parts", location_id=self.brisbane.id, radius_km=100)
        db.session.add_all([mx5, r33, cat])
        db.session.flush()
        db.session.add(CategoryTerm(category_id=cat.id, term="mx5 parts car", search=True))
        db.session.add(CategoryTerm(category_id=cat.id, term="miata", search=False))
        db.session.commit()
        with mock.patch.object(search, "refresh", return_value={}) as refresh:
            mx5_parts.refresh_searches()
        pairs, triples = refresh.call_args.args
        got = sorted((m.name, loc.name) for m, loc in pairs)
        self.assertEqual(got, [("MX-5", "Brisbane"), ("R33 Skyline", "Brisbane"),
                               ("R33 Skyline", "Melbourne"), ("R33 Skyline", "Sydney")])
        self.assertEqual([(c.name, t.term, l.name) for c, t, l in triples],
                         [("MX-5 Parts", "mx5 parts car", "Brisbane")])

    def raise_throttle(self):
        alerts.raise_alert(health.THROTTLE_KEY, alerts.CRITICAL, "t", "d", "f")

    @mock.patch.dict(os.environ, {"FB_SWEEP_LOGGED_IN": "1"})
    def test_blocked_search_probes_logged_in_then_sweeps_logged_out(self):
        self.raise_throttle()
        busy = {"pairs": 3, "seen": 40, "new": 2}
        none = {"pairs": 0, "seen": 0, "new": 0}
        rotated = {**busy, "models": busy, "categories": none, "spent": 3}
        with mock.patch.object(search, "_scan_term", return_value=(0, 0)) as scan, \
                mock.patch.object(search, "sweep_rotation", return_value=rotated) as rotation, \
                mock.patch.object(search, "deactivate_stale"):
            out = search.main()
        scan.assert_called_once()                        # the probe
        self.assertIs(scan.call_args.kwargs["public"], False)
        self.assertEqual(scan.call_args.kwargs["pages"], 1)
        rotation.assert_called_once()                    # logged out, inside _scan_term
        self.assertTrue(out["throttled"])
        self.assertEqual(out["seen"], 40)
        # Listings seen logged out say nothing about the account: the alert stays.
        health.check_session({"search": out})
        self.assertTrue(health.search_throttled())

    @mock.patch.dict(os.environ, {"FB_SWEEP_LOGGED_IN": "1"})
    def test_a_probe_that_sees_listings_resumes_the_sweep(self):
        self.raise_throttle()
        busy = {"pairs": 12, "seen": 40, "new": 2}
        none = {"pairs": 0, "seen": 0, "new": 0}
        rotated = {**busy, "models": busy, "categories": none, "spent": 3}
        with mock.patch.object(search, "_scan_term", return_value=(24, 0)), \
                mock.patch.object(search, "sweep_rotation", return_value=rotated) as rotation, \
                mock.patch.object(search, "deactivate_stale"):
            out = search.main()
        rotation.assert_called_once()
        self.assertNotIn("throttled", out)
        health.check_session({"search": out})
        self.assertFalse(health.search_throttled())


class DeadLogin(unittest.TestCase):
    """A dead login (expired, checkpoint) falls back to searching logged out
    instead of failing the run, and is retried now and then."""

    def setUp(self):                     # SoldSearch's fixtures, not its tests
        SoldSearch.setUp(self)
        alerts.clear_alert(health.SESSION_KEY)

    def tearDown(self):
        alerts.clear_alert(health.SESSION_KEY)
        SoldSearch.tearDown(self)

    def test_a_dead_login_repeats_the_term_logged_out_and_stays_logged_out(self):
        dead = search.SessionExpired("Facebook redirected to /checkpoint/123")
        with mock.patch.object(search, "gql_search", side_effect=dead) as gql,                 mock.patch.object(search, "_scan_term_public", return_value=(24, 3)) as public:
            self.assertEqual(search._scan_term("subaru impreza", self.brisbane), (24, 3))
            self.assertTrue(health.session_dead())
            self.assertIn("checkpoint", alerts.active()[0]["detail"])
            # The rest of the run goes straight to logged out: no more login tries.
            search._scan_term("subaru impreza", self.sydney)
        self.assertEqual(gql.call_count, 1)
        self.assertEqual(public.call_count, 2)

    def test_the_probe_does_not_fall_back(self):
        dead = search.SessionExpired("logged-out page")
        with mock.patch.object(search, "gql_search", side_effect=dead),                 mock.patch.object(search, "_scan_term_public") as public:
            with self.assertRaises(search.SessionExpired):
                search._probe()
        public.assert_not_called()

    def run_main(self, probe):
        busy = {"pairs": 3, "seen": 40, "new": 2}
        none = {"pairs": 0, "seen": 0, "new": 0}
        rotated = {**busy, "models": busy, "categories": none, "spent": 3}
        with mock.patch.object(search, "_probe", **probe) as p,                 mock.patch.object(search, "sweep_rotation", return_value=rotated),                 mock.patch.object(search, "deactivate_stale"):
            return search.main(), p

    def test_a_logged_out_run_is_flagged_and_does_not_clear_the_alert(self):
        health.session_failed("checkpoint")
        with mock.patch.object(health, "should_retry_login", return_value=False):
            out, probe = self.run_main({"return_value": 24})
        probe.assert_not_called()                        # not due: no login try
        self.assertTrue(out["logged_out"])
        self.assertEqual(out["seen"], 40)
        health.check_session({"search": out})
        self.assertTrue(health.session_dead())

    @mock.patch.dict(os.environ, {"FB_SWEEP_LOGGED_IN": "1"})
    def test_a_due_retry_that_works_resumes_logged_in(self):
        health.session_failed("checkpoint")
        with mock.patch.object(health, "should_retry_login", return_value=True):
            out, probe = self.run_main({"return_value": 24})
        probe.assert_called_once()
        self.assertFalse(health.session_dead())
        self.assertNotIn("logged_out", out)

    def test_a_due_retry_that_fails_stays_logged_out(self):
        health.session_failed("checkpoint")
        with mock.patch.object(health, "should_retry_login", return_value=True):
            out, _ = self.run_main({"side_effect": search.SessionExpired("still dead")})
        self.assertTrue(health.session_dead())
        self.assertTrue(out["logged_out"])

    def test_the_login_is_retried_on_a_new_login_file_or_every_six_hours(self):
        login = os.path.join(self.tmp, "storage_state.json")
        open(login, "w").close()
        now = utcnow()
        with mock.patch("facebook_scraper.scrapers.session.STORAGE_STATE_PATH", login):
            self.assertTrue(health.should_retry_login(now))
            self.assertFalse(health.should_retry_login(now + timedelta(hours=1)))
            self.assertTrue(health.should_retry_login(now + timedelta(hours=6)))
            os.utime(login, (1, 1))                      # a fresh copy from init_session.py
            self.assertTrue(health.should_retry_login(now + timedelta(hours=6, minutes=30)))
            self.assertFalse(health.should_retry_login(now + timedelta(hours=7)))


class DailyAllowance(unittest.TestCase):
    """The token bucket and the combined rotation that spends it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.brisbane = anchor("Brisbane", -27.47, 153.03)
        self.sydney = anchor("Sydney", -33.87, 151.21)
        brand = CarBrand(name="Mazda")
        db.session.add(brand)
        db.session.flush()
        self.mx5 = CarModel(brand_id=brand.id, name="MX-5", search_term="mazda mx-5, mazda miata")
        cat = SearchCategory(name="Fixer Cars", location_id=self.brisbane.id, radius_km=75)
        db.session.add_all([self.mx5, cat])
        db.session.flush()
        for t in ("needs work", "project car", "mechanic special"):
            db.session.add(CategoryTerm(category_id=cat.id, term=t, search=True))
        db.session.commit()
        self.env = mock.patch.dict(os.environ, {"FB_SEARCHES_PER_DAY": "80",
                                                "FB_SEARCH_BURST": "4"})
        self.env.start()
        if os.path.exists(search.BUDGET_PATH):
            os.remove(search.BUDGET_PATH)
        alerts.clear_alert(health.THROTTLE_KEY)

    def tearDown(self):
        self.env.stop()
        if os.path.exists(search.BUDGET_PATH):
            os.remove(search.BUDGET_PATH)
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_bucket_fills_at_the_daily_rate_up_to_the_burst(self):
        now = utcnow()
        self.assertEqual(search.available_searches(now), 4)          # first run: a burst
        search._save_budget(-1.0, now)
        self.assertAlmostEqual(search.available_searches(now + timedelta(minutes=30)),
                               -1 + 80 / 48, places=3)
        self.assertEqual(search.available_searches(now + timedelta(days=3)), 4)

    def fake_scan(self, cost_per_term=1):
        def scan(term, location, **kw):
            search._requests += cost_per_term
            return 10, 1
        return mock.patch.object(search, "_scan_term", side_effect=scan)

    def test_rotation_mixes_both_axes_and_stops_at_the_allowance(self):
        with self.fake_scan():
            out = search.sweep_rotation(3)
        # Never-scanned pairs first; a model pair costs 2 (two terms) and is
        # finished once started, so the spend may pass 3.
        self.assertGreaterEqual(out["spent"], 3)
        self.assertLessEqual(out["spent"], 4)
        self.assertLess(out["pairs"], 5)
        with self.fake_scan() as scan:
            out2 = search.sweep_rotation(100)
        # A big allowance walks the whole grid once: 2 model pairs + 3 terms,
        # the ones the first run missed first.
        self.assertEqual((out2["models"]["pairs"], out2["categories"]["pairs"]), (2, 3))
        first_done = out["pairs"]
        later = [c.args[0] for c in scan.call_args_list]
        self.assertEqual(len(later), 2 * 2 + 3)
        self.assertNotIn(later[0], [c for c in later[-first_done:]] if first_done else [])

    def test_a_run_spends_the_allowance_and_saves_the_rest(self):
        with self.fake_scan(), mock.patch.object(search, "deactivate_stale"):
            out = search.main()
        self.assertGreater(out["pairs"], 0)
        left = search.available_searches()
        self.assertLess(left, 1)                                     # spent this run
        with self.fake_scan() as scan:
            again = search.main()                                    # straight after
        self.assertTrue(again["budget"])
        self.assertEqual(again["pairs"], 0)
        scan.assert_not_called()
        # A run that searched nothing changes no alert.
        health.check_session({"search": again})
        self.assertEqual(alerts.active(), [])

    def test_no_daily_allowance_means_the_old_per_run_budgets(self):
        none = {"pairs": 0, "seen": 0, "new": 0}
        with mock.patch.dict(os.environ, {"FB_SEARCHES_PER_DAY": "0"}), \
                mock.patch.object(search, "sweep_models", return_value=none) as models, \
                mock.patch.object(search, "sweep_categories", return_value=none), \
                mock.patch.object(search, "sweep_rotation") as rotation:
            search.main()
        models.assert_called_once()
        rotation.assert_not_called()


if __name__ == "__main__":
    unittest.main()
