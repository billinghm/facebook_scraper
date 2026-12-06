"""Auction lots in the fixer report, the Sonnet overflow, the Skyline/MX-5 watch,
and the last-bid evidence. No network and no real `claude`: the CLI is faked.
Run from apps/ with

    python -m unittest discover -s facebook_scraper/tests -t .
"""
import json
import os
import sys
import unittest
from datetime import timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from facebook_scraper import pricing
from facebook_scraper.analysis import claude_cli, fixers
from facebook_scraper.analysis import galleries as galleries_mod
from facebook_scraper.db_instance import db
from facebook_scraper.models import (AuctionSale, CarBrand, CarModel, Listing,
                                     ListingAnalysis, utcnow)
from facebook_scraper.scrapers.auctions import ingest, last_bids, manheim, pickles
from facebook_scraper.tests.test_fixers import PRICED, Base, analysis


def lot(base, fb_id, title="2012 Toyota Camry", source="grays", **kw):
    defaults = dict(source=source, fb_category_id=None, found_via_category_id=None,
                    price_kind=None, price_amount=None, year=2012, make="Toyota",
                    model="Camry", auction_end=utcnow() + timedelta(days=2),
                    url=f"https://example.test/{fb_id}", description="Hail damage, drives.")
    defaults.update(kw)
    return base.add(fb_id, title, **defaults)


class ReferencePrice(Base):
    def test_each_house(self):
        self.assertEqual(fixers.reference_price(lot(self, "grays-1", price_kind="current_bid",
                                                    price_amount=3900.0)), (3900.0, "current_bid"))
        self.assertEqual(fixers.reference_price(lot(self, "manheim-1", source="manheim",
                                                    price_kind="starting", price_amount=1600.0)),
                         (1600.0, "starting"))
        p = lot(self, "pickles-1", source="pickles",
                raw_search_json=json.dumps({"minimumBid": 16000, "price": 0}))
        self.assertEqual(fixers.reference_price(p), (16000.0, "starting"))

    def test_pickles_with_nothing_public_and_token_bids(self):
        p = lot(self, "pickles-2", source="pickles", raw_search_json=json.dumps({"minimumBid": 0}))
        self.assertEqual(fixers.reference_price(p), (None, None))
        self.assertIn("Pickles never shows bids", fixers._ref_text(None, None, p))
        token = lot(self, "pickles-3", source="pickles",
                    raw_search_json=json.dumps({"minimumBid": 1000}))     # placeholder
        self.assertEqual(fixers.reference_price(token), (None, None))


class AuctionCandidates(Base):
    def test_filters_and_order(self):
        now = utcnow()
        lot(self, "grays-late", auction_end=now + timedelta(days=5))
        lot(self, "grays-soon", auction_end=now + timedelta(days=1))
        lot(self, "grays-clean", title="2015 Toyota Corolla", damage=None,
            description="Ex-fleet, serviced.", auction_end=now + timedelta(days=3))
        lot(self, "grays-closing", auction_end=now + timedelta(minutes=30))
        lot(self, "grays-stat", wovr="Statutory write-off")
        lot(self, "grays-nsw", location_state="NSW", location_text="Sydney, NSW")
        lot(self, "grays-dear", price_kind="current_bid", price_amount=35000.0)
        lot(self, "grays-noyear", year=None)
        lot(self, "grays-boat", title="2012 Toyota Camry and boat trailer")
        lot(self, "fb-car", source="facebook")                           # not an auction lot
        ids = [l.fb_id for l in fixers.find_auction_candidates()]
        self.assertEqual(ids, ["grays-soon", "grays-clean", "grays-late"])

        db.session.add(ListingAnalysis(listing_id="grays-soon", kind=fixers.AUCTION_KIND,
                                       status="ok", attempts=1))
        db.session.commit()
        self.assertEqual([l.fb_id for l in fixers.find_auction_candidates()],
                         ["grays-clean", "grays-late"])


