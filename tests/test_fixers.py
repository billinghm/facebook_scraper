"""Gallery extraction, the MX-5 year pre-filter, and the fixer prospect report.

No network and NO real `claude` calls: the CLI and the pricing module are mocked.
Run from apps/ with

    python -m unittest discover -s facebook_scraper/tests -t .
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(HERE))          # apps/

from facebook_scraper.analysis import claude_cli, fixers, mx5_parts
from facebook_scraper.db_instance import db
from facebook_scraper.models import (VEHICLE_CATEGORY_ID, CarBrand, CarModel, Listing,
                                     ListingAnalysis, SearchCategory, SearchLocation, utcnow)
from facebook_scraper.notify import mailer
from facebook_scraper.scrapers.parse import parse_detail_payload
from facebook_scraper.tests.test_fixer_categories import make_app

SAMPLE = os.path.join(HERE, "instance", "sample_detail_response.json")


# ── Gallery ───────────────────────────────────────────────────────────────────
def photo(uri):
    return {"__typename": "Photo", "id": uri, "image": {"uri": uri}}


class Gallery(unittest.TestCase):
    PAYLOAD = [
        {"viewer": {"target": {"__typename": "GroupCommerceProductItem", "id": "111",
                               "listing_photos": [photo("own1"), photo("own2"), photo("own1")]}}},
        {"node": {"marketplace_listings": [
            {"id": "222", "primary_listing_photo": photo("other1")},
            {"id": "333", "primary_listing_photo": photo("other2")}]}},
    ]

    def test_only_the_listings_own_photos(self):
        self.assertEqual(parse_detail_payload(self.PAYLOAD, fb_id="111")["photo_urls"],
                         ["own1", "own2"])

    def test_falls_back_to_the_whole_page_when_structure_missing(self):
        # Unknown id (or no id at all): polluted but never empty.
        self.assertEqual(set(parse_detail_payload(self.PAYLOAD, fb_id="999")["photo_urls"]),
                         {"own1", "own2", "other1", "other2"})
        self.assertEqual(len(parse_detail_payload(self.PAYLOAD)["photo_urls"]), 4)

    @unittest.skipUnless(os.path.exists(SAMPLE), "no sample detail payload on this machine")
    def test_real_hilux_sample(self):
        blobs = json.load(open(SAMPLE, encoding="utf-8"))
        self.assertEqual(len(parse_detail_payload(blobs)["photo_urls"]), 26)
        self.assertEqual(len(parse_detail_payload(blobs, fb_id="2009241146376770")["photo_urls"]), 6)


# ── App-backed tests ──────────────────────────────────────────────────────────
class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.outbox = os.path.join(self.tmp, "outbox")
        p = mock.patch.object(mailer, "OUTBOX_DIR", self.outbox)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ)
        p.start()
        self.addCleanup(p.stop)
        for key in ("SMTP_HOST", "MAIL_FROM", "MAIL_TO", "FIXER_MAX_PRICE", "FIXER_MAX_PER_RUN"):
            os.environ.pop(key, None)
        self.cat = SearchCategory(name="Fixer Cars")
        db.session.add(self.cat)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add(self, fb_id, title="2005 Toyota Camry runs rough", **kw):
        defaults = dict(is_active=True, is_sold=False, location_state="QLD",
                        location_text="Brisbane, QLD", last_seen_at=utcnow(),
                        first_seen_at=utcnow(), fb_category_id=VEHICLE_CATEGORY_ID,
                        price_amount=2000.0, year=2005, make="Toyota", model="Camry",
                        found_via_category_id=self.cat.id, is_part=False,
                        detail_fetched_at=utcnow(), description="Runs rough, needs a service.")
        defaults.update(kw)
        row = Listing(fb_id=fb_id, title=title, **defaults)
        db.session.add(row)
        db.session.commit()
        return row


class Mx5Year(Base):
    def test_year_prefilter(self):
        mazda = CarBrand(name="Mazda")
        db.session.add(mazda)
        db.session.flush()
        for year, expect in ((None, True), (1998, True), (2005, True), (2006, False), (2015, False)):
            row = self.add(f"y{year}", "MX5 bonnet", year=year)
            self.assertEqual(mx5_parts.year_could_fit_nb(row), expect, year)

    def test_candidates_skip_known_new_years(self):
        loc = SearchLocation(name="Brisbane", latitude=-27.0, longitude=153.0)
        db.session.add(loc)
        db.session.flush()
        mx5_parts.setup_category()
        mcat = SearchCategory.query.filter_by(name="MX-5 Parts").one()
        self.add("a", "MX5 bonnet", year=2015, found_via_category_id=mcat.id)
        self.add("b", "MX5 bonnet", year=None, found_via_category_id=mcat.id)
        self.add("c", "MX5 bonnet", year=2001, found_via_category_id=mcat.id)
        self.assertEqual({l.fb_id for l in mx5_parts.find_candidates()}, {"b", "c"})


# ── Fixer rules ───────────────────────────────────────────────────────────────
class Shape(Base):
    def test_rules(self):
        ok = lambda **kw: fixers.is_prospect_shape(self.add(f"s{len(kw)}{hash(str(kw)) % 9999}", **kw))
        self.assertTrue(ok())
        self.assertTrue(ok(make=None, title="1998 Holden Commodore no rego"))     # make from title
        self.assertFalse(ok(make="Yamaha", title="2008 Yamaha R6"))
        self.assertFalse(ok(make=None, title="2005 Banana Wagon"))
        self.assertFalse(ok(year=1984))
        self.assertFalse(ok(year=None))
        self.assertFalse(ok(title="2005 Ford Ranger", description="comes with a trailer and a jet ski"))
        self.assertFalse(ok(title="Toyota Camry wrecking"))
        self.assertFalse(ok(title="Camry", description="selling for parts"))
        self.assertFalse(ok(title="Mazda 3", description="125cc pit bike swap"))
        self.assertTrue(ok(title="Mazda 3", description="has 4 door sedan; cc rating unknown"))

    def test_candidate_query(self):
        self.add("good")
        self.add("dear", price_amount=9000.0)
        self.add("cheap", price_amount=100.0)
        self.add("placeholder", price_amount=1234.0, price_is_placeholder=True)
        self.add("unflagged_fake", price_amount=1243.0)    # the matcher hasn't run yet
        self.add("part", is_part=True)
        self.add("bike", fb_category_id="999")
        self.add("nsw", location_state="NSW")
        self.add("stale", last_seen_at=utcnow() - timedelta(days=20))
        self.add("sold", is_sold=True)
        self.add("elsewhere", found_via_category_id=None)
        member = self.add("member", found_via_category_id=None)
        member.categories.append(self.cat)
        db.session.add(ListingAnalysis(listing_id="good", kind=fixers.KIND, status="ok"))
        db.session.commit()
        self.assertEqual([l.fb_id for l in fixers.find_candidates()], ["member"])
        db.session.get(ListingAnalysis, 1).status = "error"
        db.session.get(ListingAnalysis, 1).attempts = 2
        db.session.commit()
        self.assertEqual({l.fb_id for l in fixers.find_candidates()}, {"good", "member"})
        db.session.get(ListingAnalysis, 1).attempts = 3
        db.session.commit()
        self.assertEqual({l.fb_id for l in fixers.find_candidates()}, {"member"})

    def test_pre_score_ordering(self):
        same = utcnow()          # same age, so the pre-score decides
        rich = self.add("rich", description="x" * 200, price_amount=500.0,
                        seller_join_time=utcnow() - timedelta(days=1500), first_seen_at=same)
        for i in range(3):
            db.session.add(__import__("facebook_scraper.models", fromlist=["ListingPhoto"])
                           .ListingPhoto(listing_id="rich", idx=i, remote_url="u"))
        db.session.commit()
        bare = self.add("bare", description=None, price_amount=5900.0, first_seen_at=same)
        self.assertGreater(fixers.pre_score(rich), 95)
        self.assertLess(fixers.pre_score(bare), 5)
        self.assertEqual([l.fb_id for l in fixers.find_candidates()], ["rich", "bare"])


class Scoring(unittest.TestCase):
    def data(self, **kw):
        d = {"verdict": "strong_buy", "hidden_damage_risk": "low", "red_flags": [],
             "resale_low": 6000, "resale_high": 7000, "repair_cost_low": 500,
             "repair_cost_high": 1000, "margin_low": 9999, "margin_high": 9999}
        d.update(kw)
        return d

    def test_margin_is_recomputed_not_trusted(self):
        # model claims +9999; real arithmetic: 6000 - 2000 - 1000 = 3000 .. 7000 - 2000 - 500
        self.assertEqual(fixers.computed_margin(self.data(), 2000), (3000, 4500))

    def test_score_formula(self):
        # margins 3000..4500, cautious 3500, default 6 h + 4 selling -> $350/h:
        # 75 * 350 / (350 + 200) = 47.7 for profit, low risk 15, no comparables 0
        self.assertEqual(fixers.compute_score(self.data(), 2000), 62.7)
        self.assertEqual(fixers.compute_score(self.data(resale_basis="comparables"), 2000), 72.7)
        # red flags and the verdict no longer move the score
        self.assertEqual(fixers.compute_score(self.data(red_flags=list("abcdefgh")), 2000), 62.7)
        self.assertEqual(fixers.compute_score(self.data(hidden_damage_risk="high"), 2000), 47.7)
        # a cautious loss earns nothing for profit
        self.assertEqual(fixers.compute_score(self.data(resale_low=1000, resale_high=1500), 2000), 15.0)
        # $1,367 cautious for 3 h + 4 selling = $195/h -> 37.0 + 15
        self.assertEqual(fixers.compute_score(self.data(resale_low=4000, resale_high=4600,
                                                        work_hours_low=2, work_hours_high=4),
                                              2000), 52.0)
        # unknown cause: 8 h by default ($292/h -> 44.5) + 15 - 15
        self.assertEqual(fixers.compute_score(self.data(job_type="unknown_cause"), 2000), 44.5)

    def test_real_runs_are_no_longer_tied(self):
        # The four real analyses that all scored 0-7 under the first formula.
        # Same verdict and risk, different economics, must now rank apart.
        common = {"verdict": "consider", "hidden_damage_risk": "medium",
                  "red_flags": list("abcdefg")}
        jazz = dict(common, margin_low=-460, margin_high=1920)
        civic = dict(common, margin_low=-1800, margin_high=4830)
        self.assertGreater(fixers.compute_score(civic), fixers.compute_score(jazz))
        self.assertNotEqual(fixers.compute_score(jazz), 7.0)

    def test_missing_figures_fall_back_and_never_raise(self):
        # only margin_low known -> it is the profit: $2000 / 10 h = $200/h -> half of 75
        d = {"verdict": "consider", "margin_low": 2000}
        self.assertEqual(fixers.compute_score(d), 37.5)
        self.assertEqual(fixers.compute_score({}), 0.0)
        self.assertEqual(fixers.compute_score(None), 0.0)

    def test_is_match(self):
        self.assertTrue(fixers.compute_is_match({"verdict": "consider"}))
        self.assertTrue(fixers.compute_is_match({"verdict": "strong_buy"}))
        self.assertFalse(fixers.compute_is_match({"verdict": "pass"}))
        self.assertFalse(fixers.compute_is_match({}))


from facebook_scraper import pricing as _real_pricing   # noqa: E402
# The real title parsing, for the fake pricing modules below.
IDENTITY = {n: getattr(_real_pricing, n) for n in
            ("listing_identity", "model_tokens", "canonical_model_key")}

# What the job tests price their cars against by default: a car with no
# comparables is never a prospect (fixer_rules.unpriced), so without these
# every sample car would be ruled out before the email.
PRICED = {"n": 7, "median": 7500.0, "p25": 6800.0, "p75": 8200.0, "est_sold_median": 7000.0,
          "confidence": "medium", "year_window": 2, "method": "m", "comparable_ids": ["c"]}


class Comps(Base):
    EST = {"n": 7, "median": 7500.0, "p25": 6800.0, "p75": 8200.0, "est_sold_median": 7000.0,
           "confidence": "medium", "year_window": 2, "method": "m", "comparable_ids": ["1"],
           "make": "Toyota", "model": "Camry", "year": 2005}

    def pricing(self, est):
        return SimpleNamespace(ensure_comps=mock.Mock(), ensure_sold_comps=mock.Mock(),
                               estimate_resale=mock.Mock(return_value=est), **IDENTITY)

    def test_comps_reach_the_prompt(self):
        row = self.add("1")
        pricing = self.pricing(dict(self.EST))
        with mock.patch.object(fixers, "_load_pricing", return_value=pricing):
            est = fixers.get_comps(row)
        # The year must be passed: without it ensure_comps judges "enough
        # comparables" across every year of the model, and skips searching for a
        # car whose own year has none.
        pricing.ensure_sold_comps.assert_called_once_with("Toyota", "camry")
        pricing.ensure_comps.assert_called_once_with("Toyota", "camry", row.year,
                                                     state="QLD")
        self.assertEqual(pricing.estimate_resale.call_args.kwargs,
                         {"state": "QLD", "exclude_fb_id": "1"})
        prompt = fixers.build_prompt(row, est)
        self.assertIn("7 comparable clean listings in QLD", prompt)
        self.assertIn("median $7,500 (IQR $6,800-$8,200)", prompt)
        self.assertIn("about $7,000", prompt)

    def test_the_prompt_leads_with_the_brisbane_price_and_shows_the_national_one(self):
        row = self.add("1")
        est = dict(self.EST, scope="Brisbane 3 + QLD 4 + interstate 9 (x0.96)",
                   tiers={"home": 3, "state": 4, "interstate": 9},
                   national={"n": 16, "median": 6900.0, "p25": 6000.0, "p75": 7600.0,
                             "est_sold_median": 6417.0})
        prompt = fixers.build_prompt(row, est)
        self.assertIn("BRISBANE PRICE", prompt)
        self.assertIn("Brisbane 3 + QLD 4 + interstate 9 (x0.96)", prompt)
        self.assertIn("median $7,500 (IQR $6,800-$8,200)", prompt)
        self.assertIn("NATIONAL price", prompt)
        self.assertIn("median of $6,900", prompt)

    def test_the_digest_shows_both_prices(self):
        row = self.add("1")
        analysis_row = ListingAnalysis(
            listing_id="1", kind=fixers.KIND, status="ok", is_match=True, score=70.0,
            result_json=json.dumps({"resale_basis": "comparables", "verdict": "consider",
                                    "summary": "s", "resale_low": 7000, "resale_high": 8000,
                                    "_computed": {"comps_n": 16, "comps_median": 7500.0,
                                                  "comps_national_median": 6900.0,
                                                  "comps_scope": "Brisbane 3 + QLD 4 (x0.96)",
                                                  "margin_low": 100, "margin_high": 900}}))
        db.session.add(analysis_row)
        db.session.commit()
        _, html, text = fixers.build_digest([analysis_row], [])
        self.assertIn("Brisbane $7,500, national $6,900 (Brisbane 3 + QLD 4 (x0.96))", text)
        self.assertIn("Market price", html)

    def test_no_sold_search_for_a_car_without_prices(self):
        row = self.add("1")
        pricing = self.pricing({"n": 0, "confidence": "none"})
        with mock.patch.object(fixers, "_load_pricing", return_value=pricing):
            self.assertIsNone(fixers.get_comps(row))
        pricing.ensure_sold_comps.assert_not_called()
        pricing = self.pricing(dict(self.EST))
        pricing.ensure_sold_comps.return_value = {"searched": True, "new": 3}
        with mock.patch.object(fixers, "_load_pricing", return_value=pricing):
            self.assertIsNotNone(fixers.get_comps(row))
        self.assertEqual(pricing.estimate_resale.call_count, 2)   # re-priced with the sold data

    def test_no_comps_demands_a_wide_range(self):
        row = self.add("1")
        for pricing in (None, self.pricing({"n": 0, "confidence": "none"}),
                        self.pricing(dict(self.EST, n=0)),
                        SimpleNamespace(ensure_comps=mock.Mock(side_effect=RuntimeError("boom")),
                                        estimate_resale=mock.Mock(), **IDENTITY)):
            with mock.patch.object(fixers, "_load_pricing", return_value=pricing):
                self.assertIsNone(fixers.get_comps(row))
        prompt = fixers.build_prompt(row, None)
        self.assertIn("WIDE resale range", prompt)
        self.assertIn("NO market data", prompt)

    def test_prompt_context(self):
        row = self.add("1", seller_ratings_private=True, odometer_km=210000,
                       seller_join_time=utcnow() - timedelta(days=400),
                       posted_at=utcnow() - timedelta(days=3))
        prompt = fixers.build_prompt(row, None)
        for needle in ("handy home mechanic", "private is NOT a bad sign", "210,000 km",
                       "WOVI", "1,234", "difficulty", "Runs rough, needs a service."):
            self.assertIn(needle, prompt)
        self.assertIn("3 days ago", prompt)


# ── The job ───────────────────────────────────────────────────────────────────
def analysis(**kw):
    d = {"fault_summary": "rough idle", "repairs": [{"item": "coil", "parts_cost_low": 50,
         "parts_cost_high": 120, "difficulty": "diy"}], "repair_cost_low": 50,
         "repair_cost_high": 150, "resale_low": 5000, "resale_high": 6000,
         "resale_basis": "comparables", "margin_low": 1, "margin_high": 2,
         "hidden_damage_risk": "low", "trust_flags": [], "red_flags": [],
         "verdict": "strong_buy", "summary": "good", "confidence": "medium"}
    d.update(kw)
    return {"ok": True, "data": d, "error": None, "cost_usd": 0.1, "duration_ms": 1,
            "raw_session_id": "s"}


class Job(Base):
    def run_job(self, outcomes, est=PRICED, fetch=None):
        calls = []

        def fake(prompt, photos, schema, **kw):
            calls.append(prompt)
            return outcomes.pop(0)

        fetch = fetch or mock.Mock(return_value=({"is_sold": False}, False))
        with mock.patch.object(galleries_mod, "enrich", return_value=True), \
                mock.patch.object(galleries_mod, "prepare_photos", return_value=[]), \
                mock.patch.object(fixers, "get_comps", return_value=est), \
                mock.patch.object(claude_cli, "analyse", fake), \
                mock.patch.object(fixers.detail, "fetch_detail", fetch), \
                mock.patch.dict(os.environ, {"FIXER_MAX_PER_RUN": "2",
                                             "FIXER_OVERFLOW_MAX_PER_RUN": "0",
                                             "FIXER_AUCTION_OVERFLOW_MAX_PER_RUN": "0"}):
            return fixers.main(), calls

    def test_out_of_time_stops_analysing_but_still_emails(self):
        self.add("first", "2005 Toyota Camry", price_amount=2000.0)
        self.add("second", "2006 Toyota Camry", price_amount=2000.0)
        with mock.patch.dict(os.environ, {"FIXER_RUN_MINUTES": "1"}),                 mock.patch.object(fixers, "_out_of_time",
                                  side_effect=[False, True, True, True, True]):
            stats, calls = self.run_job([analysis(), analysis()])
        self.assertEqual(len(calls), 1)                      # the second waits
        self.assertEqual(stats["emailed_new"], 1)            # the first still goes out
        self.assertIsNone(fixers._deadline)                  # cleared after the run

    def test_the_deadline_is_counted_from_the_start(self):
        stats = {}
        fixers._deadline = fixers.utcnow() - timedelta(seconds=1)
        try:
            self.assertTrue(fixers._out_of_time(stats))
        finally:
            fixers._deadline = None
        self.assertTrue(stats["out_of_time"])
        self.assertFalse(fixers._out_of_time({}))            # no run, no deadline

    def test_a_car_with_no_real_prices_waits_unanalysed(self):
        self.add("unpriced", "2005 Toyota Camry", price_amount=2000.0)
        stats, calls = self.run_job([], est=None)
        self.assertEqual(calls, [])                          # no model call, no guess
        self.assertEqual((stats["analysed"], stats["no_prices"]), (0, 1))
        self.assertEqual(ListingAnalysis.query.count(), 0)
        self.assertIn("unpriced", [l.fb_id for l in fixers.find_candidates()])
        stats, calls = self.run_job([analysis()])            # its prices turned up
        self.assertEqual((stats["analysed"], len(calls)), (1, 1))

    def test_newest_first_then_pre_score(self):
        now = utcnow()
        self.add("old_cheap", "2005 Toyota Camry", price_amount=500.0,
                 first_seen_at=now - timedelta(days=2))
        self.add("new_dear", "2005 Toyota Camry", price_amount=5500.0, first_seen_at=now)
        self.add("posted_yesterday", "2005 Toyota Camry", price_amount=500.0,
                 first_seen_at=now, posted_at=now - timedelta(days=1))
        self.add("new_cheap", "2005 Toyota Camry", price_amount=900.0, first_seen_at=now)
        self.assertEqual([l.fb_id for l in fixers.find_candidates()],
                         ["new_cheap", "new_dear", "posted_yesterday", "old_cheap"])

    def test_cap_ranking_email_and_second_run(self):
        same = utcnow()          # same age, so the pre-score decides
        self.add("cheap", "2005 Toyota Camry cheap", price_amount=500.0, first_seen_at=same)
        self.add("mid", "2005 Toyota Camry mid", price_amount=3000.0, first_seen_at=same)
        self.add("dear", "2005 Toyota Camry dear", price_amount=5500.0, first_seen_at=same)
        stats, calls = self.run_job([analysis(), analysis(verdict="pass")],
                                    est={"n": 5, "median": 6000, "confidence": "medium",
                                         "p25": 5000, "p75": 7000})
        self.assertEqual(len(calls), 2)                      # cap respected, one call each
        self.assertIn("cheap", calls[0])                      # best pre-score first
        self.assertEqual((stats["analysed"], stats["new_matches"], stats["emailed_new"]), (2, 1, 1))
        rows = {r.listing_id: r for r in ListingAnalysis.query.all()}
        self.assertTrue(rows["cheap"].is_match)
        self.assertFalse(rows["mid"].is_match)
        self.assertIsNotNone(rows["cheap"].notified_at)
        self.assertIsNone(rows["mid"].notified_at)
        self.assertEqual(json.loads(rows["cheap"].result_json)["_computed"]["comps_n"], 5)
        files = sorted(os.listdir(self.outbox))
        self.assertEqual(len(files), 2)
        body = open(os.path.join(self.outbox, files[0]), encoding="utf-8").read()
        self.assertIn("2005 Toyota Camry cheap", body)
        self.assertIn("comparables, n=5", body)
        self.assertNotIn("Still available", body)

        # Second run: only "dear" is left; the shortlisted car was rechecked
        # and is listed as still available. A new match makes a new email.
        stats, calls = self.run_job([analysis(resale_low=9000, resale_high=10000)])
        self.assertEqual(stats["recheck"]["checked"], 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(os.listdir(self.outbox)), 4)
        texts = [open(os.path.join(self.outbox, f), encoding="utf-8").read()
                 for f in os.listdir(self.outbox) if f.endswith(".txt")]
        self.assertEqual(sum("Still available from earlier" in t for t in texts), 1)

    def test_no_new_prospects_no_email(self):
        stats, _ = self.run_job([])
        self.assertEqual(stats["emailed_new"], 0)
        self.assertFalse(os.path.exists(self.outbox))

    def test_errors_are_recorded_and_retried(self):
        self.add("a")
        bad = {"ok": False, "data": None, "error": "boom", "cost_usd": None,
               "duration_ms": None, "raw_session_id": None}
        stats, _ = self.run_job([bad])
        self.assertEqual(stats["errors"], 1)
        row = ListingAnalysis.query.one()
        self.assertEqual((row.status, row.attempts, row.is_match), ("error", 1, False))
        self.run_job([analysis()])
        self.assertEqual(ListingAnalysis.query.one().attempts, 2)
        self.assertEqual(ListingAnalysis.query.one().status, "ok")

    def test_recheck_drops_gone_and_sold(self):
        for fb in ("gone", "sold", "live"):
            self.add(fb)
            db.session.add(ListingAnalysis(listing_id=fb, kind=fixers.KIND, status="ok",
                                           is_match=True, score=50.0, notified_at=utcnow()))
        db.session.commit()

        def fetch(fb_id):
            return {"gone": (None, True), "sold": ({"is_sold": True}, False),
                    "live": ({"is_sold": False, "price_amount": 1800.0}, False)}[fb_id]

        with mock.patch.object(fixers.detail, "fetch_detail", fetch):
            stats = fixers.recheck_shortlist()
        self.assertEqual((stats["checked"], stats["gone"], stats["sold"], stats["price_changes"]),
                         (3, 1, 1, 1))
        self.assertFalse(db.session.get(Listing, "gone").is_active)
        self.assertTrue(db.session.get(Listing, "sold").is_sold)
        self.assertEqual(db.session.get(Listing, "live").price_amount, 1800.0)
        # A failed fetch changes nothing.
        with mock.patch.object(fixers.detail, "fetch_detail", lambda fb: (None, False)):
            self.assertEqual(fixers.recheck_shortlist()["gone"], 0)
        self.assertTrue(db.session.get(Listing, "live").is_active)

    def test_a_car_that_sold_during_the_run_is_not_emailed(self):
        day_ago = utcnow() - timedelta(days=1)
        for fb, checked, notified in (("111", day_ago, None),        # sold since: dropped
                                      ("222", day_ago, None),        # still for sale
                                      ("333", utcnow(), None),       # checked just now: no fetch
                                      ("444", day_ago, utcnow())):   # emailed before, now gone
            self.add(fb, f"2005 Toyota Camry {fb}", detail_fetched_at=checked)
            db.session.add(ListingAnalysis(listing_id=fb, kind=fixers.KIND, status="ok",
                                           is_match=True, score=50.0, notified_at=notified,
                                           result_json=json.dumps(analysis()["data"])))
        db.session.commit()
        pages = {"111": ({"is_sold": True}, False), "222": ({"is_sold": False}, False),
                 "444": (None, True)}
        fetch = mock.Mock(side_effect=lambda fb: pages[fb])
        with mock.patch.object(fixers.detail, "fetch_detail", fetch),                 mock.patch.dict(os.environ, {"FB_CONFIRM_MAX_AGE_HOURS": "2"}):
            mail = fixers.notify_pending()
        self.assertEqual(sorted(c.args[0] for c in fetch.call_args_list), ["111", "222", "444"])
        self.assertEqual((mail["new"], mail["still"]), (2, 0))
        self.assertTrue(db.session.get(Listing, "111").is_sold)
        self.assertFalse(db.session.get(Listing, "444").is_active)
        self.assertIsNone(ListingAnalysis.query.filter_by(listing_id="111").one().notified_at)
        text = next(open(os.path.join(self.outbox, f), encoding="utf-8").read()
                    for f in os.listdir(self.outbox) if f.endswith(".txt"))
        self.assertNotIn("Camry 111", text)
        self.assertNotIn("Camry 444", text)

    def test_a_price_changed_to_a_fake_one_leaves_the_email(self):
        for fb, notified in (("old", utcnow()), ("unsent", None), ("real", utcnow())):
            self.add(fb, f"2005 Toyota Camry {fb}", price_amount=1500.0)
            db.session.add(ListingAnalysis(listing_id=fb, kind=fixers.KIND, status="ok",
                                           is_match=True, score=50.0, notified_at=notified,
                                           result_json=json.dumps(analysis()["data"])))
        db.session.commit()
        fake = {"old": 1234.0, "unsent": 1243.0, "real": 1500.0}
        with mock.patch.object(fixers.detail, "fetch_detail",
                               lambda fb: ({"is_sold": False, "price_amount": fake[fb]}, False)):
            fixers.recheck_shortlist()
        self.assertTrue(db.session.get(Listing, "old").price_is_placeholder)
        self.assertEqual(fixers.notify_pending()["new"], 0)
        self.assertIsNone(ListingAnalysis.query.filter_by(listing_id="unsent").one().notified_at)

        # The seller puts the real price back: it is emailed then, and the one
        # still on a fake price is not listed as available.
        fake["unsent"] = 1800.0
        with mock.patch.object(fixers.detail, "fetch_detail",
                               lambda fb: ({"is_sold": False, "price_amount": fake[fb]}, False)):
            fixers.recheck_shortlist()
        mail = fixers.notify_pending()
        self.assertEqual((mail["new"], mail["still"]), (1, 1))

    def test_low_scores_are_never_emailed(self):
        for fb, score, notified in (("at", 45.0, None), ("under", 44.9, None),
                                    ("old_low", 30.0, utcnow()), ("old_ok", 60.0, utcnow())):
            self.add(fb)
            db.session.add(ListingAnalysis(listing_id=fb, kind=fixers.KIND, status="ok",
                                           is_match=True, score=score, notified_at=notified,
                                           result_json=json.dumps(analysis()["data"])))
        db.session.commit()
        with mock.patch.object(fixers.detail, "fetch_detail", lambda fb: ({}, False)):
            self.assertEqual(fixers.recheck_shortlist()["checked"], 2)
        mail = fixers.notify_pending()
        self.assertEqual((mail["new"], mail["still"]), (1, 1))
        self.assertIsNone(ListingAnalysis.query.filter_by(listing_id="under").one().notified_at)
        with mock.patch.dict(os.environ, {"FIXER_MIN_SCORE": "10"}):
            self.assertEqual(fixers.notify_pending()["new"], 1)

    def test_the_model_judges_dummy_prices_and_unsure_is_included(self):
        same = utcnow()          # same age, so the pre-score sets the call order
        for fb, price in (("dummy", 999.0), ("unsure", 1000.0)):
            self.add(fb, f"2005 Toyota Camry {fb}", price_amount=price, first_seen_at=same)
        stats, calls = self.run_job([analysis(dummy_price="dummy", dummy_price_reason="swap ad"),
                                     analysis(dummy_price="unsure", dummy_price_reason="odd and low")])
        self.assertIn("dummy_price", calls[0])
        self.assertEqual((stats["analysed"], stats["emailed_new"]), (2, 1))
        text = next(open(os.path.join(self.outbox, f), encoding="utf-8").read()
                    for f in os.listdir(self.outbox) if f.endswith(".txt"))
        self.assertIn("Camry unsure", text)
        self.assertIn("may not be the real price: odd and low", text)
        self.assertNotIn("Camry dummy", text)
        # Not judged again at the same price; judged again once it changes.
        self.assertEqual(fixers.find_candidates(), [])
        db.session.get(Listing, "dummy").price_amount = 3500.0
        db.session.commit()
        self.assertEqual([l.fb_id for l in fixers.find_candidates()], ["dummy"])

    def test_auction_lots_are_not_asked_about_a_price(self):
        self.assertNotIn("dummy_price", fixers.SCHEMA["properties"])
        self.assertIn("dummy_price", fixers.FB_SCHEMA["required"])

    def test_recheck_cap(self):
        for i in range(5):
            self.add(f"l{i}")
            db.session.add(ListingAnalysis(listing_id=f"l{i}", kind=fixers.KIND, status="ok",
                                           is_match=True, score=50.0, notified_at=utcnow()))
        db.session.commit()
        with mock.patch.dict(os.environ, {"FIXER_RECHECK_MAX": "2"}), \
                mock.patch.object(fixers.detail, "fetch_detail", lambda fb: ({}, False)):
            self.assertEqual(fixers.recheck_shortlist()["checked"], 2)


from facebook_scraper.analysis import galleries as galleries_mod   # noqa: E402

if __name__ == "__main__":
    unittest.main()
