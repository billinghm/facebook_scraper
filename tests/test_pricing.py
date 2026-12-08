"""Resale-price estimation: the validity rules, normalisation, the estimate,
comparables on demand, and snapshots.

No network and no real database: every test builds a throwaway SQLite file, and
the Facebook search is a mock. Run from apps/ with

    python -m unittest discover -s facebook_scraper/tests -t .
"""
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from filelock import FileLock

from facebook_scraper import pricing, runner
from facebook_scraper.db_instance import db
from facebook_scraper.models import (VEHICLE_CATEGORY_ID, CategoryPlace, CompSearch, Listing,
                                     PriceHistory, PriceSnapshot, SearchCategory,
                                     SearchLocation, utcnow)
from facebook_scraper.scrapers import search as fb_search
from facebook_scraper.tests.test_fixer_categories import make_app

NOW = utcnow()


def car(fb_id="1", title="2009 Honda Jazz", price=6000, year=2009, km=None, state="QLD",
        seller=None, **extra):
    """A valid, recent, clean listing unless told otherwise. Not added to a
    session: the rules and the pool take plain Listing objects."""
    fields = dict(
        fb_id=str(fb_id), title=title, price_amount=price, year=year, odometer_km=km,
        location_state=state, fb_category_id=VEHICLE_CATEGORY_ID, is_part=False,
        price_is_placeholder=False, is_active=True, is_sold=False,
        seller_id=seller or f"seller-{fb_id}", last_seen_at=NOW, description=None)
    fields.update(extra)
    return Listing(**fields)


class Rules(unittest.TestCase):
    """Each validity rule on its own. A rule returns True to REJECT."""

    def test_a_clean_car_passes_every_rule(self):
        self.assertIsNone(pricing.rejection_reason(car(), NOW))

    def test_not_vehicle(self):
        self.assertTrue(pricing.rule_not_vehicle(car(fb_category_id="895487550471874")))
        self.assertTrue(pricing.rule_not_vehicle(car(fb_category_id=None)))
        self.assertFalse(pricing.rule_not_vehicle(car()))

    def test_part(self):
        self.assertTrue(pricing.rule_part(car(is_part=True)))
        self.assertFalse(pricing.rule_part(car()))

    def test_missing_price(self):
        self.assertTrue(pricing.rule_missing_price(car(price=None)))
        self.assertFalse(pricing.rule_missing_price(car(price=4000)))

    def test_placeholder_prices(self):
        for price in (0, 1, 12, 123, 1234, 12345, 123456, 99999, 999999, 111111,
                      500, 300, 2345, 34567, 77777, 4444):
            self.assertTrue(pricing.rule_placeholder_price(car(price=price)), price)
        for price in (501, 1500, 4990, 6000, 12500, 25990):
            self.assertFalse(pricing.rule_placeholder_price(car(price=price)), price)

    def test_placeholder_flag_alone_rejects(self):
        self.assertTrue(pricing.rule_placeholder_price(car(price=5400, price_is_placeholder=True)))

    def test_typed_placeholder_none_is_not_a_placeholder(self):
        self.assertFalse(pricing.is_typed_placeholder_price(None))

    def test_wanted_and_swap(self):
        for text in ("WANTED Honda Jazz", "wtb jazz", "Swap for a ute", "want to buy a jazz"):
            self.assertTrue(pricing.rule_wanted_or_swap(car(title=text)), text)
        self.assertFalse(pricing.rule_wanted_or_swap(car()))

    def test_no_swaps_is_not_a_swap_ad(self):
        self.assertFalse(pricing.rule_wanted_or_swap(car(description="Price firm. No swaps.")))
        self.assertFalse(pricing.rule_wanted_or_swap(car(description="not interested in swaps")))

    def test_price_tricks(self):
        for text in ("$80 per week", "$80/week", "from $5,990", "POA", "weekly repayments",
                     "$500 deposit secures", "finance available", "drive away price",
                     "plus on roads", "negotiable from $4000", "only $90 p/w"):
            self.assertTrue(pricing.rule_price_trick(car(description=text)), text)
        self.assertFalse(pricing.rule_price_trick(car()))

    def test_power_windows_are_not_a_weekly_price(self):
        self.assertFalse(pricing.rule_price_trick(car(description="A/C, p/w, c/l, cruise")))

    def test_damage_phrases(self):
        phrases = [
            "not running", "non runner", "non-runner", "wont start", "won't start",
            "doesn't start", "needs work", "needs repair", "project car", "spares or repairs",
            "wrecking", "parts only", "for parts", "write off", "written off", "wovi",
            "WOVR", "hail damage", "had an accident", "damaged", "blown motor",
            "head gasket", "no rego", "unregistered", "sold as is", "as is where is",
            "mechanic special", "mechanics special"]
        for phrase in phrases:
            self.assertTrue(pricing.rule_damaged(car(description=f"2009 car, {phrase}.")), phrase)
        self.assertTrue(pricing.rule_damaged(car(title="2009 Honda Jazz NON RUNNER")))
        self.assertFalse(pricing.rule_damaged(car(description="Runs and drives well, new tyres")))

    def test_denied_damage_is_not_damage(self):
        for text in ("accident free", "never been in an accident", "no accidents",
                     "no damage", "undamaged", "not damaged", "damage free"):
            self.assertFalse(pricing.rule_damaged(car(description=text)), text)

    def test_projector_and_damascus_do_not_trip_it(self):
        self.assertFalse(pricing.rule_damaged(car(description="has a projector headlight")))

    def test_odometer_range(self):
        self.assertTrue(pricing.rule_odometer_range(car(km=999)))
        self.assertTrue(pricing.rule_odometer_range(car(km=600_001)))
        self.assertTrue(pricing.rule_odometer_range(car(km=0)))
        self.assertFalse(pricing.rule_odometer_range(car(km=1_000)))
        self.assertFalse(pricing.rule_odometer_range(car(km=600_000)))
        self.assertFalse(pricing.rule_odometer_range(car(km=None)))      # unknown is not rejected

    def test_odometer_read_from_the_raw_subtitle_when_not_stored(self):
        raw = '{"custom_sub_titles_with_rendering_flags":[{"subtitle":"215K km"}]}'
        self.assertEqual(pricing.listing_odometer(car(raw_search_json=raw)), 215_000)
        self.assertEqual(pricing.listing_odometer(car(km=90_000, raw_search_json=raw)), 90_000)
        self.assertTrue(pricing.rule_odometer_range(car(
            raw_search_json='{"custom_sub_titles_with_rendering_flags":[{"subtitle":"700K km"}]}')))

    def test_parse_odometer_forms(self):
        for text, expected in (("128,000 km", 128_000), ("215K km", 215_000),
                               ("98.5k kms", 98_500), ("85000kms", 85_000), ("no km here", None)):
            self.assertEqual(pricing.parse_odometer(text), expected, text)

    def test_unknown_year_make_or_model(self):
        self.assertTrue(pricing.rule_unknown_identity(car(year=None)))
        self.assertTrue(pricing.rule_unknown_identity(car(title="2009 Viscount Aerolite caravan")))
        self.assertTrue(pricing.rule_unknown_identity(car(title="2009 Honda")))
        self.assertFalse(pricing.rule_unknown_identity(car()))

    def test_stale(self):
        old = car(last_seen_at=NOW - timedelta(days=181))
        self.assertTrue(pricing.rule_stale(old, NOW, 180))
        self.assertFalse(pricing.rule_stale(car(last_seen_at=NOW - timedelta(days=179)), NOW, 180))
        self.assertTrue(pricing.rule_stale(car(last_seen_at=None), NOW, 180))
        self.assertEqual(pricing.rejection_reason(old, NOW), "stale")

    def test_rejection_reason_names_the_first_rule(self):
        self.assertEqual(pricing.rejection_reason(car(is_part=True, price=5), NOW), "is_part")
        self.assertEqual(pricing.rejection_reason(car(price=5), NOW), "placeholder_price")

    def test_dedupe_keeps_the_most_recent_of_same_seller_title_and_price(self):
        older = car("a", seller="s1", last_seen_at=NOW - timedelta(days=9))
        newer = car("b", seller="s1", last_seen_at=NOW - timedelta(days=1))
        other_price = car("c", seller="s1", price=5500)
        other_seller = car("d", seller="s2")
        kept = {c.fb_id for c in pricing.dedupe_listings([older, newer, other_price, other_seller])}
        self.assertEqual(kept, {"b", "c", "d"})

    def test_dedupe_does_not_merge_listings_with_no_seller(self):
        a, b = car("a", seller="x"), car("b", seller="x")
        a.seller_id = b.seller_id = None
        a.seller_name = b.seller_name = None
        self.assertEqual(len(pricing.dedupe_listings([a, b])), 2)


