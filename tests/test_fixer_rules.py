"""The owner's fixer rules (analysis/fixer_rules.py): profit for the work,
brand, his limits, known weak spots; plus the email's score line and cover
photo, and the re-score of stored analyses."""
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from facebook_scraper.analysis import claude_cli, fixer_rules, fixers
from facebook_scraper.db_instance import db
from facebook_scraper.models import Listing, ListingAnalysis, utcnow
from facebook_scraper.notify import mailer, photos
from facebook_scraper.tests import test_fixers


def car(make="Toyota", model="Corolla", year=2012, transmission="Automatic", title=None):
    return SimpleNamespace(make=make, model=model, year=year, transmission=transmission,
                           title=title or f"{year} {make} {model}", description="")


def data(**kw):
    d = {"fault_summary": "", "repairs": [], "hidden_damage_risk": "medium",
         "resale_basis": "comparables", "job_type": "bolt_on", "job_count": 1,
         "work_hours_low": 2, "work_hours_high": 4}
    d.update(kw)
    return d


def rate(d, listing=None, profit=1500.0):
    return fixer_rules.score(d, profit, listing if listing is not None else car())


class ProfitForWork(unittest.TestCase):
    def test_battery_corolla_beats_a_ten_job_lancer(self):
        corolla = rate(data(job_type="paperwork", work_hours_low=0.5, work_hours_high=1),
                       car(), profit=1000)
        lancer = rate(data(job_type="bolt_on", job_count=10, work_hours_low=10,
                           work_hours_high=20), car("Mitsubishi", "Lancer"), profit=1500)
        self.assertGreater(corolla[0], lancer[0] + 25)
        self.assertEqual(corolla[1]["rate"], 211)          # $1000 / (0.75 + 4) h
        self.assertEqual(lancer[1]["hours"], 33.0)         # 15 h + 2 h for each of 9 more jobs

    def test_little_profit_is_damped_whatever_the_rate(self):
        quick_small = rate(data(job_type="paperwork", work_hours_low=0, work_hours_high=1),
                           profit=300)
        self.assertLess(quick_small[0], 50)


