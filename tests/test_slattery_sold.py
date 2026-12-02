"""Slattery sold-price collector: outcome parsing, recording, the polite run loop,
the report-only pricing summary, and the CLI.

No network: lot pages come from saved fixtures and ``slattery_sold._fetch`` is
replaced. Run from apps/ with

    python -m unittest discover -s facebook_scraper/tests -t .
"""
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(HERE))          # apps/

from facebook_scraper import pricing, runner, tasks
from facebook_scraper.analysis import fixers
from facebook_scraper.db_instance import db
from facebook_scraper.models import (VEHICLE_CATEGORY_ID, AuctionSale, Listing, PriceHistory,
                                     utcnow)
from facebook_scraper.scrapers.auctions import slattery as S
from facebook_scraper.scrapers.auctions import slattery_sold as SS
from facebook_scraper.scrapers.auctions.base import AuctionSourceError
from facebook_scraper.tests.test_fixer_categories import make_app

FIX = Path(__file__).parent / "fixtures" / "auctions"
NOW = datetime(2026, 12, 2, 12, 0, 0)


def asset(name, asset_id):
    return S.parse_asset_page((FIX / name).read_text(encoding="utf8"), asset_id)


def sold_asset(**kw):
    """The real sold fixture (2024 Isuzu D-MAX, closed 2026-02-16, $57,200)."""
    a = asset("slattery_asset_sold.html", 118499)
    a.update(kw)
    return a


class Outcomes(unittest.TestCase):
    def test_sold_fixture(self):
        self.assertEqual(S.sale_outcome(sold_asset(), NOW), ("sold", 57200))

    def test_passed_in_after_bids_and_with_no_bids(self):
        a = asset("slattery_asset_passed_in.html", 113473)       # status 11, one bid
        self.assertEqual((a["assetStatusId"], a["bidCount"], a["salePrice"]), (11, 1, None))
        self.assertEqual(S.sale_outcome(a, NOW), ("passed_in", None))
        b = asset("slattery_asset_no_bids.html", 118577)         # status 9, no bids
        self.assertEqual(S.sale_outcome(b, NOW), ("passed_in", None))

    def test_live_lot_is_not_final(self):
        live = asset("slattery_asset_live.html", 143568)
        self.assertEqual(S.sale_outcome(live, datetime(2026, 12, 1)), (None, None))

    def test_no_end_time_is_not_final(self):
        self.assertEqual(S.sale_outcome(sold_asset(closesAt=None, salePrice=None), NOW), (None, None))

    def test_grace_period(self):
        closes = S._naive_utc(sold_asset()["closesAt"])
        self.assertEqual(S.sale_outcome(sold_asset(), closes + timedelta(hours=1)), (None, None))
        self.assertEqual(S.sale_outcome(sold_asset(), closes + timedelta(hours=3))[0], "sold")
        self.assertEqual(S.sale_outcome(sold_asset(), closes + timedelta(minutes=30),
                                        grace=timedelta(0))[0], "sold")

    def test_still_open_status_waits_then_gives_up(self):
        closes = S._naive_utc(sold_asset()["closesAt"])
        a = sold_asset(salePrice=None, assetStatusId=7)
        self.assertEqual(S.sale_outcome(a, closes + timedelta(hours=5)), (None, None))
        self.assertEqual(S.sale_outcome(a, closes + timedelta(days=4)), ("unknown", None))

    def test_unrecognised_status_without_price_is_unknown(self):
        self.assertEqual(S.sale_outcome(sold_asset(salePrice=None, assetStatusId=99), NOW),
                         ("unknown", None))

    def test_vehicle_filter(self):
        self.assertTrue(S.is_vehicle_asset(sold_asset()))
        self.assertTrue(S.is_vehicle_asset(asset("slattery_asset_live.html", 143568)))   # prestige-cars
        self.assertFalse(S.is_vehicle_asset(asset("slattery_asset_passed_in.html", 113473)))
        self.assertFalse(S.is_vehicle_asset(sold_asset(name="2020 Honda ATV quad bike")))

    def test_sitemap_ids_parsed_newest_first(self):
        index = ("<sitemapindex><sitemap><loc>https://www.slatteryauctions.com.au/sitemap-asset/"
                 "sitemap/1.xml</loc></sitemap><sitemap><loc>https://www.slatteryauctions.com.au/"
                 "sitemap-asset/sitemap/2.xml</loc></sitemap><sitemap><loc>https://x/sitemap-static/"
                 "sitemap.xml</loc></sitemap></sitemapindex>")
        pages = {"https://slatteryauctions.com.au/sitemap.xml": index,
                 "https://slatteryauctions.com.au/sitemap-asset/sitemap/1.xml":
                     "<urlset><url><loc>https://www.slatteryauctions.com.au/assets/50</loc></url>"
                     "<url><loc>https://www.slatteryauctions.com.au/assets/90</loc></url></urlset>",
                 "https://slatteryauctions.com.au/sitemap-asset/sitemap/2.xml":
                     "<urlset><url><loc>https://www.slatteryauctions.com.au/assets/70</loc></url>"
                     "<url><loc>https://www.slatteryauctions.com.au/assets/50</loc></url></urlset>"}
        with mock.patch.object(S, "_http_get", side_effect=pages.__getitem__), \
                mock.patch.object(S, "_sleep_between"):
            self.assertEqual(S.sitemap_asset_ids(), [90, 70, 50])


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self.ctx.pop)
        for target, kw in ((S, {"_sleep_between": None}),):
            p = mock.patch.object(target, "_sleep_between")
            p.start()
            self.addCleanup(p.stop)
        cache = mock.patch.object(SS, "CACHE_PATH", os.path.join(self.tmp, "sitemap.json"))
        cache.start()
        self.addCleanup(cache.stop)
        self.pages = {}
        self.fetched = []

        def fake_fetch(asset_id):
            self.fetched.append(str(asset_id))
            page = self.pages.get(str(asset_id))
            if isinstance(page, Exception):
                raise page
            return page
        f = mock.patch.object(SS, "_fetch", side_effect=fake_fetch)
        f.start()
        self.addCleanup(f.stop)

    def lot_listing(self, asset_id, ended_hours_ago=48, **kw):
        row = Listing(fb_id=f"slattery-{asset_id}", source="slattery", title="2024 Isuzu D-MAX",
                      price_amount=40000, price_kind="current_bid", is_active=True,
                      is_sold=False, auction_end=NOW - timedelta(hours=ended_hours_ago),
                      first_seen_at=NOW, last_seen_at=NOW, **kw)
        db.session.add(row)
        db.session.commit()
        return row