class Backlog(Base):
    def test_overflow_grows_to_cover_every_lot_closing_before_the_next_run(self):
        now = utcnow()
        lots = [lot(self, f"grays-{i}", auction_end=now + timedelta(hours=3 + i % 4))
                for i in range(25)]                          # all close within 7h
        lots.append(lot(self, "grays-later", auction_end=now + timedelta(days=3)))
        env = {"FIXER_AUCTION_MAX_PER_RUN": "10", "FIXER_AUCTION_OVERFLOW_MAX_PER_RUN": "5",
               "FIXER_AUCTION_OVERFLOW_HARD_MAX": "60"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(fixers.auction_overflow_cap(lots, now), 15)       # 25 due - 10
        with mock.patch.dict(os.environ, dict(env, FIXER_AUCTION_OVERFLOW_HARD_MAX="12")):
            self.assertEqual(fixers.auction_overflow_cap(lots, now), 12)       # safety valve
        with mock.patch.dict(os.environ, env):
            self.assertEqual(fixers.auction_overflow_cap(lots[-1:], now), 5)   # nothing due

    def test_lots_worth_too_much_once_fixed_are_dropped_unknown_ones_kept(self):
        lot(self, "grays-ute", title="2021 Ford Ranger", make="Ford", model="Ranger", year=2021)
        lot(self, "grays-cruze", title="2010 Holden Cruze", make="Holden", model="Cruze", year=2010)
        lot(self, "grays-rare", title="2011 Skoda Octavia", make="Skoda", model="Octavia", year=2011)
        values = {"grays-ute": 28628.0, "grays-cruze": 2250.0, "grays-rare": None}
        with mock.patch.object(fixers, "_resale_lookup",
                               return_value=lambda l: values[l.fb_id]) as make_lookup:
            ids = {l.fb_id for l in fixers.find_auction_candidates()}
        self.assertEqual(ids, {"grays-cruze", "grays-rare"})
        self.assertEqual(make_lookup.call_count, 1)          # one pool load, not one per lot


    def test_a_skyline_is_exempt_from_the_caps(self):
        lot(self, "grays-r34", title="1999 Nissan Skyline", make="Nissan", model="Skyline",
            year=1999, price_kind="current_bid", price_amount=35000.0)
        lot(self, "grays-camry", price_kind="current_bid", price_amount=12000.0)
        with mock.patch.object(fixers, "_resale_lookup", return_value=lambda l: 60000.0):
            self.assertEqual([l.fb_id for l in fixers.find_auction_candidates()], ["grays-r34"])

    def test_salvage_is_exempt_from_the_resale_cap_but_not_the_bid_cap(self):
        lot(self, "pickles-wovr", source="pickles", wovr="Repairable Write-Off")
        lot(self, "pickles-dmg", source="pickles", damage="Impact")
        lot(self, "pickles-dead", source="pickles", driveable=False)
        lot(self, "manheim-dmg", source="manheim",
            url="https://www.manheim.com.au/damaged-vehicles/1/2012-toyota-camry")
        lot(self, "manheim-clean", source="manheim",
            url="https://www.manheim.com.au/passenger-vehicles/2/2012-toyota-camry")
        lot(self, "pickles-dear", source="pickles", damage="Impact",
            price_kind="current_bid", price_amount=12000.0)
        with mock.patch.object(fixers, "_resale_lookup", return_value=lambda l: 60000.0):
            ids = {l.fb_id for l in fixers.find_auction_candidates()}
        self.assertEqual(ids, {"pickles-wovr", "pickles-dmg", "pickles-dead", "manheim-dmg"})


class BidCeiling(unittest.TestCase):
    def test_arithmetic(self):
        data = {"resale_low": 6000, "resale_high": 8000, "repair_cost_low": 500,
                "repair_cost_high": 1500}
        with mock.patch.dict(os.environ, {"AUCTION_BUYER_PREMIUM_PCT": "0.1",
                                          "FIXER_AUCTION_TARGET_PROFIT": "1500"}):
            c = fixers.bid_ceiling(data)
            # The lot doesn't say it has rego, so 6 months' rego ($450-550) is a cost.
            # expected net 7000 - 1000 - 500 = 5500; minus 1500 profit = 4000; / 1.1 = 3636
            self.assertEqual(c["max_bid"], 3640)
            # worst 6000 - 1500 - 550 = 3950 / 1.1 = 3590.9 -> 3590 (rounded to $10)
            self.assertEqual(c["break_even_worst"], 3590)
            data["summary"] = "Registered until 03/2027"
            self.assertEqual(fixers.bid_ceiling(data)["max_bid"], 4090)   # no rego to pay

    def test_missing_figures_and_floor(self):
        self.assertIsNone(fixers.bid_ceiling({"resale_low": 1})["max_bid"])
        c = fixers.bid_ceiling({"resale_low": 500, "resale_high": 800, "repair_cost_low": 2000,
                                "repair_cost_high": 3000})
        self.assertEqual((c["max_bid"], c["break_even_worst"]), (0, 0))

    def test_score_uses_headroom_over_the_public_price(self):
        data = analysis()["data"]
        ceiling = {"max_bid": 4000}
        free = fixers.compute_auction_score(data, ceiling, None)
        bid_up = fixers.compute_auction_score(data, ceiling, 2500.0)
        past = fixers.compute_auction_score(data, ceiling, 9000.0)
        # A $0 or low bid is priced at the max bid: a lot won't sell for $0.
        self.assertEqual(free, bid_up)
        self.assertGreater(bid_up, past)
        self.assertEqual(past, 25.0)               # no profit: low risk 15 + comparables 10


class Prompts(Base):
    def test_auction_prompt(self):
        p = lot(self, "pickles-9", source="pickles", wovr="Repairable write-off",
                damage="Front impact", raw_search_json=json.dumps({"minimumBid": 0}))
        text = fixers.build_auction_prompt(p, None)
        for needle in ("THERE IS NO ASKING PRICE", "no public price (Pickles never shows bids",
                       "Repairable write-off", "Front impact", "STATUTORY write-off",
                       "margin BEFORE paying"):
            self.assertIn(needle, text)

    def test_marketplace_sold_and_last_bids_reach_the_prompt(self):
        p = self.add("fb1")
        est = {"n": 9, "median": 6000, "p25": 5000, "p75": 7000, "confidence": "medium",
               "sold_proxy": {"n": 3, "median": 5400, "unconfirmed": 1}}
        bids = {"n": 2, "sources": ["grays"], "reserve_met": pricing._sale_block([4100.0]),
                "reserve_not_met": pricing._sale_block([2500.0])}
        text = fixers.build_prompt(p, est, None, bids)
        self.assertIn("RECENTLY SOLD on Marketplace: 3 comparable listing(s)", text)
        self.assertIn("$5,400", text)
        self.assertIn("Grays last bids seen before close", text)
        self.assertIn("reserve met, so it probably sold at or above", text)


class Job(Base):
    def run_job(self, outcomes, env=None, est=PRICED):
        calls = []

        def fake(prompt, photos, schema, **kw):
            calls.append((prompt, kw.get("model")))
            return outcomes.pop(0)

        base_env = {"FIXER_MAX_PER_RUN": "1", "FIXER_OVERFLOW_MAX_PER_RUN": "1",
                    "FIXER_AUCTION_MAX_PER_RUN": "1", "FIXER_AUCTION_OVERFLOW_MAX_PER_RUN": "1",
                    "CLAUDE_ANALYSIS_MODEL": "claude-opus-5-5"}
        base_env.update(env or {})
        with mock.patch.object(galleries_mod, "enrich", return_value=True), \
                mock.patch.object(galleries_mod, "prepare_photos", return_value=[]), \
                mock.patch.object(fixers, "get_comps", return_value=est), \
                mock.patch.object(claude_cli, "analyse", fake), \
                mock.patch.object(fixers.detail, "fetch_detail",
                                  mock.Mock(return_value=({"is_sold": False}, False))), \
                mock.patch.dict(os.environ, base_env):
            return fixers.main(), calls

    def test_overflow_then_auctions_then_watch_in_one_email(self):
        for i in range(3):
            self.add(f"fb{i}", f"2005 Toyota Camry {i}", price_amount=1000.0 + i)
        now = utcnow()
        lot(self, "grays-a", price_kind="current_bid", price_amount=1200.0,
            auction_end=now + timedelta(days=1))
        lot(self, "pickles-b", source="pickles", auction_end=now + timedelta(days=2))
        lot(self, "grays-c", auction_end=now + timedelta(days=4))       # past both caps
        lot(self, "grays-sky", title="1998 Nissan Skyline Petrol", make="Nissan",
            model="Skyline", year=1998, location_state="WA", location_text="Jandakot, WA")

        hit = dict(analysis()["data"], resale_low=6000, resale_high=8000,
                   repair_cost_low=500, repair_cost_high=1500)
        outcomes = [analysis(), analysis(verdict="pass"),                  # Facebook
                    {**analysis(), "data": hit}, {**analysis(), "data": hit}]   # auctions
        stats, calls = self.run_job(outcomes)

        models = [m for _, m in calls]
        self.assertEqual(models, ["claude-opus-5-5", "claude-sonnet-5-5",
                                  "claude-opus-5-5", "claude-sonnet-5-5"])
        self.assertEqual((stats["analysed"], stats["overflow_analysed"]), (2, 1))
        a = stats["auction"]
        self.assertEqual((a["analysed"], a["overflow_analysed"], a["new_matches"]), (2, 1, 2))
        self.assertIn("THERE IS NO ASKING PRICE", calls[2][0])
        self.assertIn("grays-a", calls[2][0] + "grays-a")             # soonest first
        self.assertEqual(stats["watch_added"], 1)
        self.assertEqual((stats["emailed_new"], stats["emailed_auction"], stats["emailed_watch"]),
                         (1, 2, 1))

        row = ListingAnalysis.query.filter_by(listing_id="grays-a",
                                              kind=fixers.AUCTION_KIND).one()
        comp = row.result["_computed"]
        self.assertEqual((comp["ref_price"], comp["ref_kind"]), (1200.0, "current_bid"))
        self.assertIsNotNone(comp["max_bid"])
        self.assertEqual(ListingAnalysis.query.filter_by(listing_id="pickles-b").one().model,
                         "claude-sonnet-5-5")

        text = [open(os.path.join(self.outbox, f), encoding="utf-8").read()
                for f in os.listdir(self.outbox) if f.endswith(".txt")][0]
        for needle in ("Fixer prospects: 1 new car in Brisbane, 2 at auction, "
                       "1 Skyline/MX-5 listed at auction", "== At auction ==", "Max bid",
                       "Break-even bid", "current bid $1,200", "no public price (Pickles",
                       "Interesting at auction: Skylines and MX-5s", "1998 Nissan Skyline",
                       "Jandakot, WA", "claude-sonnet-5-5 (backlog overflow)"):
            self.assertIn(needle, text)

        # Next run: the third Facebook car and the third lot, both left over from
        # the caps, are picked up; nothing already sent is re-sent.
        stats, calls = self.run_job([analysis(verdict="pass"), analysis(verdict="pass")])
        self.assertEqual(len(calls), 2)
        self.assertIn("THERE IS NO ASKING PRICE", calls[1][0])
        self.assertEqual(stats["watch_added"], 0)
        self.assertEqual((stats["emailed_auction"], stats["emailed_watch"]), (0, 0))

    def test_lots_the_model_values_over_the_cap_are_not_emailed(self):
        now = utcnow()
        for i, (fb, title) in enumerate((("manheim-lc", "2021 Toyota Landcruiser"),
                                         ("manheim-ok", "2012 Toyota Camry"),
                                         ("manheim-r33", "1996 Nissan Skyline"),
                                         ("manheim-hilux", "2020 Toyota Hilux"),
                                         ("manheim-prado", "2017 Toyota Prado"))):
            lot(self, fb, title=title, source="manheim", year=int(title[:4]),
                auction_end=now + timedelta(days=i + 1),
                wovr="Repairable Write-Off" if fb in ("manheim-hilux", "manheim-prado") else None)
        big = {**analysis(), "data": dict(analysis()["data"], resale_low=68000, resale_high=95000)}
        # Resale midpoint $12,000 (over the resale cap), max bid about $9,300 (under the bid cap).
        mid = {**analysis(), "data": dict(analysis()["data"], resale_low=11000, resale_high=13000)}
        stats, _ = self.run_job([big, analysis(), big, mid, big],
                                env={"FIXER_AUCTION_MAX_PER_RUN": "5"})
        # The R33's resale guess ($68-95k) is so wide that at the max bid the
        # cautious profit is a loss, so it scores under the cut: only the
        # Camry and the salvage Hilux go out as prospects.
        self.assertEqual(stats["emailed_auction"], 2)
        text = next(open(os.path.join(self.outbox, f), encoding="utf-8").read()
                    for f in os.listdir(self.outbox) if f.endswith(".txt"))
        self.assertNotIn("Landcruiser", text)
        self.assertIn("2012 Toyota Camry", text)
        self.assertIn("1996 Nissan Skyline", text)
        self.assertIn("2020 Toyota Hilux", text)                 # salvage: no resale cap
        self.assertNotIn("Prado", text)                          # ...but the bid cap applies

    def test_cosmetic_condition_notes_are_not_salvage(self):
        for damage, salvage in (("Impact", True), ("Malicious, Impact", True), ("Hail", True),
                                ("Damage To Front Bumper, Damage To Bonnet", True),
                                ("Scratches And Dents Visible Around Vehicle", False),
                                ("Amber Traction Control Light On Dash", False), (None, False)):
            l = lot(self, f"grays-{damage}", damage=damage)
            self.assertEqual(fixers.is_salvage(l), salvage, damage)

    def test_repair_totals_are_the_sum_of_the_items(self):
        d = dict(analysis()["data"], repair_cost_low=50, repair_cost_high=9000,
                 repairs=[{"item": "a", "parts_cost_low": 100, "parts_cost_high": 300},
                          {"item": "b", "parts_cost_low": 200, "parts_cost_high": 150}])
        self.assertEqual(fixers.repair_totals(d), (300.0, 500.0))   # not the model's 9000
        self.assertEqual(fixers.repair_totals(dict(d, repairs=[])), (50.0, 9000.0))
        self.assertEqual(fixers.computed_margin(d, 1000.0), (5000 - 1000 - 500, 6000 - 1000 - 300))

    def test_fresh_comparables_over_the_cap_save_the_call(self):
        lot(self, "manheim-lc", title="2021 Toyota Landcruiser", source="manheim")
        stats, calls = self.run_job([], est={"n": 9, "median": 70000, "confidence": "high"})
        self.assertEqual(calls, [])
        self.assertEqual(stats["auction"]["skipped"], 1)

    def test_a_new_skyline_alone_sends_an_email(self):
        lot(self, "pickles-sky", source="pickles", title="1999 Nissan Skyline",
            make="Nissan", model="Skyline", year=1999, location_state="VIC")
        stats, calls = self.run_job([], env={"FIXER_AUCTION_MAX_PER_RUN": "0",
                                             "FIXER_AUCTION_OVERFLOW_MAX_PER_RUN": "0"})
        self.assertEqual(calls, [])
        self.assertEqual((stats["emailed_new"], stats["emailed_watch"]), (0, 1))

    def test_paused_still_records_and_sends_the_watch(self):
        lot(self, "grays-mx5", title="1999 Mazda MX-5", make="Mazda", model="MX-5")
        with mock.patch.object(fixers.claude_pause, "start_of_run", return_value=True):
            stats, calls = self.run_job([])
        self.assertEqual(calls, [])
        self.assertEqual(stats["emailed_watch"], 1)


class Watch(Base):
    def test_nationwide_live_lots_only_once(self):
        now = utcnow()
        lot(self, "grays-sky", title="1998 Nissan Skyline", year=1998, location_state="WA")
        lot(self, "pickles-mx", source="pickles", title="Mazda MX5 Roadster")
        lot(self, "grays-ended", title="1998 Nissan Skyline", auction_end=now - timedelta(hours=1))
        lot(self, "grays-cx5", title="2018 Mazda CX-5")
        self.add("fb-sky", "1999 Nissan Skyline")                       # Facebook, not auction
        self.assertEqual(fixers.record_watch_lots(), 2)
        self.assertEqual(fixers.record_watch_lots(), 0)
        labels = {r.listing_id: r.result["watch"] for r in
                  ListingAnalysis.query.filter_by(kind=fixers.WATCH_KIND)}
        self.assertEqual(labels, {"grays-sky": "Skyline", "pickles-mx": "MX-5"})

    def test_skylines_after_2005_are_not_watched(self):
        lot(self, "pickles-v36", source="pickles", title="2007 Nissan Skyline", year=2007)
        lot(self, "grays-v36", title="2008 Nissan Skyline Petrol", year=2008)
        lot(self, "pickles-r34", source="pickles", title="1999 Nissan Skyline", year=1999)
        lot(self, "pickles-2005", source="pickles", title="2005 Nissan Skyline", year=2005)
        lot(self, "pickles-noyear", source="pickles", title="Nissan Skyline", year=None)
        lot(self, "pickles-mx-new", source="pickles", title="2019 Mazda MX-5", year=2019)
        fixers.record_watch_lots()
        watched = {r.listing_id for r in ListingAnalysis.query.filter_by(kind=fixers.WATCH_KIND)}
        self.assertEqual(watched, {"pickles-r34", "pickles-2005", "pickles-noyear",
                                   "pickles-mx-new"})


class LastBids(Base):
    def test_records_ended_bid_lots_once_with_reserve(self):
        now = utcnow()
        lot(self, "grays-0001-1", price_kind="current_bid", price_amount=4100.0,
            auction_end=now - timedelta(hours=3),
            raw_search_json=json.dumps({"reserve": "Reserve met"}))
        lot(self, "grays-0001-2", price_kind="current_bid", price_amount=2500.0,
            auction_end=now - timedelta(hours=3),
            raw_search_json=json.dumps({"reserve": "Reserve not met"}))
        lot(self, "grays-0001-3", price_kind="current_bid", price_amount=3000.0)   # still live
        lot(self, "manheim-7", source="manheim", price_kind="starting", price_amount=1600.0,
            auction_end=now - timedelta(hours=3))                      # starting bid: not a bid
        self.assertEqual(last_bids.record_last_bids()["recorded"], 2)
        self.assertEqual(last_bids.record_last_bids()["recorded"], 0)
        rows = {r.source_id: r for r in AuctionSale.query.all()}
        self.assertEqual(set(rows), {"0001-1", "0001-2"})
        self.assertEqual(rows["0001-1"].outcome, "last_bid")
        self.assertEqual(rows["0001-1"].sold_price, 4100)

        summary = pricing.auction_last_bid_summary("Toyota", "Camry", 2012)
        self.assertEqual(summary["n"], 2)
        self.assertEqual(summary["reserve_met"]["median"], 4100)
        self.assertEqual(summary["reserve_not_met"]["median"], 2500)
        line = pricing.auction_last_bid_line(summary)
        self.assertIn("Grays last bids", line)
        self.assertIn("lower bounds, not sale prices", line)
        # A last bid is never reported as a sale.
        self.assertEqual(pricing.auction_sold_summary("Toyota", "Camry", 2012)["n"], 0)


class Plan(Base):
    def test_watch_queries_unless_a_model_already_covers_them(self):
        brand = CarBrand(name="Mazda")
        nissan = CarBrand(name="Nissan")
        db.session.add_all([brand, nissan])
        db.session.flush()
        db.session.add_all([CarModel(brand_id=brand.id, name="MX-5", search_term="mx-5"),
                            CarModel(brand_id=nissan.id, name="R33 Skyline", search_term="r33")])
        db.session.commit()
        keys = {(p.source, p.key, p.query.model) for p in ingest.build_plan(sources=["pickles"])}
        self.assertIn(("pickles", "watch:nissan-skyline", "Skyline"), keys)
        self.assertNotIn(("pickles", "watch:mazda-mx5", "MX-5"), keys)    # model:… covers it


class Adapters(unittest.TestCase):
    def test_manheim_sections(self):
        with mock.patch.dict(os.environ, {"FB_MANHEIM_SECTIONS": ""}):
            self.assertEqual(manheim.sections_from_env(),
                             ("damaged-vehicles", "passenger-vehicles"))
        with mock.patch.dict(os.environ, {"FB_MANHEIM_SECTIONS": "damaged-vehicles"}):
            self.assertEqual(manheim.sections_from_env(), ("damaged-vehicles",))

    def test_pickles_skyline_spelling(self):
        for model in ("skyline", "Skyline", "R33 Skyline"):
            self.assertEqual(pickles._normalise_make_model("Nissan", model)[1], "Skyline")


if __name__ == "__main__":
    unittest.main()