class Brand(unittest.TestCase):
    def test_other_makes_cost_points_but_are_not_excluded(self):
        jap, _ = rate(data())
        holden, parts = rate(data(), car("Holden", "Commodore"))
        self.assertEqual(jap - holden, 20)
        self.assertIsNone(parts["out"])
        self.assertIn("Holden: -20", parts["notes"])
        great_deal, _ = rate(data(hidden_damage_risk="low"), car("Holden", "Commodore"),
                             profit=5000)
        self.assertGreaterEqual(great_deal, 60)            # a real deal still gets through

    def test_the_default_cut_is_55(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("FIXER_MIN_SCORE", None)
            self.assertEqual(fixers.min_score(), 55.0)

    def test_a_better_rate_always_ranks_higher(self):
        scores = [rate(data(), profit=p)[0] for p in (1500, 3000, 6000, 12000)]
        self.assertEqual(scores, sorted(set(scores)))      # no cap where they all tie

    def test_bmw_from_2009_counts_as_preferred(self):
        self.assertTrue(fixer_rules.is_preferred(car("BMW", "3 Series", 2010)))
        self.assertFalse(fixer_rules.is_preferred(car("BMW", "3 Series", 2006)))
        self.assertTrue(fixer_rules.is_preferred(car("Lexus", "IS250")))
        self.assertFalse(fixer_rules.is_preferred(car("Hyundai", "i30")))


class Limits(unittest.TestCase):
    def out(self, d, listing=None):
        return rate(d, listing)[1]["out"]

    def test_inside_the_engine_or_gearbox_is_out(self):
        for job in ("engine_internal", "engine_replacement", "transmission_internal"):
            self.assertTrue(self.out(data(job_type=job)), job)
            self.assertEqual(rate(data(job_type=job))[0], 0.0)
        for job in ("clutch", "engine_top_end", "bolt_on", "transmission_replacement"):
            self.assertIsNone(self.out(data(job_type=job)), job)

    def test_head_gasket_only_on_toyota_or_honda(self):
        hg = data(job_type="engine_top_end", fault_summary="Leaking head gasket")
        self.assertIsNone(self.out(hg, car("Toyota", "Camry")))
        self.assertIsNone(self.out(hg, car("Honda", "Civic")))
        self.assertIn("Subaru", self.out(hg, car("Subaru", "Forester", 2009)))
        self.assertIn("Mazda", self.out(hg, car("Mazda", "3")))

    def test_new_cars_simple_jobs_only(self):
        self.assertIsNone(self.out(data(job_type="bolt_on"), car(year=2020)))
        self.assertIn("2020", self.out(data(job_type="clutch"), car(year=2020)))
        self.assertIsNone(self.out(data(job_type="clutch"), car(year=2018)))

    def test_motorbikes_are_out(self):
        bike = car("Honda", "cbr1100xx", 1999, title="1999 Honda cbr1100xx super blackbird")
        self.assertIn("motorbike", self.out(data(), bike))
        self.assertIn("motorbike", self.out(data(), car("Suzuki", "GSX-R750", 2008)))
        self.assertIn("motorbike", self.out(data(), car("BMW", "R1200GS", 2012)))
        for ok in (car("Honda", "CR-V"), car("Honda", "Civic"), car("Suzuki", "Swift"),
                   car("BMW", "X5", 2012), car("Honda", "HR-V")):
            self.assertIsNone(self.out(data(), ok), ok.model)

    def test_rotaries_are_always_out(self):
        self.assertIn("rotary", self.out(data(job_type="paperwork"), car("Mazda", "RX-8", 2006)))
        self.assertIsNone(self.out(data(), car("Mazda", "Mazda3", 2012)))

    def test_unknown_cause_costs_15(self):
        known, _ = rate(data(job_type="electrical"))
        unknown, parts = rate(data(job_type="unknown_cause"))
        self.assertEqual(known - unknown, 15)
        self.assertIn("cause unknown: -15", parts["notes"])


class MarketPrices(unittest.TestCase):
    def test_no_comparables_is_not_a_prospect(self):
        self.assertIsNone(rate(data())[1]["out"])
        guess = rate(data(resale_basis="model_estimate"))
        self.assertEqual(guess[0], 0.0)
        self.assertIn("guess", guess[1]["out"])
        # The code's own count wins over the model saying "comparables".
        none_found = rate(data(_computed={"comps_n": 0}))
        self.assertIn("guess", none_found[1]["out"])
        self.assertIsNone(rate(data(_computed={"comps_n": 9}))[1]["out"])

    def test_comparables_are_looked_up_by_the_title_model(self):
        def ident(title, make=None, model=None):
            return fixers.comps_identity(SimpleNamespace(title=title, make=make, model=model,
                                                         description=""))
        # A search result: a title and no model field (most listings).
        self.assertEqual(ident("2001 BMW 5 Series"), ("BMW", "5 series"))
        self.assertEqual(ident("2005 Holden Crewman"), ("Holden", "crewman"))
        self.assertEqual(ident("WRECKING 2011 SUBARU TRIBECA FOR PARTS", "Subaru"),
                         ("Subaru", "tribeca"))
        # Facebook's model field, cut to the model's name.
        self.assertEqual(ident("2005 Lexus RX330 Auto", "Lexus", "rx330 auto"), ("Lexus", "rx330"))
        self.assertEqual(ident("x", "Subaru", "tribeca 4x4 luxury model (top of the range)"),
                         ("Subaru", "tribeca"))
        self.assertEqual(ident("2012 Hyundai Santa Fe Elite"), ("Hyundai", "santa fe"))
        self.assertEqual(ident("2010 Mazda Mazda2", "Mazda", "Mazda2"), ("Mazda", "2"))


class WeakSpots(unittest.TestCase):
    def out(self, fault, listing):
        return rate(data(fault_summary=fault), listing)[1]["out"]

    def test_nissan_cvt_only_when_the_fault_is_the_gearbox_of_an_auto(self):
        xtrail = car("Nissan", "X-Trail", 2015)
        self.assertIn("CVT", self.out("CVT slipping and shudder", xtrail))
        self.assertIsNone(self.out("needs a new alternator", xtrail))
        self.assertIsNone(self.out("gearbox noise", car("Nissan", "X-Trail", 2015, "Manual")))

    def test_navara_chain_hilux_injectors_mazda_diesel_bmw_chain(self):
        self.assertIn("YD25", self.out("timing chain rattle on cold start",
                                       car("Nissan", "Navara", 2010)))
        self.assertIsNone(self.out("timing chain rattle", car("Nissan", "Navara", 2020)))
        self.assertIn("D-4D", self.out("one injector knocking", car("Toyota", "Hilux", 2008)))
        self.assertIn("SkyActiv", self.out("DPF light on", car("Mazda", "CX-5", 2014)))
        self.assertIn("BMW", self.out("timing chain noise", car("BMW", "320d", 2010)))
        self.assertIn("Mitsubishi", self.out("CVT judder", car("Mitsubishi", "Outlander", 2014)))

    def test_routine_repairs_are_not_read_as_the_fault(self):
        d = data(fault_summary="Needs a battery",
                 repairs=[{"item": "Safety certificate", "basis": "routine",
                           "evidence": "transmission checked"}])
        self.assertIsNone(rate(d, car("Nissan", "X-Trail", 2015))[1]["out"])


class EmailAndRescore(test_fixers.Base):
    def analysed(self, fb_id, make="Toyota", model="Corolla", **over):
        listing = self.add(fb_id, f"2012 {make} {model}", make=make, model=model, year=2012,
                           price_amount=2000.0)
        d = test_fixers.analysis(resale_low=4000, resale_high=4500, **over)["data"]
        row = ListingAnalysis(listing_id=fb_id, kind=fixers.KIND, status="ok", is_match=True,
                              score=10.0, result_json=json.dumps(d))
        db.session.add(row)
        db.session.commit()
        return listing, row

    def test_backfill_then_rescore_with_brand(self):
        self.analysed("j")
        self.analysed("h", "Holden", "Cruze")
        calls = []

        def fake(prompt, photos_, schema, **kw):
            calls.append((kw.get("model"), schema is fixers.BACKFILL_SCHEMA, len(photos_)))
            return {"ok": True, "data": {"job_type": "paperwork", "job_count": 1,
                                         "work_hours_low": 1, "work_hours_high": 2},
                    "error": None, "cost_usd": 0.01}

        with mock.patch.object(claude_cli, "analyse", fake):
            stats = fixers.backfill_and_rescore()
        self.assertEqual((stats["backfilled"], stats["rescored"]), (2, 2))
        self.assertEqual(calls, [("claude-haiku-5-5", True, 0)] * 2)
        rows = {r.listing_id: r for r in ListingAnalysis.query.all()}
        self.assertEqual(rows["j"].result["job_type"], "paperwork")
        self.assertEqual(rows["j"].score - rows["h"].score, 20)
        # Done once: a second run asks nothing.
        with mock.patch.object(claude_cli, "analyse", side_effect=AssertionError("asked")):
            self.assertEqual(fixers.backfill_and_rescore()["backfilled"], 0)

    def test_email_shows_the_score_line_and_the_cover_photo(self):
        listing, row = self.analysed("p", job_type="paperwork", job_count=1,
                                     work_hours_low=1, work_hours_high=2)
        fixers.rescore_row(row)
        db.session.commit()
        line = fixers.score_line(row)
        self.assertIn("an hour", line)
        self.assertIn("paperwork", line)
        with mock.patch.object(photos, "cover_bytes", return_value=b"\xff\xd8jpeg"):
            out = fixers.notify_pending()
        self.assertTrue(out["emailed"])
        html_file = next(f for f in os.listdir(self.outbox) if f.endswith(".html"))
        html = open(os.path.join(self.outbox, html_file), encoding="utf-8").read()
        img = next(f for f in os.listdir(self.outbox) if f.endswith(".jpg"))
        self.assertIn(f"src='{img}'", html)                # cid rewritten for the preview
        self.assertEqual(open(os.path.join(self.outbox, img), "rb").read(), b"\xff\xd8jpeg")

    def test_real_send_attaches_the_photo_inline(self):
        sent = {}

        class FakeSMTP:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def starttls(self): pass
            def login(self, *a): pass
            def send_message(self, msg): sent["msg"] = msg

        env = {"SMTP_HOST": "h", "MAIL_FROM": "a@b", "MAIL_TO": "c@d"}
        with mock.patch.dict(os.environ, env), mock.patch.object(mailer.smtplib, "SMTP", FakeSMTP):
            out = mailer.send("s", "<img src='cid:car-1@scraper'>", "t",
                              {"car-1@scraper": b"\xff\xd8jpeg"})
        self.assertTrue(out["sent"])
        parts = [p for p in sent["msg"].walk() if p.get_content_type() == "image/jpeg"]
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0]["Content-ID"], "<car-1@scraper>")

    def test_preview_writes_a_dry_run_with_the_old_scores(self):
        listing, row = self.analysed("pv", job_type="paperwork", job_count=1,
                                     work_hours_low=1, work_hours_high=2)
        fixers.rescore_row(row)
        db.session.commit()
        out = fixers.preview(10)
        self.assertEqual(out["facebook"], 1)
        self.assertEqual(out["rows"][0][1], 10.0)            # the score before these rules
        self.assertTrue(os.path.basename(out["paths"]["html"]).split("_", 1)[1].startswith("preview"))
        self.assertIsNone(row.notified_at)                   # nothing marked as sent

    def test_unregistered_car_pays_six_months_rego(self):
        listing, row = self.analysed("ur", job_type="paperwork", job_count=1,
                                     work_hours_low=1, work_hours_high=2)
        fixers.rescore_row(row)
        registered = (row.score, row.result["_computed"]["margin_low"])
        self.assertIsNone(row.result["_computed"]["rego"])
        listing.description = "Runs well, no rego, no RWC"
        fixers.rescore_row(row)
        comp = row.result["_computed"]
        self.assertEqual(comp["rego"], [450.0, 550.0])
        self.assertEqual(registered[1] - comp["margin_low"], 550)
        self.assertLess(row.score, registered[0])
        self.assertIn("unregistered: 6 months' rego counted", fixers.score_line(row))
        html, text = fixers._prospect_item(row)
        self.assertIn("Registration, 6 months' QLD rego with CTP: $450 to $550", text)
        self.assertIn("incl. rego", text)

    def test_rego_is_read_from_the_ad_or_the_analysis(self):
        reg = car()
        reg.description = "6 months rego, drives well"
        self.assertFalse(fixers.is_unregistered({}, reg))
        self.assertTrue(fixers.is_unregistered({"fault_summary": "The car has no rego"}, reg))
        unreg = car()
        unreg.description = "Unregistered, sold as is"
        self.assertTrue(fixers.is_unregistered({}, unreg))
        self.assertFalse(fixers.is_unregistered({}, car()))           # silent: assume registered
        self.assertTrue(fixers.is_unregistered({}, car(), auction=True))
        self.assertFalse(fixers.is_unregistered({"summary": "rego until June"}, car(),
                                                auction=True))
        # A repair item that already prices registration properly isn't doubled.
        priced = {"repairs": [{"item": "Registration 6 months", "parts_cost_low": 460,
                               "parts_cost_high": 560}]}
        self.assertEqual(fixers.rego_cost(priced, unreg), (0.0, 0.0))
        cheap = {"repairs": [{"item": "Safety cert and registration", "parts_cost_low": 150,
                              "parts_cost_high": 700}]}
        self.assertEqual(fixers.rego_cost(cheap, unreg), (450.0, 550.0))

    def test_no_photo_no_image(self):
        listing = self.add("np")
        self.assertIsNone(photos.attach({}, listing))
        self.assertIsNone(photos.attach(None, listing))


if __name__ == "__main__":
    unittest.main()