class Recording(Base):
    def test_sold_row_fields(self):
        self.assertEqual(SS.record_result(sold_asset(), now=NOW), "sold")
        db.session.commit()
        row = AuctionSale.query.one()
        self.assertEqual((row.source, row.source_id, row.outcome, row.sold_price),
                         ("slattery", "118499", "sold", 57200))
        self.assertEqual((row.make, row.model, row.year, row.odometer_km, row.state),
                         ("Isuzu", "D-MAX", 2024, 17314, "SA"))
        self.assertEqual((row.make_key, row.model_tokens), ("isuzu", "d max"))
        self.assertEqual(row.ended_at, datetime(2026, 2, 16, 5, 36, 45))
        self.assertEqual(row.url, "https://slatteryauctions.com.au/assets/118499")
        self.assertEqual(json.loads(row.raw_json)["salePrice"], 57200)
        self.assertNotIn("siteMaster", json.loads(row.raw_json))

    def test_not_final_writes_nothing(self):
        live = asset("slattery_asset_live.html", 143568)
        self.assertIsNone(SS.record_result(live, now=datetime(2026, 12, 1)))
        self.assertEqual(AuctionSale.query.count(), 0)

    def test_idempotent(self):
        for _ in range(3):
            SS.record_result(sold_asset(), now=NOW)
            db.session.commit()
        self.assertEqual(AuctionSale.query.count(), 1)

    def test_updates_the_listing_once(self):
        listing = self.lot_listing(118499)
        for _ in range(2):
            SS.record_result(sold_asset(), listing=listing, now=NOW)
            db.session.commit()
        db.session.refresh(listing)
        self.assertTrue(listing.is_sold)
        self.assertFalse(listing.is_active)
        self.assertEqual((listing.price_amount, listing.price_kind), (57200, "sold"))
        self.assertEqual(listing.formatted_price, "sold $57,200")
        hist = PriceHistory.query.filter_by(listing_id=listing.fb_id).all()
        self.assertEqual([h.price_amount for h in hist], [57200])
        self.assertEqual(AuctionSale.query.one().listing_id, "slattery-118499")

    def test_passed_in_ends_the_listing_without_a_price(self):
        a = asset("slattery_asset_passed_in.html", 113473)
        listing = self.lot_listing(113473)
        SS.record_result(a, listing=listing, now=NOW)
        db.session.commit()
        db.session.refresh(listing)
        self.assertFalse(listing.is_active)
        self.assertFalse(listing.is_sold)
        self.assertEqual(listing.price_amount, 40000)
        row = AuctionSale.query.one()
        self.assertEqual((row.outcome, row.sold_price), ("passed_in", None))


