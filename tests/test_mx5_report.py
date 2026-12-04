"""Facebook scope, the CLI envelope parser, and the MX-5 report's selection and
verdict logic. No network, no real database, and NO real `claude` calls: the CLI
is fed canned envelopes. Run from apps/ with

    python -m unittest discover -s facebook_scraper/tests -t .
"""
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

from facebook_scraper.analysis import claude_cli, mx5_parts
from facebook_scraper.db_instance import db
from facebook_scraper.models import (PARTS_CATEGORY_ID, VEHICLE_CATEGORY_ID, CarBrand,
                                     CarModel, Listing, ListingAnalysis, SearchCategory,
                                     SearchLocation, fb_category_ids_for, utcnow)
from facebook_scraper.notify import mailer
from facebook_scraper.scrapers.gql_client import build_variables
from facebook_scraper.tests.test_fixer_categories import make_app

TEMPLATE = json.dumps({"count": 24, "cursor": "x", "params": {
    "query": "", "filter_location_latitude": 0, "filter_location_longitude": 0,
    "filter_radius_km": 1, "filter_price_lower_bound": 0, "filter_price_upper_bound": 1,
    "commerce_search_and_rp_category_id": [], "commerce_enable_shipping": True}})


def variables(**kw):
    out = json.loads(build_variables(TEMPLATE, query="q", latitude=-27.0, longitude=153.0,
                                     radius_km=100, **kw))["params"]
    return out["commerce_search_and_rp_category_id"], out["commerce_enable_shipping"]


class FacebookScope(unittest.TestCase):
    def test_default_is_vehicles_without_shipping(self):
        self.assertEqual(variables(), ([VEHICLE_CATEGORY_ID], False))
        self.assertEqual(variables(category_ids=fb_category_ids_for("vehicles")),
                         ([VEHICLE_CATEGORY_ID], False))

    def test_parts_and_all_keep_shipping_enabled(self):
        self.assertEqual(variables(category_ids=fb_category_ids_for("vehicles_parts")),
                         ([VEHICLE_CATEGORY_ID, PARTS_CATEGORY_ID], True))
        self.assertEqual(variables(category_ids=fb_category_ids_for("all")), ([], True))

    def test_unknown_scope_falls_back_to_vehicles(self):
        self.assertEqual(fb_category_ids_for("nonsense"), [VEHICLE_CATEGORY_ID])
        self.assertEqual(fb_category_ids_for(None), [VEHICLE_CATEGORY_ID])


def good_result(**over):
    panel = {"available": "no", "is_blue": False, "fits_nb": "unknown", "evidence": ""}
    # A RED NB wreck: nothing wanted until a test adds it. (A blue one would
    # match on its own: see BlueNBDonor.)
    data = {"listing_type": "wrecking", "generation": "NB", "body_colour": "red",
            "is_blue": False,
            "parts": {"bonnet": dict(panel), "driver_front_guard": dict(panel),
                      "driver_door": dict(panel),
                      "soft_top": {"available": "no", "condition": "", "fits_nb": "unknown",
                                   "evidence": ""}},
            "summary": "s", "confidence": "high", "red_flags": []}
    data.update(over)
    return data