class Normalisation(unittest.TestCase):
    def test_make(self):
        self.assertEqual(pricing.norm_make("Honda"), "honda")
        self.assertEqual(pricing.norm_make("Mercedes-Benz"), "mercedesbenz")
        self.assertEqual(pricing.norm_make("Merc"), "mercedesbenz")
        self.assertEqual(pricing.norm_make("VW"), "volkswagen")
        self.assertEqual(pricing.norm_make("Land Rover"), "landrover")
        self.assertIsNone(pricing.norm_make(""))
        self.assertIsNone(pricing.norm_make(None))

    def test_model_strips_the_make_and_punctuation(self):
        for raw in ("Mazda3", "mazda 3", "3", "Mazda 3"):
            self.assertEqual(pricing.norm_model(raw, "Mazda"), "3", raw)
        for raw in ("Mazda2", "mazda2", "Mazda Mazda2", "MAZDA 2"):
            self.assertEqual(pricing.norm_model(raw, "mazda"), "2", raw)
        for raw in ("MX-5", "mx5", "MX 5", "Mx-5"):
            self.assertEqual(pricing.norm_model(raw, "Mazda"), "mx5", raw)
        self.assertEqual(pricing.norm_model("Santa Fe", "Hyundai"), "santafe")

    def test_a_make_prefix_is_only_stripped_before_a_digit(self):
        self.assertEqual(pricing.norm_model("Minibus", "Mini"), "minibus")
        self.assertEqual(pricing.norm_model("Audio", "Audi"), "audio")

    def test_title_identity(self):
        cases = {
            "2009 Honda Jazz": ("honda", ["jazz"]),
            "2011 Mazda Mazda2": ("mazda", ["2"]),
            "2012 Mazda3 Neo": ("mazda", ["3", "neo"]),
            "2012 MAZDA CX5 ,12 MONTHS REGO": ("mazda", ["cx5", "12", "months", "rego"]),
            "2017 Mazda MX5 ND RF": ("mazda", ["mx5", "nd", "rf"]),
            "2001 Nissan Nissan Stagea": ("nissan", ["stagea"]),
            "2015 Land Rover Discovery": ("landrover", ["discovery"]),
            "2012 Mercedes Benz C200": ("mercedesbenz", ["c200"]),
            "Honda Jazz 2009": ("honda", ["jazz", "2009"]),
        }
        for title, expected in cases.items():
            make, toks = pricing.parse_title_identity(title)
            self.assertEqual((make, toks[:len(expected[1])]), expected, title)

    def test_title_with_unknown_make_is_unidentified(self):
        self.assertEqual(pricing.parse_title_identity("2015 Locost ICV clubman"), (None, []))

    def test_attributes_win_over_the_title(self):
        item = car(title="2009 Jazz hatch", make="Honda", model="Jazz")
        self.assertEqual(pricing.listing_identity(item), ("honda", ["jazz"]))

    def test_model_matching_is_token_level(self):
        self.assertTrue(pricing.model_matches(["mx", "5", "nd"], "mx5"))
        self.assertTrue(pricing.model_matches(["mx5"], "mx5"))
        self.assertTrue(pricing.model_matches(["3", "neo"], "3"))
        self.assertFalse(pricing.model_matches(["323", "astina"], "3"))
        self.assertTrue(pricing.model_matches(["jazz", "vti"], "jazz"))
        self.assertTrue(pricing.model_matches(["santa", "fe"], "santafe"))
        self.assertFalse(pricing.model_matches(["corolla", "cross"], "corolla"))
        self.assertFalse(pricing.model_matches(["civic"], "jazz"))

    def test_canonical_model_key(self):
        self.assertEqual(pricing.canonical_model_key(["corolla", "ascent"]), "corolla")
        self.assertEqual(pricing.canonical_model_key(["mx", "5"]), "mx5")
        self.assertEqual(pricing.canonical_model_key(["3", "series"]), "3series")
        self.assertEqual(pricing.canonical_model_key(["santa", "fe", "elite"]), "santafe")
        self.assertEqual(pricing.canonical_model_key(["3", "neo"]), "3")
        self.assertIsNone(pricing.canonical_model_key([]))


