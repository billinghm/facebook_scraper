"""R33 Skyline ratings (analysis/skyline_r33.py): which listings are candidates,
the deterministic score, the analysis pass and the email section. No network:
the CLI, the photos and the geocoder are stubbed."""
import os
import sys
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from facebook_scraper import geo
from facebook_scraper.analysis import claude_cli, galleries, mx5_parts, skyline_r33
from facebook_scraper.models import (VEHICLE_CATEGORY_ID, ListingAnalysis, PlaceCoord,
                                     place_key, utcnow)
from facebook_scraper.db_instance import db
from facebook_scraper.tests.test_mx5_report import ReportBase

# Stub geocoder: a few towns either side of Gladstone (-23.85).
TOWNS = {"Mackay, QLD": (-21.14, 149.19), "Cairns, QLD": (-16.92, 145.77),
         "Gold Coast, QLD": (-28.02, 153.40), "Toowoomba, QLD": (-27.56, 151.95)}
locate = TOWNS.get


def ideal(**over):
    data = {"is_r33": "yes", "variant": "GTS-T", "body": "coupe", "transmission": "manual",
            "turbo": "yes", "sunroof": "yes", "modification_level": "stock",
            "modifications": [], "power_claim": "", "engine_issues": "none_mentioned",
            "engine_evidence": "", "other_mechanical": "none_mentioned",
            "mechanical_evidence": "", "driveable": "yes", "registered": "yes",
            "body_condition": "excellent", "rust": "none_seen", "condition_evidence": "",
            "summary": "Clean stock GTS-T.", "confidence": "high", "red_flags": []}
    data.update(over)
    return data


def car(price=30000.0, state="NSW", town="Sydney, NSW", **kw):
    return SimpleNamespace(price_amount=price, price_is_placeholder=False,
                           location_state=state, location_text=town, **kw)


class Candidates(unittest.TestCase):
    def l(self, title, year=None, model=None, description=None):
        return SimpleNamespace(title=title, year=year, model=model, description=description)

    def test_which_skylines_could_be_r33s(self):
        yes = [self.l("1996 Nissan Skyline GT-R", 1996),            # Facebook's dropdown title
               self.l("Nissan R33 GTST", None),
               self.l("1993 skyline gts25t", 1993),
               self.l("Nissan skyline", None),
               self.l("2001 Nissan Skyline", 2001, description="genuine ECR33 coupe")]
        no = [self.l("1991 Nissan GTR32", 1991),
              self.l("1998 Nissan Skyline R34 GTT", 1998),
              self.l("2003 Nissan Skyline 350GT", 2003),
              self.l("1989 Nissan Skyline", 1989)]
        for listing in yes:
            self.assertTrue(skyline_r33.looks_r33(listing), listing.title)
        for listing in no:
            self.assertFalse(skyline_r33.looks_r33(listing), listing.title)