class Verdict(unittest.TestCase):
    def with_part(self, name, **kw):
        data = good_result()
        data["parts"][name].update(kw)
        return data

    def test_blue_panel_matches(self):
        for name in mx5_parts.BLUE_PANELS:
            self.assertTrue(mx5_parts.compute_is_match(
                self.with_part(name, available="yes", is_blue=True)), name)

    def test_panel_must_be_blue_and_available(self):
        self.assertFalse(mx5_parts.compute_is_match(
            self.with_part("bonnet", available="yes", is_blue=False)))
        self.assertFalse(mx5_parts.compute_is_match(
            self.with_part("bonnet", available="unknown", is_blue=True)))

    def test_part_judged_not_to_fit_nb_never_matches(self):
        # The first real run emailed a blue NA race bonnet the model said would not fit.
        self.assertFalse(mx5_parts.compute_is_match(
            self.with_part("bonnet", available="yes", is_blue=True, fits_nb="no")))
        self.assertFalse(mx5_parts.compute_is_match(
            self.with_part("soft_top", available="yes", fits_nb="no")))
        self.assertTrue(mx5_parts.compute_is_match(
            self.with_part("soft_top", available="yes", fits_nb="unknown")))

    def test_soft_top_colour_irrelevant(self):
        self.assertTrue(mx5_parts.compute_is_match(
            self.with_part("soft_top", available="yes")))

    def test_rating_enum_is_in_the_schema_for_every_part(self):
        for name, part in mx5_parts.SCHEMA["properties"]["parts"]["properties"].items():
            self.assertEqual(part["properties"]["condition_rating"]["enum"],
                             ["good", "fair", "poor", "unknown"], name)
            self.assertIn("condition_rating", part["required"], name)

    def test_poor_soft_top_never_matches(self):
        self.assertFalse(mx5_parts.compute_is_match(
            self.with_part("soft_top", available="yes", condition_rating="poor",
                           condition="torn cover, no latches")))

    def test_good_fair_unknown_soft_top_match(self):
        for rating in ("good", "fair", "unknown"):
            self.assertTrue(mx5_parts.compute_is_match(
                self.with_part("soft_top", available="yes", condition_rating=rating)), rating)

    def test_poor_blue_panel_does_not_match(self):
        self.assertFalse(mx5_parts.compute_is_match(
            self.with_part("bonnet", available="yes", is_blue=True, condition_rating="poor")))
        self.assertTrue(mx5_parts.compute_is_match(
            self.with_part("bonnet", available="yes", is_blue=True, condition_rating="fair")))

    def test_missing_or_odd_rating_is_tolerated_as_unknown(self):
        data = self.with_part("soft_top", available="yes")      # no rating at all
        self.assertTrue(mx5_parts.compute_is_match(data))
        data["parts"]["soft_top"]["condition_rating"] = "banana"
        self.assertTrue(mx5_parts.compute_is_match(data))
        self.assertIn("unknown", mx5_parts.wanted_parts_found(data)[0])

    def test_found_line_shows_rating_and_condition_text(self):
        found = mx5_parts.wanted_parts_found(self.with_part(
            "soft_top", available="yes", condition_rating="fair", condition="cloudy window"))
        self.assertEqual(found, ["Soft top (condition: fair - cloudy window)"])

    def test_prompts_tell_the_model_to_rate_the_soft_top_of_a_parted_out_car(self):
        listing = Listing(fb_id="x", title="Wrecking MX5", description="d")
        for prompt in (mx5_parts.build_prompt(listing), mx5_parts.build_auction_prompt(listing)):
            self.assertIn("parted out", prompt)
            self.assertIn("ANY colour", prompt)
            self.assertIn("condition_rating", prompt)
            self.assertIn("rear window", prompt)

    def test_not_mx5_never_matches(self):
        data = self.with_part("soft_top", available="yes")
        data["listing_type"] = "not_mx5"
        self.assertFalse(mx5_parts.compute_is_match(data))

    def test_nothing_wanted_and_malformed(self):
        self.assertFalse(mx5_parts.compute_is_match(good_result()))
        self.assertFalse(mx5_parts.compute_is_match({}))
        self.assertFalse(mx5_parts.compute_is_match({"parts": "yes"}))
        self.assertFalse(mx5_parts.compute_is_match(None))

    def test_model_supplied_boolean_is_ignored(self):
        data = good_result(is_match=True)           # an uninvited key
        self.assertFalse(mx5_parts.compute_is_match(data))