class Run(Base):
    def setUp(self):
        super().setUp()
        self.pages["118499"] = sold_asset()

    def test_known_lot_fetched_once_then_never_again(self):
        self.lot_listing(118499)
        stats = SS.run(limit=10, now=NOW)
        self.assertEqual((stats["known_checked"], stats["sold"]), (1, 1))
        self.assertEqual(self.fetched, ["118499"])
        stats = SS.run(limit=10, now=NOW)
        self.assertEqual(stats["known_checked"], 0)
        self.assertEqual(self.fetched, ["118499"])           # no second request

    def test_grace_period_defers_recent_lots(self):
        self.lot_listing(118499, ended_hours_ago=1)
        self.assertEqual(SS.run(limit=10, now=NOW)["known_checked"], 0)
        self.assertEqual(self.fetched, [])
        self.assertEqual(SS.known_candidates(10, NOW + timedelta(hours=2))[0].fb_id, "slattery-118499")

    def test_future_and_other_source_lots_ignored(self):
        self.lot_listing(1, ended_hours_ago=-5)               # ends in 5 hours
        db.session.add(Listing(fb_id="pickles-9", source="pickles", auction_end=NOW - timedelta(days=2),
                               first_seen_at=NOW, last_seen_at=NOW))
        db.session.commit()
        SS.run(limit=10, now=NOW)
        self.assertEqual(self.fetched, [])

    def test_budget_cap_most_recently_ended_first(self):
        for i, hours in ((11, 30), (12, 20), (13, 10)):
            self.lot_listing(i, ended_hours_ago=hours)
            self.pages[str(i)] = sold_asset(id=i)
        stats = SS.run(limit=2, now=NOW)
        self.assertEqual(self.fetched, ["13", "12"])
        self.assertEqual(stats["known_checked"], 2)
        SS.run(limit=2, now=NOW)
        self.assertEqual(self.fetched, ["13", "12", "11"])

    def test_default_budget_comes_from_env(self):
        for i in (21, 22, 23):
            self.lot_listing(i)
            self.pages[str(i)] = sold_asset(id=i)
        with mock.patch.dict(os.environ, {"SLATTERY_SOLD_BUDGET": "1"}):
            SS.run(now=NOW)
        self.assertEqual(len(self.fetched), 1)
        with mock.patch.dict(os.environ, {"SLATTERY_SOLD_BUDGET": "0"}):
            self.assertIn("skipped", SS.main())
        self.assertEqual(len(self.fetched), 1)

    def test_missing_page_is_recorded_gone_and_not_retried(self):
        self.lot_listing(555)
        stats = SS.run(limit=5, now=NOW)
        self.assertEqual(stats["gone"], 1)
        self.assertEqual(AuctionSale.query.one().outcome, "gone")
        SS.run(limit=5, now=NOW)
        self.assertEqual(self.fetched, ["555"])

    def test_pending_lot_is_not_recorded(self):
        self.lot_listing(31)
        self.pages["31"] = sold_asset(id=31, salePrice=None, assetStatusId=7,
                                      closesAt="2026-12-02T09:00:00Z")
        stats = SS.run(limit=5, now=NOW)
        self.assertEqual((stats["pending"], AuctionSale.query.count()), (1, 0))

    def test_request_errors_skip_then_stop_the_run(self):
        for i in (41, 42, 43, 44):
            self.lot_listing(i, ended_hours_ago=100 - i)
            self.pages[str(i)] = AuctionSourceError("slattery: HTTP 500")
        stats = SS.run(limit=10, now=NOW)
        self.assertEqual(stats["errors"], 3)
        self.assertEqual(len(self.fetched), 3)                # gave up after three in a row
        self.assertIn("stopped_early", stats)
        self.assertEqual(AuctionSale.query.count(), 0)         # failures are retried next time

    def test_main_never_raises(self):
        with mock.patch.object(SS, "run", side_effect=RuntimeError("boom")):
            self.assertIn("boom", SS.main()["error"])