class Score(unittest.TestCase):
    def rate(self, data=None, **kw):
        return skyline_r33.score(data or ideal(), car(**kw), locate)

    def test_the_ideal_car_scores_100(self):
        out = self.rate()
        self.assertEqual((out["rating"], out["verdict"]), (100, "Worth a look"))

    def test_mild_mods_cost_little_heavy_mods_a_lot(self):
        mild = self.rate(ideal(modification_level="mild", modifications=["fuel pump", "ECU"]))
        heavy = self.rate(ideal(modification_level="heavy", power_claim="500hp"))
        self.assertEqual(mild["rating"], 95)
        self.assertEqual(heavy["rating"], 55)

    def test_a_sunroof_is_worth_10(self):
        self.assertEqual(self.rate(ideal(sunroof="no"))["rating"], 90)
        self.assertEqual(self.rate(ideal(sunroof="unknown"))["rating"], 90)

    def test_dealbreakers(self):
        for over, reason in ((dict(transmission="automatic"), "automatic"),
                             (dict(variant="GTS25", turbo="no"), "not a turbo"),
                             (dict(engine_issues="confirmed", engine_evidence="knocks"),
                              "engine problem: knocks"),
                             (dict(driveable="no"), "not driveable")):
            out = self.rate(ideal(**over))
            self.assertLessEqual(out["rating"], 15, over)
            self.assertTrue(out["verdict"].startswith("No: "), over)
            self.assertIn(reason, out["verdict"])

    def test_suspected_engine_trouble_costs_30(self):
        self.assertEqual(self.rate(ideal(engine_issues="suspected"))["rating"], 70)

    def test_budget_and_the_stretch(self):
        self.assertEqual(self.rate(price=35000)["rating"], 100)
        stretch = self.rate(price=39000)                      # car scores 100: worth it
        self.assertEqual(stretch["rating"], 100)
        self.assertTrue(any("stretch" in r for _, r in stretch["deductions"]))
        ok_car = ideal(body_condition="good", rust="minor", sunroof="no")   # 90-3-8 = 79
        self.assertEqual(self.rate(ok_car, price=30000)["rating"], 79)
        self.assertEqual(self.rate(ok_car, price=39000)["rating"], 59)     # no stretch for it
        no_roof = ideal(sunroof="no")                                       # 90: stretch ok
        self.assertEqual(self.rate(no_roof, price=39000)["rating"], 90)
        self.assertEqual(self.rate(price=60000)["rating"], 60)              # well over
        self.assertEqual(self.rate(price=None)["rating"], 97)               # no real price

    def test_location(self):
        good = ideal(sunroof="no")                                  # 90: good, not perfect
        at = lambda state, town: self.rate(good, state=state, town=town)["rating"]
        self.assertEqual(at("WA", "Perth, WA"), 75)
        self.assertEqual(at("SA", "Adelaide, SA"), 75)
        self.assertEqual(at("NT", "Darwin, NT"), 75)
        self.assertEqual(at("TAS", "Hobart, TAS"), 82)
        self.assertEqual(at("QLD", "Mackay, QLD"), 80)
        self.assertEqual(at("QLD", "Cairns, QLD"), 80)
        self.assertEqual(at("QLD", "Gold Coast, QLD"), 90)
        self.assertEqual(at("QLD", "Toowoomba, QLD"), 90)           # inland
        self.assertEqual(at("QLD", "Nowhere, QLD"), 90)             # unplaced
        self.assertEqual(at("VIC", "Bendigo, VIC"), 90)

    def test_a_near_perfect_car_loses_nothing_for_distance(self):
        for data in (ideal(), ideal(modification_level="mild")):    # 100, 95
            out = self.rate(data, state="WA", town="Perth, WA")
            self.assertEqual(out["rating"], self.rate(data)["rating"])
            self.assertTrue(any("near perfect" in r for _, r in out["deductions"]))
        self.assertEqual(self.rate(ideal(body_condition="fair"),     # 88: penalised
                                   state="WA", town="Perth, WA")["rating"], 73)

    def test_unknowns_cost_a_little(self):
        out = self.rate(ideal(transmission="unknown", turbo="unknown", variant="unknown",
                              sunroof="unknown", body_condition="unknown"))
        self.assertEqual(out["rating"], 90 - 10 - 10 - 5)
        self.assertNotIn("No:", out["verdict"])


