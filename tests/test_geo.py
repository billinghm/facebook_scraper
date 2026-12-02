"""Place geography: the gazetteer, auto-disabling far learned places, and the
places that use the result. No network: the HTTP call and the sleep are faked."""
import os
import shutil
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from facebook_scraper import geo, pricing, runner
from facebook_scraper.db_instance import db
from facebook_scraper.models import CategoryPlace, PlaceCoord, place_key, utcnow
from facebook_scraper.tests.test_fixer_categories import make_app
from facebook_scraper.tests.test_pricing_regions import local_category

PORT_MAC = {"lat": "-31.43", "lon": "152.91"}       # ~ 440 km from Brisbane


class FakeNominatim:
    def __init__(self, answers=None, raises=None):
        self.answers = answers or {}
        self.raises = raises
        self.calls = []

    def __call__(self, town, state):
        self.calls.append((town, state))
        if self.raises:
            raise self.raises
        return self.answers.get(town, [])


class GeoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()
        pricing.reset_caches()

    def tearDown(self):
        pricing.reset_caches()
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def place(self, cat, label):
        return CategoryPlace.query.filter_by(category_id=cat.id, label=label).one()


class Gazetteer(GeoCase):
    def test_haversine(self):
        self.assertAlmostEqual(geo.haversine_km(-27.47, 153.03, -33.87, 151.21), 730, delta=15)

    def test_yards_are_used_before_the_network(self):
        local_category("Fixer", "Brisbane", ["Ipswich, QLD", "Port Macquarie, NSW"])
        fake, sleeps = FakeNominatim({"Port Macquarie": [PORT_MAC]}), []
        stats = geo.geocode_pending(10, fetch=fake, sleep=sleeps.append)
        self.assertEqual(fake.calls, [("Port Macquarie", "NSW")])
        self.assertEqual((stats["yards"], stats["ok"]), (1, 1))
        self.assertIsNotNone(geo.coords_for("ipswich,qld"))
        self.assertEqual(geo.coords_for("Port Macquarie, NSW"), (-31.43, 152.91))
        self.assertEqual(sleeps, [])          # a single request needs no pause

    def test_requests_are_spaced_at_least_a_second_apart(self):
        local_category("Fixer", "Brisbane", ["A, NSW", "B, NSW", "C, NSW"])
        sleeps = []
        geo.geocode_pending(10, fetch=FakeNominatim({"A": [PORT_MAC], "B": [PORT_MAC],
                                                     "C": [PORT_MAC]}), sleep=sleeps.append)
        self.assertEqual(len(sleeps), 2)
        self.assertTrue(all(s >= 1.0 for s in sleeps))

    def test_not_found_is_cached_and_not_retried(self):
        local_category("Fixer", "Brisbane", ["Nowhereville, QLD"])
        fake = FakeNominatim()
        geo.geocode_pending(10, fetch=fake, sleep=lambda s: None)
        geo.geocode_pending(10, fetch=fake, sleep=lambda s: None)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(db.session.get(PlaceCoord, "nowhereville, qld").status, "not_found")
        self.assertIsNone(geo.coords_for("Nowhereville, QLD"))

    def test_budget_caps_network_lookups_and_the_rest_wait(self):
        local_category("Fixer", "Brisbane", ["A, NSW", "B, NSW", "C, NSW"])
        fake = FakeNominatim({"A": [PORT_MAC], "B": [PORT_MAC], "C": [PORT_MAC]})
        stats = geo.geocode_pending(2, fetch=fake, sleep=lambda s: None)
        self.assertEqual((len(fake.calls), stats["deferred"]), (2, 1))
        geo.geocode_pending(2, fetch=fake, sleep=lambda s: None)
        self.assertEqual(len(fake.calls), 3)

    def test_errors_are_retried_after_a_week_only(self):
        local_category("Fixer", "Brisbane", ["Flaky, QLD"])
        now = utcnow()
        bad = mock.Mock(side_effect=ValueError("bad json"))
        geo.geocode_pending(5, now=now, fetch=bad, sleep=lambda s: None)
        self.assertEqual(db.session.get(PlaceCoord, "flaky, qld").status, "error")
        geo.geocode_pending(5, now=now + timedelta(days=2), fetch=bad, sleep=lambda s: None)
        self.assertEqual(bad.call_count, 1)
        ok = FakeNominatim({"Flaky": [PORT_MAC]})
        geo.geocode_pending(5, now=now + timedelta(days=8), fetch=ok, sleep=lambda s: None)
        self.assertEqual(db.session.get(PlaceCoord, "flaky, qld").status, "ok")

    def test_network_down_caches_nothing_and_stops_early(self):
        local_category("Fixer", "Brisbane", [f"T{i}, NSW" for i in range(6)])
        fake = FakeNominatim(raises=geo.GeocoderUnavailable("down"))
        stats = geo.geocode_pending(10, fetch=fake, sleep=lambda s: None)
        self.assertEqual(len(fake.calls), geo.MAX_CONSECUTIVE_FAILURES)
        self.assertTrue(stats["aborted"])
        self.assertEqual(PlaceCoord.query.count(), 0)