class Statistics(unittest.TestCase):
    def test_quartiles_inclusive(self):
        self.assertEqual(pricing.quartiles([1, 2, 3, 4, 5]), (2, 3, 4))
        self.assertEqual(pricing.quartiles([7]), (7, 7, 7))

    def test_tukey_fences(self):
        values = [10, 11, 12, 13, 14, 15, 16, 17]
        lo, hi = pricing.tukey_fences(values)
        q1, _, q3 = pricing.quartiles(values)
        self.assertAlmostEqual(lo, q1 - 1.5 * (q3 - q1))
        self.assertAlmostEqual(hi, q3 + 1.5 * (q3 - q1))
        self.assertIsNone(pricing.tukey_fences([1, 2, 3]))      # too few to call anything an outlier

    def test_outlier_removal_drops_only_the_extremes(self):
        comps = [pricing.Comp(str(i), p, 2009, None, "QLD", NOW, "honda", ("jazz",), True, False)
                 for i, p in enumerate([5000, 5200, 5400, 5600, 5800, 6000, 6200, 20000, 900])]
        kept, fences = pricing.remove_outliers(comps)
        self.assertEqual(sorted(c.price for c in kept), [5000, 5200, 5400, 5600, 5800, 6000, 6200])
        self.assertIsNotNone(fences)

    def test_theil_sen_recovers_a_slope_despite_a_bad_point(self):
        points = [(km, 10000 - 0.04 * km) for km in range(50_000, 250_001, 20_000)]
        points.append((60_000, 500.0))             # one car priced wrongly
        self.assertAlmostEqual(pricing.theil_sen_slope(points), -0.04, places=2)


def pool(prices, *, year=2009, state="QLD", make="honda", tokens=("jazz",), kms=None,
         place="", prefix="c", **kw):
    kms = kms or [None] * len(prices)
    return [pricing.Comp(f"{prefix}{i}", float(p), kw.get("years", [year] * len(prices))[i], kms[i],
                         state, NOW, make, tuple(tokens), True, False, False, place)
            for i, p in enumerate(prices)]