class RunAndEmail(ReportBase):
    def r33(self, fb_id, title="1996 Nissan Skyline GT-R", **kw):
        defaults = dict(fb_category_id=VEHICLE_CATEGORY_ID, location_state="NSW",
                        location_text="Sydney, NSW", year=1996, is_part=False,
                        first_seen_at=utcnow(), price_amount=30000.0, odometer_km=180000)
        defaults.update(kw)
        return self.add(fb_id, title, **defaults)

    def run_report(self, outcomes, screen_no=()):
        """``outcomes``: rating outcomes, a list (in call order) or {title
        substring: outcome}. The screen says "yes" except for titles containing
        one of ``screen_no``. Returns (stats, rating prompts); the screen calls
        are in ``self.screens``."""
        calls, self.screens = [], []

        def fake(prompt, photos, schema, **kw):
            if schema is skyline_r33.SCREEN_SCHEMA:
                self.screens.append((prompt, len(photos), kw.get("model")))
                title = prompt.split("Title: ", 1)[1].splitlines()[0]
                answer = "no" if any(k in title for k in screen_no) else "yes"
                return self.ok({"is_whole_r33_for_sale": answer, "what_it_is": "parts"})
            self.models.append(kw.get("model"))
            calls.append(prompt)
            if isinstance(outcomes, dict):
                title = prompt.split("Title: ", 1)[1].splitlines()[0]
                return next(v for k, v in outcomes.items() if k in title)
            return outcomes.pop(0)

        self.models = []
        with mock.patch.object(galleries, "prepare_photos", return_value=["a", "b", "c"]), \
                mock.patch.object(claude_cli, "analyse", fake), \
                mock.patch.object(mx5_parts, "prepare_photos", return_value=[]), \
                mock.patch.object(geo, "locate", locate):
            return mx5_parts.main(), calls

    @staticmethod
    def ok(data):
        return {"ok": True, "data": data, "error": None, "cost_usd": 0.05,
                "duration_ms": 1, "raw_session_id": "s"}

    def outbox_text(self):
        return "".join(open(os.path.join(self.outbox, f), encoding="utf-8").read()
                       for f in os.listdir(self.outbox) if f.endswith(".txt"))

    def test_r33s_are_rated_and_emailed_best_first(self):
        self.r33("good")
        self.r33("auto", "1997 Nissan Skyline GTS25t", year=1997)
        self.r33("notr33", "1994 Nissan Skyline", year=1994)
        self.r33("parts", "1995 Nissan Skyline R33 bonnet and guards", year=1995)
        stats, calls = self.run_report({
            "GT-R": self.ok(ideal(summary="Clean.", modification_level="mild",
                                  modifications=["fuel pump", "ECU", "exhaust"])),
            "GTS25t": self.ok(ideal(transmission="automatic", summary="Auto.")),
            "1994": self.ok(ideal(is_r33="no", summary="It's an R32.")),
        }, screen_no=("bonnet",))
        self.assertEqual((stats["r33_analysed"], stats["r33_screened_out"],
                          stats["emailed_r33"]), (3, 1, 2))
        self.assertIn("MANUAL TURBO", calls[0])
        # Haiku screens every candidate on two photos; Sonnet rates only the cars.
        self.assertEqual(len(self.screens), 4)
        self.assertTrue(all(n == 2 and m == "claude-haiku-5-5" for _, n, m in self.screens))
        self.assertEqual(self.models, ["claude-sonnet-5-5"] * 3)
        parts = ListingAnalysis.query.filter_by(listing_id="parts").one()
        self.assertEqual((parts.status, parts.is_match, parts.model),
                         ("ok", False, "claude-haiku-5-5"))
        text = self.outbox_text()
        self.assertIn("R33 Skylines, rated", text)
        self.assertIn("95/100 · Worth a look", text)
        self.assertIn("fuel pump, ECU, exhaust", text)
        self.assertIn("No: automatic", text)
        self.assertLess(text.index("95/100"), text.index("No: automatic"))
        # Not an R33, or not a car: not emailed at all.
        self.assertNotIn("item/notr33/", text)
        self.assertNotIn("item/parts/", text)
        # Nothing is screened, rated or emailed twice.
        stats, calls = self.run_report([])
        self.assertEqual((len(calls), len(self.screens), stats["emailed_r33"]), (0, 0, 0))

    def test_a_failed_screen_still_gets_rated(self):
        self.r33("x")
        fail = {"ok": False, "data": None, "error": "boom", "cost_usd": None,
                "duration_ms": None, "raw_session_id": None}
        real = claude_cli.analyse
        outcomes = [fail, self.ok(ideal())]
        with mock.patch.object(galleries, "prepare_photos", return_value=[]), \
                mock.patch.object(claude_cli, "analyse", lambda *a, **k: outcomes.pop(0)), \
                mock.patch.object(mx5_parts, "prepare_photos", return_value=[]), \
                mock.patch.object(geo, "locate", locate):
            stats = mx5_parts.main()
        self.assertIs(claude_cli.analyse, real)
        self.assertEqual((stats["r33_analysed"], stats["emailed_r33"]), (1, 1))

    def test_a_sold_r33_is_not_emailed(self):
        self.r33("777", detail_fetched_at=utcnow() - timedelta(days=1))
        self.r33("888", "1995 Nissan Skyline GTS-T", year=1995,
                 detail_fetched_at=utcnow() - timedelta(days=1))
        pages = {"777": ({"is_sold": True}, False), "888": ({"is_sold": False}, False)}
        with mock.patch.object(mx5_parts.detail, "fetch_detail", lambda fb: pages[fb]),                 mock.patch.dict(os.environ, {"FB_CONFIRM_MAX_AGE_HOURS": "2"}):
            stats, _ = self.run_report([self.ok(ideal()), self.ok(ideal())])
        self.assertEqual(stats["emailed_r33"], 1)
        self.assertNotIn("item/777/", self.outbox_text())
        self.assertIsNone(ListingAnalysis.query.filter_by(listing_id="777").one().notified_at)

    def test_failed_analyses_retry_then_stop(self):
        self.r33("flaky")
        fail = {"ok": False, "data": None, "error": "boom", "cost_usd": None,
                "duration_ms": None, "raw_session_id": None}
        for _ in range(ListingAnalysis.MAX_ATTEMPTS):
            self.run_report([dict(fail)])
        row = ListingAnalysis.query.filter_by(kind=skyline_r33.KIND).one()
        self.assertEqual((row.status, row.attempts), ("error", ListingAnalysis.MAX_ATTEMPTS))
        stats, calls = self.run_report([])
        self.assertEqual((len(calls), stats["emailed_r33"]), (0, 0))

    def _switch(self, name, on):
        from facebook_scraper import report_toggles
        report_toggles.set_enabled(name, on)
        self.addCleanup(lambda: os.path.exists(report_toggles.PATH)
                        and os.remove(report_toggles.PATH))

    def test_r33_switched_off_rates_and_sends_nothing_then_catches_up(self):
        self.r33("good")
        self._switch("r33", False)
        stats, calls = self.run_report([])
        self.assertEqual((len(calls), len(self.screens), stats["emailed_r33"]), (0, 0, 0))
        self._switch("r33", True)
        stats, calls = self.run_report([self.ok(ideal())])
        self.assertEqual((len(calls), stats["emailed_r33"]), (1, 1))

    def test_mx5_switched_off_still_rates_r33s(self):
        self.r33("good")
        self._switch("mx5", False)
        stats, calls = self.run_report([self.ok(ideal())])
        self.assertEqual((stats["candidates"], stats["emailed_r33"]), (0, 1))

    def test_per_run_cap(self):
        for i in range(4):
            self.r33(f"c{i}")
        with mock.patch.dict(os.environ, {"R33_MAX_PER_RUN": "2"}):
            stats, calls = self.run_report([self.ok(ideal()), self.ok(ideal())])
        self.assertEqual(len(calls), 2)