class AutoDisable(GeoCase):
    def setUp(self):
        super().setUp()
        # Brisbane anchor is (-27.47, 153.0), the category radius 75 km -> cutoff ~94 km.
        self.cat = local_category("Fixer", "Brisbane",
                                  ["Ipswich, QLD", "Port Macquarie, NSW", "Unknown, QLD"])
        db.session.add(CategoryPlace(category_id=self.cat.id, label="Sydney, NSW",
                                     source="manual"))
        db.session.commit()
        self.fake = FakeNominatim({"Port Macquarie": [PORT_MAC]})

    def apply(self):
        geo.geocode_pending(50, fetch=self.fake, sleep=lambda s: None)
        return geo.apply_place_distances()

    def test_far_learned_place_is_disabled_near_and_unknown_are_not(self):
        stats = self.apply()
        mac = self.place(self.cat, "Port Macquarie, NSW")
        self.assertFalse(mac.enabled)
        self.assertTrue(mac.auto_disabled)
        self.assertGreater(mac.distance_km, 400)
        ips = self.place(self.cat, "Ipswich, QLD")
        self.assertTrue(ips.enabled)
        self.assertLess(ips.distance_km, 60)
        unk = self.place(self.cat, "Unknown, QLD")
        self.assertTrue(unk.enabled)
        self.assertIsNone(unk.distance_km)
        self.assertEqual(stats["disabled_by_category"], {"Fixer": 1})
        self.assertEqual(stats["no_coords"], 1)

    def test_manual_places_are_measured_but_never_touched(self):
        self.apply()
        syd = self.place(self.cat, "Sydney, NSW")
        self.assertTrue(syd.enabled)
        self.assertFalse(syd.auto_disabled)
        self.assertGreater(syd.distance_km, 600)

    def test_slack_is_configurable(self):
        # Ipswich is ~35 km out; a slack that puts the cutoff under that disables it.
        with mock.patch.dict(os.environ, {"FB_PLACE_RADIUS_SLACK": "0.3"}):
            self.apply()
        self.assertFalse(self.place(self.cat, "Ipswich, QLD").enabled)

    def test_user_override_sticks(self):
        self.apply()
        mac = self.place(self.cat, "Port Macquarie, NSW")
        mac.enabled, mac.auto_disabled, mac.user_override = True, False, True
        db.session.commit()
        self.apply()
        self.assertTrue(self.place(self.cat, "Port Macquarie, NSW").enabled)

    def test_a_place_the_user_disabled_themselves_is_left_alone(self):
        ips = self.place(self.cat, "Ipswich, QLD")
        ips.enabled = False
        db.session.commit()
        self.apply()
        ips = self.place(self.cat, "Ipswich, QLD")
        self.assertFalse(ips.enabled)
        self.assertFalse(ips.auto_disabled)

    def test_the_matcher_gate_drops_disabled_places(self):
        self.assertIn("port macquarie, nsw", self.cat.allowed_place_keys)
        self.apply()
        db.session.refresh(self.cat)
        self.assertNotIn("port macquarie, nsw", self.cat.allowed_place_keys)
        self.assertIn("ipswich, qld", self.cat.allowed_place_keys)

    def test_toggle_route_records_the_override(self):
        self.apply()
        mac = self.place(self.cat, "Port Macquarie, NSW")
        client = self.app.test_client()
        r = client.post(f"/facebook/categories/places/{mac.id}/toggle")
        self.assertIn(r.status_code, (200, 302))
        db.session.expire_all()
        mac = self.place(self.cat, "Port Macquarie, NSW")
        self.assertTrue(mac.enabled and mac.user_override and not mac.auto_disabled)
        self.apply()
        self.assertTrue(self.place(self.cat, "Port Macquarie, NSW").enabled)