class BlueNBDonor(unittest.TestCase):
    """Every blue NB being wrecked or parted out matches, any shade, whatever
    panels or side are listed."""

    def test_blue_nb_wreck_or_parts_listing_matches_with_no_wanted_panel(self):
        for kind in ("wrecking", "parts_listing"):
            data = good_result(listing_type=kind, is_blue=True, body_colour="dark navy blue")
            self.assertTrue(mx5_parts.compute_is_match(data), kind)
            self.assertTrue(mx5_parts.wanted_parts_found(data)[0].startswith("Blue NB being"))

    def test_the_passenger_side_navy_panel_sale_matches(self):
        # The real listing that the driver's-side-only rule missed: an NB parts
        # sale with only LEFT-side dark navy panels, no wanted panel available.
        data = good_result(listing_type="parts_listing", is_blue=True,
                           body_colour="Mixed panels: red, black, dark navy blue and green")
        for name in mx5_parts.BLUE_PANELS:
            data["parts"][name].update(available="no", is_blue=False)
        self.assertTrue(mx5_parts.compute_is_match(data))

    def test_unknown_generation_counts_but_is_flagged(self):
        data = good_result(generation="unknown", is_blue=True)
        self.assertTrue(mx5_parts.compute_is_match(data))
        self.assertIn("generation unclear", mx5_parts.wanted_parts_found(data)[0])

    def test_other_generations_whole_cars_and_non_blue_do_not(self):
        for over in ({"generation": "NA"}, {"generation": "NC"}, {"listing_type": "whole_car"},
                     {"listing_type": "unclear"}, {"listing_type": "not_mx5"}, {"is_blue": False},
                     {"is_blue": "yes"}):
            data = good_result(is_blue=True)
            data.update(over)
            self.assertFalse(mx5_parts.compute_is_match(data), over)

    def test_prompt_says_any_shade_and_any_panel(self):
        listing = Listing(fb_id="1", title="t", source="facebook")
        prompt = mx5_parts.build_prompt(listing)
        self.assertIn("EVERY blue NB being wrecked or parted out", prompt)
        self.assertIn("any shade of blue", prompt)