class Estimate(unittest.TestCase):
    def est(self, comps, year=2009, **kw):
        return pricing.estimate_from_comps(comps, "honda", "jazz", year, **kw)[0]

    def test_confidence_high_with_eight_comparables_in_the_narrow_window(self):
        out = self.est(pool([5000 + 100 * i for i in range(8)]))
        self.assertEqual((out["n"], out["confidence"], out["year_window"]), (8, "high", 1))
        self.assertEqual(out["median"], 5350)

    def test_confidence_low_between_four_and_seven(self):
        for n in (4, 7):
            out = self.est(pool([5000 + 100 * i for i in range(n)]))
            self.assertEqual((out["n"], out["confidence"]), (n, "low"))
            self.assertIsNotNone(out["median"])

    def test_confidence_none_below_four_and_no_prices(self):
        out = self.est(pool([5000, 5100, 5200]))
        self.assertEqual(out["confidence"], "none")
        for key in ("median", "p25", "p75", "est_sold_median"):
            self.assertIsNone(out[key])
        self.assertEqual(out["n"], 3)

    def test_window_widens_until_there_are_eight(self):
        years = [2009] * 3 + [2010] * 2 + [2011] * 2 + [2007] * 2 + [2012] * 3 + [2015] * 4
        prices = [5000 + 50 * i for i in range(len(years))]
        out = self.est(pool(prices, years=years))
        # +/-1: 5 cars. +/-2: 9 cars. Stops at 2.
        self.assertEqual(out["year_window"], 2)
        self.assertEqual(out["n"], 9)
        self.assertEqual(out["confidence"], "medium")
        self.assertIn("widened", out["method"])

    def test_window_stops_at_three_and_reports_it(self):
        years = [2009, 2009, 2010, 2012, 2006]
        out = self.est(pool([5000, 5100, 5200, 5300, 5400], years=years))
        self.assertEqual(out["year_window"], 3)
        self.assertEqual(out["confidence"], "low")
        self.assertEqual(out["n"], 5)

    def test_cars_outside_the_widest_window_are_ignored(self):
        out = self.est(pool([5000] * 6, years=[2005] * 6))
        self.assertEqual((out["n"], out["confidence"]), (0, "none"))

    def test_outliers_are_removed_before_the_median(self):
        prices = [5000, 5100, 5200, 5300, 5400, 5500, 5600, 5700, 30000, 100]
        out = self.est(pool(prices))
        self.assertEqual(out["n"], 8)
        self.assertEqual(out["median"], 5350)
        self.assertIn("2 outlier", out["method"])
        self.assertEqual(out["p25"], 5175)
        self.assertEqual(out["p75"], 5525)

    def test_est_sold_applies_the_negotiation_discount(self):
        out = self.est(pool([6000] * 8), discount=0.10)
        self.assertEqual(out["est_sold_median"], 5400)
        with mock.patch.object(pricing, "NEGOTIATION_DISCOUNT", 0.07):
            self.assertEqual(self.est(pool([6000] * 8))["est_sold_median"], 5580)
        self.assertIn("assumed", out["method"])

    def test_requested_state_outweighs_interstate(self):
        # No home area is known here, so the state is the primary region: its
        # cars weigh 0.6 against 0.35 and the median stays with them.
        comps = pool([6000] * 5, state="QLD") + pool([9000] * 6, state="NSW", prefix="n")
        out = self.est(comps)
        self.assertEqual((out["n"], out["median"]), (11, 6000))
        self.assertEqual(out["tiers"], {"home": 0, "state": 5, "interstate": 6})
        self.assertTrue(out["method"].startswith("QLD 5 + interstate 6"))

    def test_a_national_request_counts_every_car_equally(self):
        comps = pool([6000] * 3, state="QLD") + pool([8000] * 6, state="NSW", prefix="n")
        out = self.est(comps, state="AU")
        self.assertEqual((out["n"], out["median"]), (9, 8000))
        self.assertTrue(out["scope"].startswith("national"))

    def test_exclude_fb_id_removes_the_listing_from_its_own_comparables(self):
        comps = pool([6000, 6100, 6200, 6300])
        self.assertEqual(self.est(comps)["n"], 4)
        out = self.est(comps, exclude_fb_id="c0")
        self.assertEqual(out["n"], 3)
        self.assertEqual(out["confidence"], "none")
        self.assertNotIn("c0", out["comparable_ids"])

    def test_only_the_asked_for_model_is_used(self):
        comps = pool([6000] * 8) + pool([20000] * 8, tokens=("civic",)) + pool(
            [3000] * 8, make="toyota")
        out = self.est(comps)
        self.assertEqual((out["n"], out["median"]), (8, 6000))

    def test_km_adjustment_moves_a_high_km_comparable_up_for_a_low_km_car(self):
        kms = [60_000 + 10_000 * i for i in range(10)]
        prices = [20000 - 0.04 * km for km in kms]
        comps = pool(prices, kms=kms)
        low = self.est(comps, odometer_km=60_000)
        high = self.est(comps, odometer_km=150_000)
        plain = self.est(comps)
        self.assertTrue(low["km_adjusted"])
        self.assertGreater(low["median"], plain["median"])
        self.assertLess(high["median"], plain["median"])
        self.assertAlmostEqual(low["median"], 20000 - 0.04 * 60_000, delta=1)
        self.assertAlmostEqual(high["median"], 20000 - 0.04 * 150_000, delta=1)
        self.assertIn("Theil-Sen", low["method"])

    def test_km_not_adjusted_without_enough_readings_but_the_band_is_reported(self):
        comps = pool([6000 + 10 * i for i in range(8)], kms=[100_000, 120_000, None, None,
                                                            None, None, None, None])
        out = self.est(comps, odometer_km=110_000)
        self.assertFalse(out["km_adjusted"])
        self.assertIn("km not adjusted", out["method"])
        self.assertIn("100,000-120,000", out["method"])

    def test_km_not_adjusted_when_the_slope_is_not_downward(self):
        kms = [60_000 + 20_000 * i for i in range(10)]
        out = self.est(pool([5000 + 0.05 * km for km in kms], kms=kms), odometer_km=100_000)
        self.assertFalse(out["km_adjusted"])
        self.assertIn("no downward trend", out["method"])

    def test_echo_is_normalised(self):
        out = self.est(pool([6000] * 8))
        self.assertEqual((out["make"], out["model"], out["year"]), ("honda", "jazz", 2009))