class HomePlacesRadius(GeoCase):
    def test_far_places_with_coordinates_are_excluded_unknown_kept(self):
        local_category("Fixer", "Brisbane", ["Brisbane, QLD", "Rockhampton, QLD",
                                              "Mystery, QLD", "Ipswich, QLD"])
        now = utcnow()
        for label, lat, lng in (("Brisbane, QLD", -27.47, 153.03),
                                ("Rockhampton, QLD", -23.38, 150.51),
                                ("Ipswich, QLD", -27.61, 152.76)):
            db.session.add(PlaceCoord(place_key=place_key(label), label=label,
                                      lat=lat, lng=lng, status="ok", looked_up_at=now))
        db.session.commit()
        self.assertEqual(pricing.home_places(),
                         {"brisbane, qld", "ipswich, qld", "mystery, qld"})

    def test_static_fallback_survives_when_everything_is_filtered_out(self):
        local_category("Fixer", "Brisbane", ["Rockhampton, QLD"])
        db.session.add(PlaceCoord(place_key="rockhampton, qld", label="Rockhampton, QLD",
                                  lat=-23.38, lng=150.51, status="ok"))
        db.session.commit()
        self.assertEqual(pricing.home_places(), pricing.default_home_places())


class RunnerStep(GeoCase):
    def test_step_swallows_a_dead_network(self):
        local_category("Fixer", "Brisbane", ["Port Macquarie, NSW"])
        with mock.patch.object(geo, "nominatim_fetch",
                               side_effect=geo.GeocoderUnavailable("down")), \
                mock.patch.object(geo.time, "sleep"):
            out = geo.main(10)
        self.assertNotIn("error", out)

    def test_step_swallows_unexpected_exceptions(self):
        with mock.patch.object(geo, "geocode_pending", side_effect=RuntimeError("boom")):
            out = geo.main(10)
        self.assertIn("error", out)

    def test_step_is_in_all_between_search_and_match(self):
        steps = runner.JOBS["all"]
        self.assertLess(steps.index("search"), steps.index("geocode_places"))
        self.assertLess(steps.index("geocode_places"), steps.index("match"))
        self.assertEqual(runner.JOBS["geocode-places"], ["geocode_places"])

    def test_a_failing_step_does_not_fail_the_run(self):
        lock = os.path.join(self.tmp, "scrape.lock")
        with mock.patch.object(runner, "LOCK_PATH", lock), \
                mock.patch.object(runner, "STATUS_PATH", os.path.join(self.tmp, "s.json")), \
                mock.patch.object(geo, "geocode_pending", side_effect=OSError("no network")):
            result = runner.run_job("geocode-places", source="test")
        self.assertTrue(result["success"])


if __name__ == "__main__":
    unittest.main()