class Backfill(Base):
    def setUp(self):
        super().setUp()
        self.ids = [118499, 113473, 118577, 77]
        self.pages.update({"118499": sold_asset(),
                           "113473": asset("slattery_asset_passed_in.html", 113473),   # earthmoving
                           "118577": asset("slattery_asset_no_bids.html", 118577)})    # trailer
        p = mock.patch.object(S, "sitemap_asset_ids", side_effect=lambda: list(self.ids))
        self.sitemap = p.start()
        self.addCleanup(p.stop)

    def test_off_by_default(self):
        SS.run(limit=5, now=NOW)
        self.sitemap.assert_not_called()
        self.assertEqual(self.fetched, [])

    def test_hard_cap_and_classification(self):
        stats = SS.run(limit=0, backfill=3, now=NOW)
        self.assertEqual(self.fetched, ["118499", "113473", "118577"])
        self.assertEqual((stats["backfill_checked"], stats["sold"], stats["not_vehicle"]), (3, 1, 2))
        self.assertEqual({r.source_id: r.outcome for r in AuctionSale.query.all()},
                         {"118499": "sold", "113473": "not_vehicle", "118577": "not_vehicle"})
        # The sitemap is cached; the next pass resumes where this one stopped.
        stats = SS.run(limit=0, backfill=3, now=NOW)
        self.assertEqual(self.fetched[3:], ["77"])
        self.assertEqual(stats["gone"], 1)
        self.sitemap.assert_called_once()

    def test_not_vehicle_rows_are_not_history(self):
        SS.run(limit=0, backfill=3, now=NOW)
        self.assertEqual(pricing.auction_sold_summary("Isuzu", "D-MAX", 2024)["n"], 1)
        self.assertEqual(len(pricing.auction_sold_rows("Isuzu", "D-MAX")), 1)

    def test_known_lots_are_not_refetched_by_backfill(self):
        self.lot_listing(118499)
        SS.run(limit=5, backfill=1, now=NOW)
        self.assertEqual(self.fetched, ["118499", "113473"])  # known lot once, then the next id

    def test_not_yet_final_ids_wait_before_being_tried_again(self):
        self.ids = [143568, 118499]
        self.pages["143568"] = asset("slattery_asset_live.html", 143568)
        SS.run(limit=0, backfill=1, now=datetime(2026, 12, 1))
        SS.run(limit=0, backfill=1, now=datetime(2026, 12, 1, 1))
        self.assertEqual(self.fetched, ["143568", "118499"])


def add_sale(source_id, price, year=2009, make="Honda", model="Jazz", outcome="sold", **kw):
    toks = pricing.model_tokens(model, pricing.norm_make(make))
    db.session.add(AuctionSale(source="slattery", source_id=str(source_id), make=make, model=model,
                               make_key=pricing.norm_make(make), model_tokens=" ".join(toks),
                               year=year, sold_price=price, outcome=outcome,
                               ended_at=kw.pop("ended_at", NOW - timedelta(days=int(source_id))), **kw))