class Contract(unittest.TestCase):
    """estimate_resale end to end, against a real (temporary) database."""
    KEYS = {"make", "model", "year", "n", "median", "p25", "p75", "est_sold_median",
            "confidence", "year_window", "method", "comparable_ids"}

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()

    def tearDown(self):
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add(self, *cars):
        db.session.add_all(cars)
        db.session.commit()

    def jazzes(self, n=8, start=1, **kw):
        return [car(f"j{start + i}", price=5000 + 100 * i, **kw) for i in range(n)]

    def test_contract_shape_and_normalised_echo(self):
        self.add(*self.jazzes())
        out = pricing.estimate_resale("Honda", "Honda Jazz", "2009")
        self.assertTrue(self.KEYS <= set(out), set(out))
        self.assertEqual((out["make"], out["model"], out["year"]), ("honda", "jazz", 2009))
        self.assertEqual((out["n"], out["confidence"], out["year_window"]), (8, "high", 1))
        self.assertEqual(len(out["comparable_ids"]), 8)
        self.assertEqual(out["sold_proxy"], {"n": 0, "median": None, "unconfirmed": 0})

    def test_invalid_listings_do_not_reach_the_pool(self):
        self.add(*self.jazzes(4))
        self.add(car("p", price=1), car("d", description="not running"),
                 car("w", title="WANTED 2009 Honda Jazz"), car("x", fb_category_id="1"),
                 car("part", is_part=True), car("o", km=9_999_999),
                 car("old", last_seen_at=NOW - timedelta(days=400)))
        out = pricing.estimate_resale("honda", "jazz", 2009)
        self.assertEqual(out["n"], 4)
        self.assertEqual(out["confidence"], "low")

    def test_a_fixer_category_member_is_excluded(self):
        self.add(*self.jazzes(4))
        cat = SearchCategory(name="Fixer Cars")
        db.session.add(cat)
        db.session.flush()
        bad = car("fx", price=2500)
        bad.categories = [cat]
        self.add(bad)
        out = pricing.estimate_resale("honda", "jazz", 2009)
        self.assertEqual(out["n"], 4)
        self.assertNotIn("fx", out["comparable_ids"])

    def test_exclude_fb_id_through_the_database(self):
        self.add(*self.jazzes(5))
        self.assertEqual(pricing.estimate_resale("honda", "jazz", 2009)["n"], 5)
        self.assertEqual(pricing.estimate_resale("honda", "jazz", 2009, exclude_fb_id="j1")["n"], 4)

    def test_never_raises(self):
        for args in ((None, None, None), ("honda", "jazz", "nonsense"), ("", "", 2009),
                     (object(), object(), 2009)):
            out = pricing.estimate_resale(*args)
            self.assertEqual(out["confidence"], "none")
            self.assertTrue(self.KEYS <= set(out))
        with mock.patch.object(pricing, "load_pool", side_effect=RuntimeError("db down")):
            out = pricing.estimate_resale("honda", "jazz", 2009)
        self.assertEqual(out["confidence"], "none")
        self.assertIn("db down", out["method"])

    def test_sold_proxy_counts_gone_listings_without_a_large_drop(self):
        live = self.jazzes(6)
        gone_ok = car("g1", price=5200, is_active=False, last_checked_at=NOW)
        gone_dropped = car("g2", price=4800, is_active=False, last_checked_at=NOW)
        unseen = car("g4", price=5000, is_active=False)      # just not seen lately: no evidence
        sold = car("g3", price=5400, is_sold=True)
        self.add(*live, gone_ok, gone_dropped, sold, unseen)
        for fb_id, history in (("g1", [5300, 5200]), ("g2", [6000, 4800]), ("g3", [5400])):
            for i, p in enumerate(history):
                db.session.add(PriceHistory(listing_id=fb_id, price_amount=p,
                                            seen_at=NOW + timedelta(minutes=i)))
        db.session.commit()
        out = pricing.estimate_resale("honda", "jazz", 2009)
        self.assertEqual(out["sold_proxy"]["n"], 2)          # g2 dropped 20%; g4 unconfirmed
        self.assertEqual(out["sold_proxy"]["unconfirmed"], 1)
        self.assertEqual(out["sold_proxy"]["median"], 5300)
        self.assertEqual(out["n"], 10)                        # gone listings are still comparables

    def test_rule_report_adds_up(self):
        self.add(*self.jazzes(3))
        self.add(car("p", price=1), car("x", fb_category_id="1"), car("d", description="blown"),
                 car("dup1", seller="s", price=7000), car("dup2", seller="s", price=7000))
        report = pricing.rule_report()
        removed = sum(r["sequential"] for r in report["rules"])
        self.assertEqual(report["total"], 8)
        self.assertEqual(removed + report["duplicates_removed"] + report["valid"], report["total"])
        by_rule = {r["rule"]: r for r in report["rules"]}
        self.assertEqual(by_rule["not_vehicle_category"]["sequential"], 1)
        self.assertEqual(by_rule["placeholder_price"]["sequential"], 1)
        self.assertEqual(by_rule["damaged_text"]["sequential"], 1)
        self.assertEqual(report["duplicates_removed"], 1)


@contextmanager
def scrape_lock(tmp):
    """Hold the scrape lock on a temp path, as a real caller would."""
    path = os.path.join(tmp, "scrape.lock")
    with mock.patch.object(runner, "LOCK_PATH", path), FileLock(path):
        yield path