class Locate(ReportBase):
    def test_looks_up_once_then_uses_the_gazetteer(self):
        fetch = mock.Mock(return_value=[{"lat": "-21.5", "lon": "149.1"}])
        with mock.patch.object(geo.time, "sleep"):
            self.assertEqual(geo.locate("Testville, QLD", fetch=fetch), (-21.5, 149.1))
            self.assertEqual(geo.locate("testville,qld", fetch=fetch), (-21.5, 149.1))
        fetch.assert_called_once()

    def test_not_found_is_remembered_and_failures_never_raise(self):
        fetch = mock.Mock(return_value=[])
        with mock.patch.object(geo.time, "sleep"):
            self.assertIsNone(geo.locate("Nowhere, QLD", fetch=fetch))
            self.assertIsNone(geo.locate("Nowhere, QLD", fetch=fetch))
            self.assertEqual(fetch.call_count, 1)
            boom = mock.Mock(side_effect=geo.GeocoderUnavailable("429"))
            self.assertIsNone(geo.locate("Elsewhere, QLD", fetch=boom))
            self.assertIsNone(geo.locate("no comma here", fetch=boom))
        self.assertEqual(db.session.get(PlaceCoord, place_key("Nowhere, QLD")).status,
                         "not_found")


if __name__ == "__main__":
    unittest.main()