class Summary(Base):
    def test_clean_damaged_split_and_stats(self):
        for i, p in enumerate((4000, 5000, 6000, 7000), 1):
            add_sale(i, p)                                           # clean
        add_sale(10, 1500, damage="Front impact")
        add_sale(11, 2500, wovr="Repairable write-off")
        add_sale(12, 3500, driveable=False)
        add_sale(13, None, outcome="passed_in")
        add_sale(14, 9999, year=2015)                                # outside the year window
        add_sale(15, 8888, model="Civic")                            # another model
        add_sale(16, 7777, outcome="not_vehicle")
        db.session.commit()
        s = pricing.auction_sold_summary("honda", "jazz", 2009)
        self.assertEqual((s["n"], s["passed_in"]), (7, 1))
        self.assertEqual(s["clean"], {"n": 4, "median": 5500, "p25": 4750, "p75": 6250,
                                      "min": 4000, "max": 7000})
        self.assertEqual((s["damaged"]["n"], s["damaged"]["median"]), (3, 2500))
        self.assertIn("not comparable", s["note"])
        self.assertIn("4 clean: median $5,500", pricing.auction_sold_line(s))

    def test_all_years_and_window(self):
        add_sale(1, 4000, year=2009)
        add_sale(2, 9000, year=2012)
        db.session.commit()
        self.assertEqual(pricing.auction_sold_summary("Honda", "Jazz", 2009)["n"], 1)
        self.assertEqual(pricing.auction_sold_summary("Honda", "Jazz", 2009, window=3)["n"], 2)
        self.assertEqual(pricing.auction_sold_summary("Honda", "Jazz")["n"], 2)

    def test_empty_and_unknown(self):
        s = pricing.auction_sold_summary("Honda", "Jazz", 2009)
        self.assertEqual((s["n"], s["clean"]["n"], s["clean"]["median"]), (0, 0, None))
        self.assertIsNone(pricing.auction_sold_line(s))
        self.assertEqual(pricing.auction_sold_summary(None, None)["n"], 0)

    def test_mx5_spellings_match(self):
        add_sale(1, 9000, year=2001, make="Mazda", model="MX-5")
        db.session.commit()
        self.assertEqual(pricing.auction_sold_summary("Mazda", "mx5", 2001)["n"], 1)

    def test_estimate_is_untouched(self):
        def jazz(i, price):
            return Listing(fb_id=f"fb{i}", source="facebook", title="2009 Honda Jazz VTi",
                           year=2009, make="Honda", model="Jazz", price_amount=price,
                           price_currency="AUD", fb_category_id=VEHICLE_CATEGORY_ID, is_active=True,
                           location_text="Brisbane, QLD", location_state="QLD",
                           first_seen_at=utcnow(), last_seen_at=utcnow(),
                           raw_search_json="{}")
        db.session.add_all([jazz(i, 5000 + i * 100) for i in range(10)])
        db.session.commit()
        pricing.reset_caches()
        before = pricing.estimate_resale("Honda", "Jazz", 2009)
        for i in range(1, 6):
            add_sale(i, 500 * i)
        db.session.commit()
        pricing.reset_caches()
        after = pricing.estimate_resale("Honda", "Jazz", 2009)
        self.assertGreaterEqual(before["n"], 4)
        self.assertEqual(before, after)
        self.assertNotIn("auction_sold", after)