class EnsureComps(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.session.add(SearchLocation(name="Brisbane", latitude=-27.47, longitude=153.02,
                                      radius_km=500))
        db.session.commit()
        pricing.reset_search_counter()

    def tearDown(self):
        pricing.reset_search_counter()
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def scan(self, seen=24, new=20):
        """A stand-in for _scan_term that upserts nothing but reports a result."""
        return mock.patch.object(fb_search, "_scan_term", return_value=(seen, new))

    @staticmethod
    def for_sale(scan):
        """The for-sale searches among the mock's calls."""
        return [c for c in scan.call_args_list if not c.kwargs.get("sold")]

    def test_refuses_without_the_lock(self):
        with mock.patch.object(runner, "LOCK_PATH", os.path.join(self.tmp, "scrape.lock")):
            with self.assertRaises(RuntimeError):
                pricing.ensure_comps("Honda", "Jazz")
            with self.assertRaises(RuntimeError):
                pricing.take_snapshot()

    def test_searches_brisbane_wide_with_vehicle_scope_and_records_it(self):
        with scrape_lock(self.tmp), self.scan() as scan:
            out = pricing.ensure_comps("Honda", "Jazz", 2009)
        self.assertTrue(out["searched"])
        (term, anchor), kwargs = scan.call_args
        self.assertEqual(term, "Honda Jazz")
        self.assertEqual(anchor.name, "Brisbane")
        self.assertEqual(kwargs["radius_km"], 300)
        self.assertIsNone(kwargs["category_ids"])                 # None = vehicles only
        self.assertFalse(kwargs.get("sold"))
        row = CompSearch.query.one()
        self.assertEqual((row.make, row.model, row.found, row.new, row.kind),
                         ("honda", "jazz", 24, 20, "for_sale"))

    def test_still_searches_while_facebook_search_is_blocked(self):
        """_scan_term itself goes logged out while the account is blocked."""
        from facebook_scraper import health
        with scrape_lock(self.tmp), self.scan() as scan, \
                mock.patch.object(health, "search_throttled", return_value=True):
            out = pricing.ensure_comps("Honda", "Jazz")
        self.assertTrue(out["searched"])
        self.assertEqual(scan.call_count, 1)

    # ── Sold comparables ──────────────────────────────────────────────────────
    def test_sold_search_uses_the_sold_filter_and_is_recorded_as_sold(self):
        with scrape_lock(self.tmp), self.scan(seen=18, new=12) as scan:
            out = pricing.ensure_sold_comps("Honda", "Jazz")
        self.assertTrue(out["searched"])
        (term, anchor), kwargs = scan.call_args
        self.assertEqual((term, anchor.name), ("Honda Jazz", "Brisbane"))
        self.assertTrue(kwargs["sold"])
        self.assertEqual(kwargs["pages"], pricing.comps_sold_pages())
        self.assertEqual(kwargs["radius_km"], 300)
        row = CompSearch.query.one()
        self.assertEqual((row.kind, row.found, row.new), ("sold", 18, 12))

    def test_sold_search_ignores_how_many_for_sale_comps_there_are(self):
        """A common car is exactly where sold prices are plentiful."""
        db.session.add_all([car(f"j{i}", price=5000 + 100 * i) for i in range(12)])
        db.session.commit()
        with scrape_lock(self.tmp), self.scan() as scan:
            self.assertEqual(pricing.ensure_comps("Honda", "Jazz", 2009)["reason"], "enough")
            self.assertTrue(pricing.ensure_sold_comps("Honda", "Jazz")["searched"])
        self.assertEqual(scan.call_count, 1)

    def test_sold_and_for_sale_searches_have_separate_clocks(self):
        with scrape_lock(self.tmp), self.scan() as scan:
            self.assertTrue(pricing.ensure_sold_comps("Honda", "Jazz")["searched"])
            self.assertEqual(pricing.ensure_sold_comps("Honda", "Jazz")["reason"], "recent")
            # A sold search must not make the for-sale search look recent.
            self.assertTrue(pricing.ensure_comps("Honda", "Jazz")["searched"])
            self.assertTrue(pricing.ensure_sold_comps("Honda", "Civic")["searched"])
            CompSearch.query.filter_by(kind="sold").update(
                {"searched_at": utcnow() - timedelta(days=8)})
            db.session.commit()
            self.assertTrue(pricing.ensure_sold_comps("Honda", "Jazz")["searched"])
        self.assertEqual(scan.call_count, 4)

    def test_sold_search_cap_per_run(self):
        with mock.patch.dict(os.environ, {"COMPS_SOLD_MAX_PER_RUN": "2"}), \
                scrape_lock(self.tmp), self.scan():
            out = [pricing.ensure_sold_comps("Honda", f"M{i}")["searched"] for i in range(3)]
            self.assertEqual(pricing.ensure_sold_comps("Honda", "M9")["reason"], "cap")
        self.assertEqual(out, [True, True, False])

    def test_an_empty_sold_search_is_retried_after_a_day(self):
        with scrape_lock(self.tmp), self.scan(seen=0, new=0):
            pricing.ensure_sold_comps("Honda", "Jazz")
            CompSearch.query.update({"searched_at": utcnow() - timedelta(days=2)})
            db.session.commit()
            self.assertTrue(pricing.ensure_sold_comps("Honda", "Jazz")["searched"])

    def test_sold_search_refuses_without_the_lock(self):
        with mock.patch.object(runner, "LOCK_PATH", os.path.join(self.tmp, "scrape.lock")):
            with self.assertRaises(RuntimeError):
                pricing.ensure_sold_comps("Honda", "Jazz")

    def test_term_does_not_repeat_the_make(self):
        with scrape_lock(self.tmp), self.scan() as scan:
            pricing.ensure_comps("Mazda", "Mazda2")
        self.assertEqual(scan.call_args[0][0], "Mazda2")

    def test_pages_are_capped_through_the_environment_and_restored(self):
        seen_env = {}

        def fake(*args, **kwargs):
            seen_env.update(max=os.environ.get("FB_MAX_PAGES"), look=os.environ.get("FB_LOOKBACK_PAGES"))
            return 5, 5

        with mock.patch.dict(os.environ, {"FB_MAX_PAGES": "10"}, clear=False), \
                mock.patch.object(fb_search, "_scan_term", side_effect=fake), scrape_lock(self.tmp):
            os.environ.pop("FB_LOOKBACK_PAGES", None)
            pricing.ensure_comps("Honda", "Jazz", max_pages=2)
            self.assertEqual(os.environ["FB_MAX_PAGES"], "10")
            self.assertNotIn("FB_LOOKBACK_PAGES", os.environ)
        self.assertEqual(seen_env, {"max": "2", "look": "2"})

    def test_does_not_search_again_within_the_research_window(self):
        with scrape_lock(self.tmp), self.scan() as scan:
            first = pricing.ensure_comps("Honda", "Jazz")
            pricing.reset_search_counter()
            second = pricing.ensure_comps("Honda", "Jazz")
        self.assertTrue(first["searched"])
        self.assertEqual((second["searched"], second["reason"]), (False, "recent"))
        self.assertEqual(len(self.for_sale(scan)), 1)

    def test_searches_again_once_the_row_is_stale(self):
        with scrape_lock(self.tmp), self.scan() as scan:
            pricing.ensure_comps("Honda", "Jazz")
            CompSearch.query.update({"searched_at": utcnow() - timedelta(days=15)})
            db.session.commit()
            again = pricing.ensure_comps("Honda", "Jazz")
        self.assertTrue(again["searched"])
        self.assertEqual(len(self.for_sale(scan)), 2)

    def test_staleness_is_the_row_not_the_clock(self):
        """A server that was off for a month: an old row is simply stale."""
        db.session.add(CompSearch(make="honda", model="jazz", found=10,
                                  searched_at=utcnow() - timedelta(days=30)))
        db.session.commit()
        with scrape_lock(self.tmp), self.scan() as scan:
            self.assertTrue(pricing.ensure_comps("Honda", "Jazz")["searched"])
        self.assertEqual(len(self.for_sale(scan)), 1)

    def test_an_empty_search_is_retried_after_a_day_not_a_fortnight(self):
        db.session.add(CompSearch(make="honda", model="jazz", found=0,
                                  searched_at=utcnow() - timedelta(hours=2)))
        db.session.commit()
        with scrape_lock(self.tmp), self.scan():
            self.assertEqual(pricing.ensure_comps("Honda", "Jazz")["reason"], "recent")
            CompSearch.query.update({"searched_at": utcnow() - timedelta(days=2)})
            db.session.commit()
            self.assertTrue(pricing.ensure_comps("Honda", "Jazz")["searched"])

    def test_per_run_cap(self):
        with scrape_lock(self.tmp), self.scan() as scan:
            results = [pricing.ensure_comps("Honda", f"Model{i}", max_searches=2) for i in range(4)]
        self.assertEqual([r["searched"] for r in results], [True, True, False, False])
        self.assertEqual(results[2]["reason"], "cap")
        self.assertEqual(len(self.for_sale(scan)), 2)

    def test_cap_defaults_to_the_environment(self):
        with mock.patch.dict(os.environ, {"COMPS_MAX_SEARCHES_PER_RUN": "1"}), \
                scrape_lock(self.tmp), self.scan():
            self.assertTrue(pricing.ensure_comps("Honda", "A")["searched"])
            self.assertEqual(pricing.ensure_comps("Honda", "B")["reason"], "cap")

    def test_enough_comparables_means_no_search(self):
        db.session.add_all([car(f"j{i}", price=5000 + 100 * i) for i in range(8)])
        db.session.commit()
        with scrape_lock(self.tmp), self.scan() as scan:
            out = pricing.ensure_comps("Honda", "Jazz", 2009)
            anyyear = pricing.ensure_comps("Honda", "Jazz")
        self.assertEqual((out["searched"], out["reason"], out["n_before"]), (False, "enough", 8))
        self.assertEqual(anyyear["reason"], "enough")
        scan.assert_not_called()

    def test_failure_is_reported_and_not_recorded(self):
        with scrape_lock(self.tmp), mock.patch.object(
                fb_search, "_scan_term", side_effect=RuntimeError("boom")):
            out = pricing.ensure_comps("Honda", "Jazz")
        self.assertTrue(out["searched"])
        self.assertIn("boom", out["error"])
        self.assertEqual(CompSearch.query.count(), 0)

    def test_no_brisbane_anchor_is_a_reason_not_a_crash(self):
        SearchLocation.query.delete()
        db.session.commit()
        with scrape_lock(self.tmp), self.scan() as scan:
            out = pricing.ensure_comps("Honda", "Jazz")
        self.assertFalse(out["searched"])
        scan.assert_not_called()

    def test_flags_are_set_on_the_listings_the_search_touched(self):
        """Search results carry no is_part and no placeholder flag. Whatever the
        search upserted must have them set, so the pool can judge it."""
        def upsert(*args, **kwargs):
            db.session.add(Listing(fb_id="n1", title="Honda Jazz bumper", price_amount=5000,
                                   year=2009, fb_category_id=VEHICLE_CATEGORY_ID,
                                   last_seen_at=utcnow()))
            db.session.add(Listing(fb_id="n2", title="2009 Honda Jazz", price_amount=1234,
                                   year=2009, fb_category_id=VEHICLE_CATEGORY_ID,
                                   last_seen_at=utcnow()))
            db.session.commit()
            return 2, 2

        from facebook_scraper.models import PartTerm
        db.session.add(PartTerm(term="bumper"))
        db.session.commit()
        with scrape_lock(self.tmp), mock.patch.object(fb_search, "_scan_term", side_effect=upsert):
            pricing.ensure_comps("Honda", "Jazz")
        self.assertTrue(db.session.get(Listing, "n1").is_part)
        self.assertTrue(db.session.get(Listing, "n2").price_is_placeholder)

    def test_counts_requests_through_the_search_function(self):
        def fake(term, anchor, **kw):
            fb_search.gql_search()
            fb_search.gql_search()
            return 10, 10

        with scrape_lock(self.tmp), \
                mock.patch.object(fb_search, "gql_search", return_value={}), \
                mock.patch.object(fb_search, "_scan_term", side_effect=fake):
            out = pricing.ensure_comps("Honda", "Jazz")
        self.assertEqual(out["requests"], 2)
        self.assertEqual(CompSearch.query.one().requests, 2)


class Snapshots(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()

    def tearDown(self):
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def seed(self):
        db.session.add_all(
            [car(f"j{i}", price=5000 + 100 * i) for i in range(5)]
            + [car(f"n{i}", price=7000 + 100 * i, state="NSW") for i in range(2)]
            + [car(f"c{i}", title="2010 Toyota Corolla Ascent", year=2010, price=8000 + 50 * i)
               for i in range(3)])
        db.session.commit()

    def test_snapshot_writes_one_row_per_group_with_enough_comparables(self):
        self.seed()
        with scrape_lock(self.tmp):
            out = pricing.take_snapshot(min_n=4)
        rows = {(r.model, r.year, r.state): r for r in PriceSnapshot.query.all()}
        # 5 QLD jazzes + 2 NSW: QLD n=5, AU n=7. NSW has 2 (< 4), Corolla 3 (< 4).
        self.assertEqual(set(rows), {("jazz", 2009, "QLD"), ("jazz", 2009, "AU")})
        self.assertEqual(rows[("jazz", 2009, "QLD")].n, 5)
        self.assertEqual(rows[("jazz", 2009, "QLD")].median, 5200)
        self.assertEqual(rows[("jazz", 2009, "AU")].n, 7)
        self.assertEqual(out["written"], 2)
        self.assertEqual(rows[("jazz", 2009, "AU")].source, "facebook")

    def test_min_n_is_respected(self):
        self.seed()
        with scrape_lock(self.tmp):
            pricing.take_snapshot(min_n=3)
        self.assertIn(("corolla", 2010, "AU"),
                      {(r.model, r.year, r.state) for r in PriceSnapshot.query.all()})

    def test_second_run_the_same_day_updates_rather_than_duplicates(self):
        self.seed()
        with scrape_lock(self.tmp):
            pricing.take_snapshot()
            db.session.add(car("extra", price=5500))
            db.session.commit()
            out = pricing.take_snapshot()
        self.assertEqual(out["written"], 0)
        self.assertEqual(out["updated"], 2)
        self.assertEqual(PriceSnapshot.query.count(), 2)
        self.assertEqual(PriceSnapshot.query.filter_by(state="QLD").one().n, 6)

    def test_unique_constraint(self):
        row = dict(source="facebook", make="honda", model="jazz", year=2009,
                   period="2026-12-01", state="AU", n=5)
        db.session.add(PriceSnapshot(**row))
        db.session.commit()
        db.session.add(PriceSnapshot(**row))
        with self.assertRaises(Exception):
            db.session.commit()
        db.session.rollback()

    def test_history_accumulates_after_the_listings_vanish(self):
        self.seed()
        with scrape_lock(self.tmp):
            pricing.take_snapshot(now=NOW - timedelta(days=30))
            Listing.query.update({"is_active": False, "fb_category_id": "gone"})
            db.session.commit()
            pricing.take_snapshot(now=NOW)            # nothing valid left: nothing new written
        series = pricing.price_history("Honda", "Jazz", 2009, state="AU")
        self.assertEqual(len(series), 1)
        self.assertEqual(series[0]["median"], 5300)

    def test_price_history_is_ordered_and_normalises_its_query(self):
        for period, median in (("2026-11-01", 5000.0), ("2026-12-01", 5200.0), ("2026-10-01", 4900.0)):
            db.session.add(PriceSnapshot(make="mazda", model="2", year=2011, period=period,
                                         n=6, median=median, state="AU"))
        db.session.add(PriceSnapshot(make="mazda", model="3", year=2011, period="2026-12-01",
                                     n=6, median=9000.0, state="AU"))
        db.session.commit()
        for query in (("Mazda", "Mazda2"), ("mazda", "Mazda Mazda2 Neo"), ("MAZDA", "2")):
            series = pricing.price_history(*query, 2011)
            self.assertEqual([r["period"] for r in series],
                             ["2026-10-01", "2026-11-01", "2026-12-01"], query)
        self.assertEqual(pricing.price_history("Mazda", "Mazda2", 2012), [])
        self.assertEqual(pricing.price_history(None, None), [])

    def test_history_without_a_year_returns_every_year(self):
        for year in (2010, 2011):
            db.session.add(PriceSnapshot(make="honda", model="jazz", year=year,
                                         period="2026-12-01", n=5, median=5000.0, state="AU"))
        db.session.commit()
        self.assertEqual({r["year"] for r in pricing.price_history("honda", "jazz")}, {2010, 2011})


if __name__ == "__main__":
    unittest.main()


class PoolCache(unittest.TestCase):
    def test_one_load_per_run_until_a_search_adds_listings(self):
        calls = []
        with mock.patch.object(pricing, "load_pool", side_effect=lambda *a, **k: calls.append(1) or []),                 mock.patch.object(pricing, "home_places", return_value=frozenset()),                 mock.patch.object(pricing, "regional_factor", return_value={}):
            with pricing.cached_pool():
                pricing._pool_bundle(); pricing._pool_bundle()
                self.assertEqual(len(calls), 1)
                pricing.invalidate_pool()
                pricing._pool_bundle()
                self.assertEqual(len(calls), 2)
            pricing._pool_bundle(); pricing._pool_bundle()    # outside a run: no cache
            self.assertEqual(len(calls), 4)


class CompsLoggedOut(unittest.TestCase):
    def test_comps_searches_go_logged_out_unless_asked(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("COMPS_LOGGED_IN", None)
            self.assertIs(pricing.comps_public(), True)
            os.environ["COMPS_LOGGED_IN"] = "1"
            self.assertIsNone(pricing.comps_public())      # logged in unless blocked

