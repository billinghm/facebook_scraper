"""The Verdicts page and the verdict on a listing's own page."""
import json
import os
import sys
import unittest
from datetime import timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from facebook_scraper.analysis import fixers, verdicts
from facebook_scraper.db_instance import db
from facebook_scraper.models import ListingAnalysis, utcnow
from facebook_scraper.tests.test_fixers import Base


def answer(verdict="consider", **kw):
    return {"verdict": verdict, "fault_summary": "Flat battery", "summary": "Cheap fix.", "job_type": "bolt_on",
            "job_count": 1, "work_hours_low": 2, "work_hours_high": 4, "repair_cost_low": 150, "repair_cost_high": 250,
            "resale_low": 4000, "resale_high": 5000, "resale_basis": "comparables", "margin_low": 0, "margin_high": 0,
            "hidden_damage_risk": "low", "confidence": "high", "red_flags": ["Seller in a hurry"], "trust_flags": [],
            "repairs": [{"item": "Battery", "basis": "stated", "evidence": "needs battery", "priced_as": "new",
                         "parts_cost_low": 150, "parts_cost_high": 250, "difficulty": "diy"}], **kw}


class Verdicts(Base):
    def judge(self, listing, kind=fixers.KIND, **kw):
        return fixers.record_analysis(listing, {"ok": True, "data": answer(**kw)}, 3, {"n": 9, "median": 4500}, kind=kind)

    def titles(self, **args):
        html = self.app.test_client().get("/facebook/verdicts", query_string=args).get_data(as_text=True)
        return [t for t in ("Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot", "Golf") if t in html], html

    def setUp(self):
        super().setUp()
        self.judge(self.add("1", "Alpha car", price_amount=2000.0), verdict="strong_buy")
        self.judge(self.add("2", "Bravo car", price_amount=3500.0))
        self.judge(self.add("3", "Charlie car"), verdict="pass")
        self.judge(self.add("4", "Delta car", is_sold=True))
        self.judge(self.add("5", "Echo car", price_amount=1234.0, price_is_placeholder=True))
        self.judge(self.add("6", "Foxtrot car"), job_type="engine_internal")                    # the owner's limits
        self.judge(self.add("7", "Golf lot", source="pickles", auction_end=utcnow() + timedelta(days=1)), kind=fixers.AUCTION_KIND)

    def test_what_is_listed_and_in_what_order(self):
        self.assertEqual(self.titles()[0], ["Alpha", "Bravo", "Golf"])
        self.assertEqual(self.titles(show="strong_buy")[0], ["Alpha"])
        self.assertEqual(self.titles(show="pass")[0], ["Charlie"])
        self.assertEqual(self.titles(channel="auction")[0], ["Golf"])
        self.assertEqual(self.titles(channel="marketplace")[0], ["Alpha", "Bravo"])
        self.assertIn("Foxtrot", self.titles(ruled_out=1)[0])
        for sort in (*verdicts.SORTS, "nonsense"):
            self.assertEqual(self.titles(sort=sort)[0], ["Alpha", "Bravo", "Golf"], sort)
        rows = verdicts.query(channel="marketplace", sort="profit").all()
        self.assertEqual([r.listing_id for r in rows], ["1", "2"])                           # $2,000 asks leave more
        ended = ListingAnalysis.query.filter_by(listing_id="7").one().listing
        ended.auction_end = utcnow() - timedelta(minutes=1)
        db.session.commit()
        self.assertEqual(self.titles(channel="auction")[0], [])

    def test_figures_come_from_the_code_not_the_model(self):
        v = verdicts.for_listing("1")
        # cautious: two thirds of the way to the worst case of (4000-2000-250, 5000-2000-150)
        self.assertEqual((v["profit"], v["repair_cost"], v["resale"]), ("$2,117", "$150 – $250", "$4,000 – $5,000"))
        self.assertEqual((v["label"], v["job"], v["judged_price"]), ("Strong buy", "bolt-on parts", None))
        self.assertIsNone(verdicts.for_listing("nope"))

    def test_a_listing_shows_its_verdict_and_an_old_price(self):
        row = ListingAnalysis.query.filter_by(listing_id="1").one()
        row.listing.price_amount = 2600.0
        db.session.commit()
        with mock.patch("facebook_scraper.scrapers.detail.ensure_gallery"):
            html = self.app.test_client().get("/facebook/listing/1").get_data(as_text=True)
        for text in ("Claude&#39;s verdict", "Claude's verdict"):
            if text in html:
                break
        else:
            self.fail("no verdict on the listing's page")
        for text in ("Strong buy", "Battery", "needs battery", "Seller in a hurry", "judged at $2,000"):
            self.assertIn(text, html)

    def test_a_thin_old_answer_still_shows(self):
        row = ListingAnalysis.query.filter_by(listing_id="2").one()
        row.result_json = json.dumps({"verdict": "consider"})
        db.session.commit()
        self.assertIn("Bravo", self.titles()[0])


if __name__ == "__main__":
    unittest.main()