class Cli(Base):
    def run_cli(self, *argv):
        fake_app = types.ModuleType("facebook_scraper.app")
        fake_app.app = self.app
        out = io.StringIO()
        with mock.patch.dict(sys.modules, {"facebook_scraper.app": fake_app}), redirect_stdout(out):
            code = tasks.main(list(argv))
        return code, out.getvalue()

    def test_sold_prints_history_and_is_read_only(self):
        add_sale(1, 5200, year=2009, odometer_km=120000, state="QLD", ended_at=datetime(2026, 2, 10))
        add_sale(2, 1800, year=2010, damage="Hail", state="NSW", ended_at=datetime(2026, 2, 12))
        add_sale(3, None, year=2009, outcome="passed_in", ended_at=datetime(2026, 2, 14))
        db.session.commit()
        before = [(r.id, r.outcome, r.sold_price) for r in AuctionSale.query.order_by(AuctionSale.id)]
        with mock.patch.object(runner, "FileLock", side_effect=AssertionError("took the lock")):
            code, out = self.run_cli("sold", "honda", "jazz", "2009")
        self.assertEqual(code, 0)
        self.assertIn("not comparable", out)
        self.assertIn("clean", out)
        self.assertIn("$5,200", out)
        self.assertIn("$1,800", out)
        self.assertIn("passed in", out)
        self.assertIn("2026-02-10", out)
        self.assertIn("120,000 km", out)
        self.assertEqual(before, [(r.id, r.outcome, r.sold_price)
                                  for r in AuctionSale.query.order_by(AuctionSale.id)])

    def test_sold_usage_and_bad_year(self):
        self.assertEqual(self.run_cli("sold", "honda")[0], 2)
        self.assertEqual(self.run_cli("sold", "honda", "jazz", "nine")[0], 2)

    def test_sold_with_no_history(self):
        code, out = self.run_cli("sold", "honda", "jazz")
        self.assertEqual(code, 0)
        self.assertIn("none", out)

    def test_price_shows_auction_context(self):
        add_sale(1, 5200)
        db.session.commit()
        code, out = self.run_cli("price", "honda", "jazz", "2009")
        self.assertEqual(code, 0)
        self.assertIn("auction sold", out)
        self.assertIn("1 clean: median $5,200", out)
        self.assertIn("not in the estimate", out)

    def test_slattery_sold_is_a_runner_job(self):
        self.assertEqual(runner.JOBS["slattery-sold"], ["slattery_sold"])
        self.assertIn("slattery_sold", runner.STEPS)
        steps = runner.JOBS["auctions"]
        self.assertGreater(steps.index("slattery_sold"), steps.index("auctions"))
        self.assertNotIn("slattery_sold", runner.JOBS["all"])

    def test_flags_set_env(self):
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch("facebook_scraper.runner.run_job", return_value={"success": True}) as job:
            fake_app = types.ModuleType("facebook_scraper.app")
            fake_app.app = self.app
            with mock.patch.dict(sys.modules, {"facebook_scraper.app": fake_app}):
                self.assertEqual(tasks.main(["slattery-sold", "--limit", "7", "--backfill", "20"]), 0)
            self.assertEqual(os.environ["SLATTERY_SOLD_BUDGET"], "7")
            self.assertEqual(os.environ["SLATTERY_SOLD_BACKFILL"], "20")
            job.assert_called_once()
            self.assertEqual(job.call_args[0][0], "slattery-sold")
            for k in ("SLATTERY_SOLD_BUDGET", "SLATTERY_SOLD_BACKFILL", "FB_SWEEP_BUDGET",
                      "FB_AUCTION_BUDGET", "FB_GEOCODE_BUDGET"):
                os.environ.pop(k, None)


class FixerContext(Base):
    def listing(self):
        row = Listing(fb_id="fb1", source="facebook", title="2009 Honda Jazz", year=2009,
                      make="Honda", model="Jazz", price_amount=2000, first_seen_at=utcnow(),
                      last_seen_at=utcnow())
        db.session.add(row)
        db.session.commit()
        return row

    def test_prompt_carries_auction_context_labelled_not_comparable(self):
        row = self.listing()
        add_sale(1, 4000)
        add_sale(2, 3000, damage="Hail")
        db.session.commit()
        auction = fixers.get_auction_sold(row)
        self.assertEqual(auction["n"], 2)
        prompt = fixers.build_prompt(row, None, auction)
        self.assertIn("AUCTION SOLD PRICES", prompt)
        self.assertIn("NOT comparable to private resale", prompt)
        self.assertIn("1 clean: median $4,000", prompt)
        self.assertEqual(fixers.build_prompt(row, None, None), fixers.build_prompt(row, None))
        self.assertNotIn("AUCTION SOLD", fixers.build_prompt(row, None))

    def test_no_history_means_no_block(self):
        self.assertIsNone(fixers.get_auction_sold(self.listing()))

    def test_digest_shows_it(self):
        row = self.listing()
        add_sale(1, 4000)
        db.session.commit()
        outcome = {"ok": True, "data": {"verdict": "consider", "resale_low": 6000, "resale_high": 7000,
                                        "repair_cost_low": 500, "repair_cost_high": 900,
                                        "resale_basis": "model_estimate", "repairs": [],
                                        "summary": "x"}}
        analysis = fixers.record_analysis(row, outcome, 0, None, fixers.get_auction_sold(row))
        self.assertEqual(analysis.result["_computed"]["auction_sold"]["clean"]["median"], 4000)
        _subject, html, text = fixers.build_digest([analysis], [])
        self.assertIn("Auction sold (wholesale, not comparable)", text)
        self.assertIn("1 clean: median $4,000", html)


if __name__ == "__main__":
    unittest.main()
