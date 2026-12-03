"""Brisbane-first pricing: tiers, blending, the regional factor, the home area.

No network; database tests use a throwaway SQLite file. Run from apps/ with

    python -m unittest discover -s facebook_scraper/tests -t .
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from facebook_scraper import pricing
from facebook_scraper.db_instance import db
from facebook_scraper.models import CategoryPlace, SearchCategory, SearchLocation
from facebook_scraper.scrapers import search as fb_search
from facebook_scraper.tests.test_fixer_categories import make_app
from facebook_scraper.tests.test_pricing import car, pool, scrape_lock

HOME = frozenset({"brisbane, qld", "ipswich, qld"})
NO_ADJUST = {"factor": 1.0, "raw": None, "groups": 0, "used": False, "bounds": [0.85, 1.15],
             "reason": "test"}


def region_pool(home=(), qld=(), nsw=(), **kw):
    """Comparables in the home area, the rest of QLD and interstate, with
    distinct ids."""
    return (pool(home, place="brisbane, qld", prefix="h", **kw)
            + pool(qld, place="toowoomba, qld", prefix="q", **kw)
            + pool(nsw, state="NSW", place="sydney, nsw", prefix="n", **kw))


class HomeArea(unittest.TestCase):
    def est(self, comps, regional=NO_ADJUST, **kw):
        return pricing.estimate_from_comps(comps, "honda", "jazz", 2009, home=HOME,
                                           regional=regional, **kw)[0]

    def test_six_home_comparables_are_used_alone(self):
        comps = region_pool(home=[7000, 7100, 7200, 7300, 7400, 7500],
                            qld=[5000] * 5, nsw=[4000] * 9)
        out = self.est(comps)
        self.assertTrue(out["home_only"])
        self.assertEqual((out["n"], out["median"]), (6, 7250))
        self.assertTrue(out["scope"].startswith("Brisbane 6 (home area only"))
        self.assertEqual(out["tiers"]["home"], 6)
        self.assertTrue(all(i.startswith("h") for i in out["comparable_ids"]))
        self.assertEqual(out["confidence"], "medium")      # 6-7 at home: not "high"
        # The national figure ignores the home area entirely.
        self.assertEqual(out["national"]["n"], 20)
        self.assertLessEqual(out["national"]["median"], 5000)

    def test_five_home_comparables_blend_with_the_rest(self):
        comps = region_pool(home=[7000] * 5, qld=[6000] * 4, nsw=[5000] * 6)
        out = self.est(comps)
        self.assertFalse(out["home_only"])
        self.assertEqual(out["n"], 15)
        self.assertEqual(out["tiers"], {"home": 5, "state": 4, "interstate": 6})
        self.assertIn("Brisbane 5 + QLD 4 + interstate 6", out["scope"])
        # Weighted: pulled below the home median, above the interstate one.
        self.assertGreater(out["median"], 5000)
        self.assertLess(out["median"], 7000)
        self.assertEqual(out["home"]["median"], out["median"])
        self.assertGreater(out["median"], out["national"]["median"])

    def test_weights_are_home_over_state_over_interstate(self):
        # Equal counts of three price levels: the middle weight sets the median;
        # give home five cars and its price takes over.
        even = self.est(region_pool(home=[7000] * 3, qld=[6000] * 3, nsw=[5000] * 3))
        self.assertGreater(even["median"], 6000)           # home weighs most...
        self.assertLess(even["median"], 7000)              # ...but doesn't take over
        self.assertGreater(even["median"], even["national"]["median"])
        heavy = self.est(region_pool(home=[7000] * 5, qld=[6000] * 1, nsw=[5000] * 3))
        self.assertGreater(heavy["median"], even["median"])
        self.assertEqual(heavy["median"], 7000)

    def test_regional_factor_restates_elsewhere_prices_at_home_level(self):
        comps = region_pool(qld=[6000] * 4, nsw=[6000] * 6)
        plain = self.est(comps)
        cheap = self.est(comps, regional={**NO_ADJUST, "factor": 0.9, "used": True})
        self.assertEqual(plain["median"], 6000)
        self.assertEqual(cheap["median"], 5400)
        self.assertIn("x0.90", cheap["scope"])
        self.assertEqual(cheap["national"]["median"], 6000)       # national stays unadjusted

    def test_both_prices_and_the_tier_detail_are_reported(self):
        out = self.est(region_pool(home=[8000] * 3, qld=[6000] * 3, nsw=[5000] * 3))
        for key in ("home", "national", "tiers", "regional_factor", "scope"):
            self.assertIn(key, out)
        self.assertEqual(set(out["home"]) - {"label", "home_only"}, set(out["national"]))
        self.assertEqual(out["home"]["label"], "Brisbane")

    def test_too_few_comparables_still_says_no(self):
        out = self.est(region_pool(home=[7000, 7100], nsw=[5000]))
        self.assertEqual(out["confidence"], "none")
        self.assertIsNone(out["median"])
        self.assertEqual(out["tiers"]["home"], 2)

    def test_year_window_widens_before_giving_up_on_home(self):
        comps = region_pool(home=[7000] * 6, years=[2009, 2010, 2011, 2007, 2012, 2008])
        out = self.est(comps)
        self.assertTrue(out["home_only"])
        self.assertEqual(out["year_window"], 3)

    def test_outliers_are_trimmed_after_adjustment(self):
        comps = region_pool(home=[7000] * 5, nsw=[7000] * 3 + [30000])
        out = self.est(comps)
        self.assertNotIn("n3", out["comparable_ids"])
        self.assertIn("outlier", out["method"])

    def test_comparables_returned_for_the_sold_proxy_carry_real_prices(self):
        comps = region_pool(qld=[6000] * 4, nsw=[6000] * 5)
        _, used, _ = pricing.estimate_from_comps(
            comps, "honda", "jazz", 2009, home=HOME,
            regional={**NO_ADJUST, "factor": 0.9, "used": True})
        self.assertEqual({c.price for c in used}, {6000.0})


class WeightedQuantiles(unittest.TestCase):
    def test_equal_weights_are_the_inclusive_quartiles(self):
        for values in ([5, 1, 9, 3, 7, 11, 2, 8], [10, 20, 30, 40], [1, 2, 3, 4, 5, 6, 7, 8, 9]):
            got = pricing.weighted_quantiles(values, [2.0] * len(values))
            self.assertEqual([round(x, 9) for x in got],
                             [round(x, 9) for x in pricing.quartiles(values)])

    def test_weight_moves_the_median(self):
        self.assertLess(pricing.weighted_quantiles([1, 2, 3], [5, 1, 1])[1], 2)
        self.assertGreater(pricing.weighted_quantiles([1, 2, 3], [1, 1, 5])[1], 2)

    def test_single_value(self):
        self.assertEqual(pricing.weighted_quantiles([5], [0.4]), (5, 5, 5))


class RegionalFactor(unittest.TestCase):
    def groups(self, ratio, n_groups=4, side=3):
        """n_groups different models, each with `side` cars at home priced
        `ratio` times the `side` cars elsewhere."""
        comps = []
        for g in range(n_groups):
            tokens = (f"model{g}",)
            comps += pool([10000 * ratio] * side, tokens=tokens, place="brisbane, qld",
                          prefix=f"h{g}-")
            comps += pool([10000] * side, tokens=tokens, state="NSW", place="sydney, nsw",
                          prefix=f"e{g}-")
        return comps

    def test_measured_as_the_median_of_group_ratios(self):
        out = pricing.compute_regional_factor(self.groups(0.94), HOME)
        self.assertTrue(out["used"])
        self.assertEqual((out["groups"], out["factor"]), (4, 0.94))

    def test_clamped_to_the_bounds(self):
        low = pricing.compute_regional_factor(self.groups(0.5), HOME)
        high = pricing.compute_regional_factor(self.groups(1.6), HOME)
        self.assertEqual((low["factor"], low["raw"]), (0.85, 0.5))
        self.assertEqual(high["factor"], 1.15)

    def test_falls_back_to_one_without_enough_data(self):
        for out in (pricing.compute_regional_factor(self.groups(0.9, n_groups=2), HOME),
                    pricing.compute_regional_factor(self.groups(0.9, side=2), HOME),
                    pricing.compute_regional_factor([], HOME),
                    pricing.compute_regional_factor(self.groups(0.9), frozenset())):
            self.assertEqual(out["factor"], 1.0)
            self.assertFalse(out["used"])
            self.assertTrue(out["reason"])

    def test_the_median_ignores_one_odd_group(self):
        comps = self.groups(0.92, n_groups=4)
        comps += pool([30000] * 3, tokens=("odd",), place="brisbane, qld", prefix="oh")
        comps += pool([10000] * 3, tokens=("odd",), state="VIC", place="x, vic", prefix="oe")
        self.assertEqual(pricing.compute_regional_factor(comps, HOME)["factor"], 0.92)

    def test_cached_for_an_unchanged_pool_and_recomputed_for_a_changed_one(self):
        pricing.reset_caches()
        comps = self.groups(0.9)
        first = pricing.regional_factor(comps, HOME)
        with mock.patch.object(pricing, "compute_regional_factor",
                               return_value={"factor": 1.0}) as compute:
            self.assertEqual(pricing.regional_factor(comps, HOME), first)
            compute.assert_not_called()
            pricing.regional_factor(comps[:-1], HOME)
            compute.assert_called_once()
        pricing.reset_caches()


def local_category(name, anchor_name, places, *, enabled=True):
    anchor = SearchLocation.query.filter_by(name=anchor_name).first()
    if anchor is None:
        anchor = SearchLocation(name=anchor_name, latitude=-27.47, longitude=153.0, radius_km=500)
        db.session.add(anchor)
        db.session.flush()
    cat = SearchCategory(name=name, location_id=anchor.id, radius_km=75)
    db.session.add(cat)
    db.session.flush()
    for label in places:
        db.session.add(CategoryPlace(category_id=cat.id, label=label, enabled=enabled))
    db.session.commit()
    return cat


class HomeAreaDatabase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()
        pricing.reset_caches()
        pricing.reset_search_counter()

    def tearDown(self):
        pricing.reset_caches()
        pricing.reset_search_counter()
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_home_places_are_the_union_over_brisbane_anchored_categories(self):
        local_category("Fixer Cars", "Brisbane", ["Brisbane, QLD", "Ipswich, QLD", "Sydney, NSW"])
        local_category("MX-5 Parts", "Brisbane", ["brisbane,qld", "Gold Coast, QLD"])
        local_category("Perth Cars", "Perth", ["Perth, WA", "Toowoomba, QLD"])
        local_category("Disabled place", "Brisbane", ["Cairns, QLD"], enabled=False)
        # Another state's label is not Brisbane-area however it was learned; a
        # disabled place is not either; another anchor's categories are ignored.
        self.assertEqual(pricing.home_places(),
                         {"brisbane, qld", "ipswich, qld", "gold coast, qld"})

    def test_falls_back_to_a_static_set_when_nothing_has_been_learned(self):
        places = pricing.home_places()
        self.assertIn("brisbane, qld", places)
        self.assertIn("ipswich, qld", places)
        self.assertNotIn("cairns, qld", places)

    def test_estimate_resale_prices_brisbane_from_brisbane_labelled_cars(self):
        local_category("Fixer Cars", "Brisbane", ["Brisbane, QLD"])
        db.session.add_all(
            [car(f"b{i}", price=7000 + 50 * i, location_text="Brisbane, QLD") for i in range(6)]
            + [car(f"t{i}", price=5000, location_text="Toowoomba, QLD") for i in range(5)]
            + [car(f"s{i}", price=4000, state="NSW", location_text="Sydney, NSW")
               for i in range(5)])
        db.session.commit()
        out = pricing.estimate_resale("honda", "jazz", 2009)
        self.assertTrue(out["home_only"])
        self.assertEqual((out["n"], out["median"]), (6, 7125))
        self.assertEqual(out["tiers"], {"home": 6, "state": 5, "interstate": 5})
        self.assertEqual(out["home"]["median"], 7125)
        self.assertLess(out["national"]["median"], 6000)
        self.assertIn("regional_factor", out)

    def test_estimate_resale_blends_when_brisbane_is_thin(self):
        db.session.add_all(
            [car(f"b{i}", price=7000, location_text="Brisbane, QLD") for i in range(2)]
            + [car(f"t{i}", price=6000, location_text="Toowoomba, QLD") for i in range(3)]
            + [car(f"s{i}", price=5000, state="NSW", location_text="Sydney, NSW")
               for i in range(4)])
        db.session.commit()
        out = pricing.estimate_resale("honda", "jazz", 2009)
        self.assertFalse(out["home_only"])
        self.assertIn("Brisbane 2 + QLD 3 + interstate 4", out["method"])
        self.assertEqual(out["regional_factor"]["factor"], 1.0)     # too little to measure
        self.assertGreater(out["median"], 5800)    # weighted toward Brisbane's 7000
        self.assertLess(out["median"], 7000)

    def test_ensure_comps_still_searches_when_only_interstate_data_is_plentiful(self):
        db.session.add(SearchLocation(name="Brisbane", latitude=-27.47, longitude=153.02,
                                      radius_km=500))
        db.session.add_all([car(f"s{i}", price=5000 + 50 * i, state="NSW",
                                location_text="Sydney, NSW") for i in range(12)])
        db.session.commit()
        with scrape_lock(self.tmp), mock.patch.object(
                fb_search, "_scan_term", return_value=(24, 20)) as scan:
            out = pricing.ensure_comps("Honda", "Jazz", 2009)
        self.assertTrue(out["searched"], out)
        self.assertEqual(out["n_before"], 0)
        self.assertEqual([c.kwargs.get("sold", False) for c in scan.call_args_list],
                         [False, True])                       # for sale, then sold

    def test_ensure_comps_is_satisfied_by_six_at_home(self):
        local_category("Fixer Cars", "Brisbane", ["Brisbane, QLD"])
        db.session.add_all([car(f"b{i}", price=7000, location_text="Brisbane, QLD")
                            for i in range(6)])
        db.session.commit()
        with scrape_lock(self.tmp), mock.patch.object(fb_search, "_scan_term") as scan:
            out = pricing.ensure_comps("Honda", "Jazz", 2009)
        self.assertEqual((out["searched"], out["reason"]), (False, "enough"))
        scan.assert_not_called()


if __name__ == "__main__":
    unittest.main()