class Envelope(unittest.TestCase):
    def test_success(self):
        env = {"type": "result", "subtype": "success", "is_error": False,
               "structured_output": good_result(), "total_cost_usd": 0.5,
               "duration_ms": 1234, "session_id": "abc", "num_turns": 3}
        out = claude_cli.parse_envelope(json.dumps(env))
        self.assertTrue(out["ok"])
        self.assertEqual(out["data"]["listing_type"], "wrecking")
        self.assertEqual((out["cost_usd"], out["duration_ms"], out["raw_session_id"]),
                         (0.5, 1234, "abc"))

    def test_noise_before_json_is_tolerated(self):
        env = {"subtype": "success", "is_error": False, "structured_output": {"a": 1}}
        self.assertTrue(claude_cli.parse_envelope("warning: x\n" + json.dumps(env))["ok"])

    def test_failures_never_raise(self):
        for stdout in ("", "not json", "[]", json.dumps({"is_error": True, "subtype": "error_max_turns"}),
                       json.dumps({"subtype": "success", "is_error": False, "result": "prose"})):
            out = claude_cli.parse_envelope(stdout)
            self.assertFalse(out["ok"], stdout)
            self.assertTrue(out["error"], stdout)

    def test_command_is_read_only_and_never_skips_permissions(self):
        cmd = claude_cli.build_command("claude", "p", {"type": "object"}, "m", ["/photos"])
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "Read")
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read")
        self.assertEqual(cmd[cmd.index("--add-dir") + 1], "/photos")

    def test_missing_binary_and_images_report_not_raise(self):
        with mock.patch.object(claude_cli, "claude_binary", return_value=None):
            self.assertFalse(claude_cli.analyse("p", [], {})["ok"])
        with mock.patch.object(claude_cli, "claude_binary", return_value="claude"):
            out = claude_cli.analyse("p", [os.path.join(HERE, "nope.jpg")], {})
            self.assertFalse(out["ok"])
            self.assertIn("missing", out["error"])

    def test_billing_credentials_are_stripped_from_the_child(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(kw["env"])
            seen["cwd"] = kw["cwd"]
            return mock.Mock(stdout=json.dumps({"subtype": "success", "is_error": False,
                                                "structured_output": {"a": 1}}),
                             stderr="", returncode=0)

        with mock.patch.object(claude_cli, "claude_binary", return_value="claude"), \
                mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-secret"}), \
                mock.patch.object(claude_cli.subprocess, "run", fake_run):
            self.assertTrue(claude_cli.analyse("p", [], {})["ok"])
        self.assertNotIn("ANTHROPIC_API_KEY", seen)
        self.assertEqual(seen["cwd"], claude_cli.WORKDIR)


class ReportBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.outbox = os.path.join(self.tmp, "outbox")
        patcher = mock.patch.object(mailer, "OUTBOX_DIR", self.outbox)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("SMTP_HOST", "MAIL_FROM", "MAIL_TO"):
            patcher = mock.patch.dict(os.environ)
            patcher.start()
            self.addCleanup(patcher.stop)
            os.environ.pop(key, None)

    def tearDown(self):
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def seed(self):
        brisbane = SearchLocation(name="Brisbane", latitude=-27.47, longitude=153.03)
        db.session.add(brisbane)
        db.session.flush()
        self.assertTrue(mx5_parts.setup_category()["created"])
        self.cat = SearchCategory.query.filter_by(name="MX-5 Parts").one()
        brand = CarBrand(name="Mazda")
        db.session.add(brand)
        db.session.flush()
        self.mx5 = CarModel(brand_id=brand.id, name="MX-5", search_term="mx-5")
        db.session.add(self.mx5)
        db.session.commit()

    def add(self, fb_id, title, **kw):
        defaults = dict(is_active=True, is_sold=False, location_state="QLD",
                        last_seen_at=utcnow(), first_seen_at=utcnow(),
                        location_text="Brisbane, QLD", formatted_price="A$100")
        defaults.update(kw)
        row = Listing(fb_id=fb_id, title=title, **defaults)
        db.session.add(row)
        db.session.commit()
        return row


class Setup(ReportBase):
    def test_idempotent_and_correct(self):
        self.seed()
        cat = self.cat
        self.assertEqual((cat.location.name, cat.radius_km, cat.fb_scope, cat.exclude_parts,
                          cat.min_price, cat.max_price, cat.enabled),
                         ("Brisbane", 100, "vehicles_parts", False, None, None, True))
        self.assertEqual(sorted(t.term for t in cat.searchable_terms), sorted(mx5_parts.SEARCH_TERMS))
        self.assertEqual(len(cat.terms), 10)
        self.assertFalse(mx5_parts.setup_category()["created"])
        self.assertEqual(SearchCategory.query.count(), 1)
        self.assertEqual(cat.fb_category_ids, [VEHICLE_CATEGORY_ID, PARTS_CATEGORY_ID])


class Candidates(ReportBase):
    def test_selection_rules(self):
        self.seed()
        old = utcnow() - timedelta(days=30)
        self.add("1", "NB MX5 bonnet", found_via_category_id=self.cat.id)       # yes
        self.add("2", "Mazda MX-5 2001", car_model_id=self.mx5.id)               # yes: model + Brisbane
        self.add("3", "Mazda MX-5 2001", car_model_id=self.mx5.id, location_state="NSW",
                 location_text="Sydney, NSW")                                    # no: NSW
        self.add("4", "Bonnet for Mazda 3", found_via_category_id=self.cat.id)   # no: not mx5 text
        self.add("5", "Spare bits", found_via_category_id=self.cat.id,
                 description="from a Miata I wrecked")                           # yes: description
        self.add("6", "MX5 door", found_via_category_id=self.cat.id, last_seen_at=old)   # stale
        self.add("7", "MX5 door", found_via_category_id=self.cat.id, is_sold=True)       # sold
        self.add("8", "MX5 door", found_via_category_id=self.cat.id, is_active=False)    # inactive
        self.add("9", "CX-5 parts", found_via_category_id=self.cat.id)           # \b stops cx-5
        self.add("10", "Eunos roadster soft top", found_via_category_id=self.cat.id)    # yes
        got = {l.fb_id for l in mx5_parts.find_candidates()}
        self.assertEqual(got, {"1", "2", "5", "10"})

    def test_retry_rules_and_cap(self):
        self.seed()
        for i in range(1, 6):
            self.add(str(i), f"MX5 part {i}", found_via_category_id=self.cat.id,
                     first_seen_at=utcnow() - timedelta(minutes=i))
        db.session.add_all([
            ListingAnalysis(listing_id="1", kind=mx5_parts.KIND, status="ok", attempts=1,
                            result_json='{"_analysis_version": %d}' % mx5_parts.ANALYSIS_VERSION),
            ListingAnalysis(listing_id="2", kind=mx5_parts.KIND, status="error", attempts=2),
            ListingAnalysis(listing_id="3", kind=mx5_parts.KIND, status="error", attempts=3),
            # a different report's row must not count
            ListingAnalysis(listing_id="4", kind="other", status="ok", attempts=1),
        ])
        db.session.commit()
        ids = [l.fb_id for l in mx5_parts.find_candidates()]
        self.assertEqual(ids, ["2", "4", "5"])             # newest first, 1 done, 3 gave up
        self.assertEqual([l.fb_id for l in mx5_parts.find_candidates(limit=2)], ["2", "4"])


class Reanalysis(ReportBase):
    def stored(self, listing_id, data, notified=False, **kw):
        row = ListingAnalysis(listing_id=listing_id, kind=mx5_parts.KIND, status="ok",
                              is_match=mx5_parts.compute_is_match(data),
                              result_json=json.dumps(data),
                              notified_at=utcnow() if notified else None, **kw)
        db.session.add(row)
        db.session.commit()
        return row

    def test_old_version_is_reanalysed_newest_first_within_cap(self):
        self.seed()
        for i in range(1, 5):
            self.add(str(i), f"MX5 part {i}", found_via_category_id=self.cat.id,
                     first_seen_at=utcnow() - timedelta(minutes=i))
        self.stored("1", good_result())                                       # v1: no stamp
        self.stored("2", dict(good_result(), _analysis_version=2))            # current
        self.stored("3", dict(good_result(), _analysis_version=1))            # old
        ids = [l.fb_id for l in mx5_parts.find_candidates()]
        self.assertEqual(ids, ["1", "3", "4"])
        self.assertEqual([l.fb_id for l in mx5_parts.find_candidates(limit=2)], ["1", "3"])

    def test_failed_reanalysis_keeps_old_answer_and_stops_after_max_attempts(self):
        self.seed()
        listing = self.add("1", "MX5 hood", found_via_category_id=self.cat.id)
        hit = good_result()
        hit["parts"]["soft_top"]["available"] = "yes"
        old = self.stored("1", hit, notified=True, attempts=1)
        for n in range(2):
            self.assertTrue(mx5_parts.needs_analysis(old))
            mx5_parts.record_analysis(listing, {"ok": False, "error": "boom"}, 0)
        row = ListingAnalysis.query.one()
        self.assertEqual((row.status, row.is_match, row.attempts), ("ok", True, 3))
        self.assertFalse(mx5_parts.needs_analysis(row))

    def test_success_stamps_version_and_is_not_redone(self):
        self.seed()
        listing = self.add("1", "MX5 hood", found_via_category_id=self.cat.id)
        row = mx5_parts.record_analysis(
            listing, {"ok": True, "data": good_result(), "error": None}, 0)
        self.assertEqual(row.result["_analysis_version"], mx5_parts.ANALYSIS_VERSION)
        self.assertFalse(mx5_parts.needs_analysis(row))

    def test_reanalysis_does_not_re_email_an_already_notified_listing(self):
        self.seed()
        self.add("1", "MX5 wrecker", found_via_category_id=self.cat.id,
                 first_seen_at=utcnow())
        self.add("2", "MX5 wrecker 2", found_via_category_id=self.cat.id,
                 first_seen_at=utcnow() - timedelta(minutes=1))
        self.add("3", "MX5 wrecker 3", found_via_category_id=self.cat.id,
                 first_seen_at=utcnow() - timedelta(minutes=2))
        top = good_result()
        top["parts"]["soft_top"].update(available="yes", fits_nb="yes", condition_rating="good")
        self.stored("1", top, notified=True)         # match, already emailed
        self.stored("2", good_result())              # not a match before
        self.stored("3", top, notified=True)         # emailed, now judged poor
        poor = good_result()
        poor["parts"]["soft_top"].update(available="yes", condition_rating="poor")
        ok = lambda d: {"ok": True, "data": d, "error": None, "cost_usd": 0,
                        "duration_ms": 1, "raw_session_id": "s"}
        calls = []
        outcomes = [ok(top), ok(top), ok(poor)]
        with mock.patch.object(mx5_parts, "prepare_photos", return_value=[]),                 mock.patch.object(claude_cli, "analyse",
                                  lambda *a, **k: calls.append(1) or outcomes.pop(0)),                 mock.patch.dict(os.environ, {"MX5_MAX_PER_RUN": "5"}):
            stats = mx5_parts.main()
        self.assertEqual((stats["analysed"], stats["emailed_matches"]), (3, 1))
        rows = {r.listing_id: r for r in ListingAnalysis.query.all()}
        self.assertTrue(rows["2"].is_match and rows["2"].notified_at is not None)   # newly emailed
        files = sorted(os.listdir(self.outbox))
        body = open(os.path.join(self.outbox, files[0]), encoding="utf-8").read()
        self.assertIn("MX5 wrecker 2", body)
        self.assertNotIn("MX5 wrecker 3", body)
        self.assertFalse(rows["3"].is_match)
        self.assertEqual(len(os.listdir(self.outbox)), 2)


class Skylines(ReportBase):
    # An R32-era car: possible R33s wait for their rating (test_skyline_r33).
    def sky(self, fb_id, title="1990 Nissan Skyline GTS-T", **kw):
        defaults = dict(fb_category_id=VEHICLE_CATEGORY_ID, location_state="NSW",
                        location_text="Sydney, NSW", year=1990, is_part=False,
                        first_seen_at=utcnow(), price_amount=20000.0)
        defaults.update(kw)
        return self.add(fb_id, title, **defaults)

    def names(self):
        return {r.listing_id for r in ListingAnalysis.query.filter_by(
            kind=mx5_parts.SKYLINE_KIND) if r.notified_at is None}

    def test_which_listings_count(self):
        self.sky("qld", location_state="QLD", location_text="Toowoomba, QLD")
        self.sky("nsw")
        self.sky("vic", location_state="VIC", location_text="Melbourne, VIC")
        self.sky("r33", "1994 Nissan R33 GTST", year=1994)
        self.sky("gtr32", "1991 Nissan GTR32 1000HP", year=1991)
        self.sky("noyear", "Nissan skyline", year=None)
        self.sky("wa", location_state="WA", location_text="Perth, WA")
        self.sky("v36", "2007 Nissan Skyline", year=2007)
        self.sky("part", is_part=True)
        self.sky("panel", fb_category_id="757715671026531")
        self.sky("wreck", "R33 Skyline wrecking")
        self.sky("van", "Skyline caravan", year=1990)
        self.sky("notnissan", "Yamaha R34", year=2000)
        self.sky("sold", is_sold=True)
        # "r33" and "noyear" could be R33s: they are emailed with a rating instead.
        self.assertEqual(mx5_parts.record_skylines(), 4)
        self.assertEqual(self.names(), {"qld", "nsw", "vic", "gtr32"})
        self.assertEqual(mx5_parts.record_skylines(), 0)

    def test_first_run_skips_old_news_later_runs_do_not(self):
        old = utcnow() - timedelta(days=10)
        self.sky("old", first_seen_at=old)
        self.sky("new")
        self.assertEqual(mx5_parts.record_skylines(), 1)
        self.assertEqual(self.names(), {"new"})
        self.sky("late", first_seen_at=old)             # e.g. the report was off for a week
        self.assertEqual(mx5_parts.record_skylines(), 1)
        self.assertEqual(self.names(), {"new", "late"})

    def test_emailed_once_and_alone(self):
        self.sky("a", "1990 Nissan Skyline", odometer_km=150000)
        self.sky("b", "1989 Nissan Skyline", price_amount=1234.0, price_is_placeholder=True,
                 location_state="VIC", location_text="Geelong, VIC", year=1989)
        mx5_parts.record_skylines()
        out = mx5_parts.notify_pending()
        self.assertEqual((out["matches"], out["skylines"], out["emailed"]), (0, 2, True))
        text = next(open(os.path.join(self.outbox, f), encoding="utf-8").read()
                    for f in os.listdir(self.outbox) if f.endswith(".txt"))
        for needle in ("Skylines: 2 new in QLD, NSW, VIC", "== New Skylines: NSW ==",
                       "== New Skylines: VIC ==", "150,000 km", "price on enquiry",
                       "not judged"):
            self.assertIn(needle, text)
        self.assertNotIn("AI model", text)
        self.assertEqual(mx5_parts.notify_pending()["skylines"], 0)


class RunAndEmail(ReportBase):
    def run_report(self, outcomes):
        """Run main() with canned CLI outcomes and no network."""
        calls = []

        def fake_analyse(prompt, photos, schema, **kw):
            calls.append((prompt, photos, schema))
            return outcomes.pop(0)

        with mock.patch.object(mx5_parts, "prepare_photos", return_value=[]), \
                mock.patch.object(claude_cli, "analyse", fake_analyse), \
                mock.patch.dict(os.environ, {"MX5_MAX_PER_RUN": "5"}):
            return mx5_parts.main(), calls

    def test_full_pass_with_dry_run_email(self):
        self.seed()
        self.add("1", "NB MX5 bonnet blue", found_via_category_id=self.cat.id,
                 first_seen_at=utcnow(), description="Genuine <b>blue</b> bonnet")
        self.add("2", "MX5 junk", found_via_category_id=self.cat.id,
                 first_seen_at=utcnow() - timedelta(minutes=1))
        self.add("3", "MX5 broken", found_via_category_id=self.cat.id,
                 first_seen_at=utcnow() - timedelta(minutes=2))
        hit = good_result()
        hit["parts"]["bonnet"].update(available="yes", is_blue=True, fits_nb="yes")
        hit["red_flags"] = ["price low"]
        ok = lambda d: {"ok": True, "data": d, "error": None, "cost_usd": 0.1,
                        "duration_ms": 1, "raw_session_id": "s"}
        stats, calls = self.run_report([ok(hit), ok(good_result()),
                                        {"ok": False, "data": None, "error": "boom",
                                         "cost_usd": None, "duration_ms": None,
                                         "raw_session_id": None}])
        self.assertEqual((stats["candidates"], stats["analysed"], stats["errors"],
                          stats["new_matches"], stats["emailed_matches"]), (3, 2, 1, 1, 1))
        self.assertEqual(len(calls), 3)                    # one call per listing
        self.assertIn("NB MX5 bonnet blue", calls[0][0])
        self.assertIn("RIGHT-hand drive", calls[0][0])
        rows = {r.listing_id: r for r in ListingAnalysis.query.all()}
        self.assertTrue(rows["1"].is_match and rows["1"].notified_at is not None)
        self.assertFalse(rows["2"].is_match)
        self.assertEqual((rows["3"].status, rows["3"].attempts, rows["3"].error), ("error", 1, "boom"))

        files = sorted(os.listdir(self.outbox))
        self.assertEqual([os.path.splitext(f)[1] for f in files], [".html", ".txt"])
        body = open(os.path.join(self.outbox, files[0]), encoding="utf-8").read()
        self.assertIn("NB MX5 bonnet blue", body)
        self.assertIn("https://www.facebook.com/marketplace/item/1/", body)
        self.assertIn("price low", body)
        self.assertNotIn("<b>blue</b>", body)              # description never injected

        # Second run: the error row is retried, the matched one is not re-emailed.
        stats, calls = self.run_report([ok(good_result())])
        self.assertEqual((stats["candidates"], stats["emailed_matches"]), (1, 0))
        self.assertEqual(ListingAnalysis.query.filter_by(listing_id="3").one().attempts, 2)
        self.assertEqual(len(os.listdir(self.outbox)), 2)  # no new email

    def test_no_matches_no_email(self):
        self.seed()
        self.add("1", "MX5 nothing", found_via_category_id=self.cat.id)
        stats, _ = self.run_report([{"ok": True, "data": good_result(), "error": None,
                                     "cost_usd": 0, "duration_ms": 1, "raw_session_id": "s"}])
        self.assertEqual(stats["emailed_matches"], 0)
        self.assertFalse(os.path.exists(self.outbox))

    def test_failed_send_leaves_matches_queued(self):
        self.seed()
        row = self.add("1", "MX5 hood", found_via_category_id=self.cat.id)
        hit = good_result()
        hit["parts"]["soft_top"]["available"] = "yes"
        db.session.add(ListingAnalysis(listing_id="1", kind=mx5_parts.KIND, status="ok",
                                       is_match=True, result_json=json.dumps(hit)))
        db.session.commit()
        with mock.patch.object(mailer, "send", return_value={"sent": False, "dry_run": False,
                                                              "paths": {}, "error": "smtp down"}):
            out = mx5_parts.notify_pending()
        self.assertFalse(out["emailed"])
        self.assertIsNone(ListingAnalysis.query.one().notified_at)

    def test_stored_answer_that_now_matches_is_emailed_once_without_a_cli_call(self):
        # Analysed under the old driver's-side-only rule: stored as no match.
        self.seed()
        self.add("1", "Mazda NB Mx5 Pannel Sale", found_via_category_id=self.cat.id)
        old = good_result(listing_type="parts_listing", is_blue=True,
                          body_colour="dark navy blue doors and guards")
        old[mx5_parts.VERSION_KEY] = mx5_parts.ANALYSIS_VERSION
        db.session.add(ListingAnalysis(listing_id="1", kind=mx5_parts.KIND, status="ok",
                                       attempts=1, is_match=False, result_json=json.dumps(old)))
        db.session.commit()

        stats, calls = self.run_report([])
        self.assertEqual(calls, [])                         # no CLI call
        self.assertEqual((stats["rescored_matches"], stats["emailed_matches"]), (1, 1))
        body = open(os.path.join(self.outbox, sorted(os.listdir(self.outbox))[0]),
                    encoding="utf-8").read()
        self.assertIn("Blue NB being parted out", body)

        stats, _ = self.run_report([])                      # never emailed twice
        self.assertEqual((stats["rescored_matches"], stats["emailed_matches"]), (0, 0))
        self.assertEqual(len(os.listdir(self.outbox)), 2)


class Mailer(unittest.TestCase):
    def test_unconfigured_is_dry_run_and_configured_does_not_log_password(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        env = {k: "" for k in ("SMTP_HOST", "MAIL_FROM", "MAIL_TO")}
        with mock.patch.object(mailer, "OUTBOX_DIR", tmp), mock.patch.dict(os.environ, env):
            self.assertFalse(mailer.is_configured())
            out = mailer.send("Hello World!", "<p>x</p>", "x")
            self.assertTrue(out["dry_run"] and not out["sent"])
            self.assertTrue(os.path.isfile(out["paths"]["html"]))
            self.assertIn("hello-world", out["paths"]["txt"])

        sent = {}

        class FakeSMTP:
            def __init__(self, host, port, timeout=None):
                sent["addr"] = (host, port)
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def starttls(self): sent["tls"] = True
            def login(self, u, p): sent["login"] = (u, p)
            def send_message(self, msg): sent["to"] = msg["To"]

        cfg = {"SMTP_HOST": "smtp.example", "SMTP_PORT": "2525", "SMTP_USER": "u",
               "SMTP_PASSWORD": "pw", "MAIL_FROM": "a@x", "MAIL_TO": "b@x, c@x"}
        with mock.patch.dict(os.environ, cfg), mock.patch.object(mailer.smtplib, "SMTP", FakeSMTP):
            out = mailer.send("s", "<p>x</p>", "x")
        self.assertTrue(out["sent"])
        self.assertEqual(sent["addr"], ("smtp.example", 2525))
        self.assertEqual((sent["tls"], sent["to"]), (True, "b@x, c@x"))


if __name__ == "__main__":
    unittest.main()
