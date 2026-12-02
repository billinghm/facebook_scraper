"""Auction ingestion: lots become listings, and nothing Facebook-specific touches them.

No network and no real adapters: a fake adapter module is injected through
``ingest._ADAPTERS``. Run from apps/ with

    python -m unittest discover -s facebook_scraper/tests -t .
"""
import os
import shutil
import sys
import tempfile
import types
import unittest
from datetime import timedelta
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(HERE))          # apps/

from facebook_scraper import pricing
from facebook_scraper.analysis import fixers, galleries, mx5_parts
from facebook_scraper.db_instance import db
from facebook_scraper.matcher import haversine_km, run_matching
from facebook_scraper.models import (VEHICLE_CATEGORY_ID, AuctionScanState, CarBrand,
                                     CarModel, CategoryTerm, Listing, ListingPhoto,
                                     SearchCategory, SearchLocation, auction_price_text,
                                     utcnow)
from facebook_scraper.scrapers import detail, search
from facebook_scraper.scrapers.auctions import ingest, yards
from facebook_scraper.scrapers.auctions.base import AuctionLot, AuctionSourceError
from facebook_scraper.tests.test_fixer_categories import make_app


def lot(source_id="1", source="pickles", **kw):
    fields = dict(
        source=source, source_id=source_id, url=f"https://example.test/{source}/{source_id}",
        title="2001 Mazda MX-5", make="Mazda", model="MX-5", year=2001,
        location_text="Eagle Farm, QLD", state="QLD", lat=-27.4372, lng=153.0795,
        price=1200.0, price_kind="current_bid",
        auction_end=utcnow() + timedelta(days=2),
        damage="Front impact", wovr="Repairable write-off",
        driveable=False, starts=False, has_keys=True,
        description="Sold as is.", image_urls=["https://img.test/a.jpg", "https://img.test/b.jpg"],
        raw={"lot": source_id})
    fields.update(kw)
    return AuctionLot(**fields)


class FakeAdapter:
    """Stands in for a scrapers/auctions/<source>.py module."""

    def __init__(self, source="pickles", lots=None, error=None):
        self.SOURCE = source
        self.lots = lots or []
        self.error = error
        self.queries = []

    def fetch(self, query):
        self.queries.append(query)
        if self.error:
            raise self.error
        return list(self.lots)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.client = self.app.test_client()
        env = mock.patch.dict(os.environ, {"FB_AUCTION_SOURCES": "pickles"})
        env.start()
        self.addCleanup(env.stop)
        reg = mock.patch.dict(ingest._ADAPTERS, {}, clear=True)
        reg.start()
        self.addCleanup(reg.stop)
        # Never download anything: photo caching is exercised separately.
        img = mock.patch.object(ingest.images, "cache_image", return_value=None)
        img.start()
        self.addCleanup(img.stop)

        mazda = CarBrand(name="Mazda")
        db.session.add(mazda)
        db.session.flush()
        self.mx5 = CarModel(brand_id=mazda.id, name="MX-5", search_term="mx-5",
                            aliases="mx5, miata")
        db.session.add(self.mx5)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def install(self, adapter):
        ingest._ADAPTERS[adapter.SOURCE] = adapter
        return adapter

    def local_category(self, radius=75, terms=("does not start",), max_price=10000):
        brisbane = SearchLocation(name="Brisbane", latitude=-27.47, longitude=153.03,
                                  radius_km=500)
        db.session.add(brisbane)
        db.session.flush()
        cat = SearchCategory(name="Fixer Cars", location_id=brisbane.id, radius_km=radius,
                             max_price=max_price, min_price=300)
        db.session.add(cat)
        db.session.flush()
        for term in terms:
            db.session.add(CategoryTerm(category_id=cat.id, term=term, search=True))
        db.session.commit()
        return cat


class Upsert(Base):
    def test_a_lot_becomes_a_listing_and_a_second_run_changes_nothing(self):
        adapter = self.install(FakeAdapter(lots=[lot("1")]))
        first = ingest.run()
        self.assertEqual((first["seen"], first["new"]), (1, 1))
        second = ingest.run()
        self.assertEqual((second["seen"], second["new"]), (1, 0))

        self.assertEqual(Listing.query.count(), 1)
        row = db.session.get(Listing, "pickles-1")
        self.assertEqual(row.source, "pickles")
        self.assertTrue(row.is_auction)
        self.assertIsNotNone(row.detail_fetched_at)             # complete at ingest
        self.assertEqual(row.formatted_price, "bid $1,200")
        self.assertEqual((row.damage, row.wovr, row.driveable, row.starts, row.has_keys),
                         ("Front impact", "Repairable write-off", False, False, True))
        self.assertEqual(row.location_state, "QLD")
        self.assertEqual([p.idx for p in row.photos], [0, 1])       # not duplicated
        self.assertEqual(len(row.price_history), 1)
        # Per run: the MX-5 model, plus the nationwide Skyline watch (the MX-5
        # watch is skipped: the enabled MX-5 model already searches it).
        self.assertEqual(len(adapter.queries), 4)
        self.assertEqual(sorted({(q.make, q.model) for q in adapter.queries}),
                         [("Mazda", "MX-5"), ("Nissan", "Skyline")])

    def test_price_history_follows_changes_only(self):
        adapter = self.install(FakeAdapter(lots=[lot("1", price=1200.0)]))
        ingest.run()
        adapter.lots = [lot("1", price=1200.0)]
        ingest.run()
        adapter.lots = [lot("1", price=1500.0)]
        ingest.run()
        row = db.session.get(Listing, "pickles-1")
        self.assertEqual([p.price_amount for p in row.price_history], [1200.0, 1500.0])
        self.assertEqual(row.price_amount, 1500.0)

    def test_token_opening_bids_are_not_prices(self):
        self.assertEqual(auction_price_text("starting", 1.0), "starting bid")
        self.assertEqual(auction_price_text("current_bid", 10.0), "starting bid")
        self.assertEqual(auction_price_text("starting", 1000.0), "starting bid")
        self.assertEqual(auction_price_text("current_bid", 1000.0), "bid $1,000")
        self.assertEqual(auction_price_text("current_bid", 50.0), "bid $50")
        self.assertEqual(auction_price_text("buy_now", 10.0), "buy now $10")
        self.install(FakeAdapter(lots=[
            lot("a", price=1.0, price_kind="starting"),
            lot("b", price=1000.0, price_kind="starting"),
            lot("c", price=25.0, price_kind="current_bid"),
            lot("d", price=3500.0, price_kind="current_bid")]))
        ingest.run()
        for lot_id in "abc":
            row = db.session.get(Listing, f"pickles-{lot_id}")
            self.assertIsNone(row.price_amount, lot_id)
            self.assertEqual(row.formatted_price, "starting bid")
        self.assertEqual(db.session.get(Listing, "pickles-d").price_amount, 3500.0)

    def test_a_token_bid_never_sorts_or_filters_as_cheap(self):
        self.install(FakeAdapter(lots=[
            lot("opening", price=1.0, price_kind="starting"), lot("real", price=3500.0)]))
        ingest.run()
        for lot_id in ("opening", "real"):
            db.session.get(Listing, f"pickles-{lot_id}").car_model_id = self.mx5.id
        db.session.commit()
        client = self.app.test_client()
        low = client.get("/facebook/?sort=price_asc&status=all&price_max=100").get_data(as_text=True)
        self.assertNotIn("starting bid", low)
        asc = client.get("/facebook/?sort=price_asc&status=all").get_data(as_text=True)
        self.assertLess(asc.index("bid $3,500"), asc.index("starting bid"))

    def test_no_bids_and_buy_now_read_honestly(self):
        self.assertEqual(auction_price_text("current_bid", None), "no bids")
        self.assertEqual(auction_price_text("buy_now", 3000.0), "buy now $3,000")
        self.assertEqual(auction_price_text("guide", None), "no price")
        self.install(FakeAdapter(lots=[lot("2", price=None)]))
        ingest.run()
        self.assertEqual(db.session.get(Listing, "pickles-2").formatted_price, "no bids")

    def test_a_sparse_refetch_does_not_blank_known_attributes(self):
        adapter = self.install(FakeAdapter(lots=[lot("1", odometer_km=123456)]))
        ingest.run()
        adapter.lots = [lot("1", odometer_km=None, year=None)]
        ingest.run()
        row = db.session.get(Listing, "pickles-1")
        self.assertEqual((row.odometer_km, row.year), (123456, 2001))

    def test_malformed_lots_are_skipped_not_fatal(self):
        self.install(FakeAdapter(lots=[lot("ok"), lot(""), lot("bad id!"), "junk",
                                       lot("x", source="grays")]))
        stats = ingest.run()
        self.assertEqual(stats["seen"], 1)
        self.assertEqual([l.fb_id for l in Listing.query.all()], ["pickles-ok"])

    def test_description_carries_the_condition_facts(self):
        self.assertEqual(
            ingest.facts_line(lot()),
            "Damage: Front impact. Repairable write-off. Not driveable. "
            "Does not start. Non runner. Keys available.")
        self.assertEqual(ingest.facts_line(lot(damage=None, wovr="Statutory", driveable=True,
                                               starts=True, has_keys=False)),
                         "Write-off status: Statutory. Driveable. Starts. No keys.")
        self.assertEqual(ingest.facts_line(lot(damage=None, wovr=None, driveable=None,
                                               starts=None, has_keys=None)), "")
        self.install(FakeAdapter(lots=[lot("1")]))
        ingest.run()
        ingest.run()                                              # idempotent, not appended twice
        text = db.session.get(Listing, "pickles-1").description
        self.assertTrue(text.startswith("Sold as is.\n\nDamage: Front impact."))
        self.assertEqual(text.count("Does not start"), 1)

    def test_prompt_dict_says_what_the_price_is(self):
        self.install(FakeAdapter(lots=[lot("1")]))
        ingest.run()
        data = db.session.get(Listing, "pickles-1").to_prompt_dict()
        self.assertEqual(data["source"], "pickles")
        self.assertIn("current bid", data["price_note"])
        self.assertIn("not an asking price", data["price_note"])
        self.assertIs(data["driveable"], False)
        self.assertEqual(data["write_off_status"], "Repairable write-off")
        self.assertIn("auction_ends", data)

    def test_photos_rows_respect_the_gallery_limit(self):
        with mock.patch.dict(os.environ, {"FB_MAX_GALLERY": "1"}):
            self.install(FakeAdapter(lots=[lot("1")]))
            ingest.run()
        self.assertEqual(ListingPhoto.query.count(), 1)

    def test_thumbnails_only_for_classified_lots(self):
        self.install(FakeAdapter(lots=[lot("1"), lot("2", title="Toyota Camry", make="Toyota",
                                                     model="Camry")]))
        ingest.run()
        run_matching()
        with mock.patch.object(ingest.images, "cache_image", return_value="listing_photos/x.jpg") as c:
            stats = ingest.cache_photos()
        self.assertEqual(stats["cached"], 1)
        self.assertEqual(db.session.get(Listing, "pickles-1").thumbnail_path, "listing_photos/x.jpg")
        self.assertIsNone(db.session.get(Listing, "pickles-2").thumbnail_path)
        c.assert_called_once()


def end_auction(*lot_ids, ago=timedelta(hours=1)):
    """Let the clock pass the end of lots that were stored while still live."""
    for lot_id in lot_ids:
        db.session.get(Listing, f"pickles-{lot_id}").auction_end = utcnow() - ago
    db.session.commit()


class Lifecycle(Base):
    def test_ended_lots_not_seen_again_go_inactive(self):
        adapter = self.install(FakeAdapter(lots=[
            lot("over"), lot("future"), lot("still-listed")]))
        ingest.run()
        for lot_id in ("over", "future", "still-listed"):
            self.assertTrue(db.session.get(Listing, f"pickles-{lot_id}").is_active)

        end_auction("over", "still-listed")
        adapter.lots = [lot("still-listed", auction_end=utcnow() - timedelta(hours=1))]
        stats = ingest.run()
        self.assertEqual(stats["expired"], 1)           # "over" was not returned
        self.assertFalse(db.session.get(Listing, "pickles-over").is_active)
        self.assertTrue(db.session.get(Listing, "pickles-future").is_active)   # not over yet
        # Returned again but already over: seeing it does not bring it back.
        self.assertFalse(db.session.get(Listing, "pickles-still-listed").is_active)

    def test_a_lot_the_adapter_returns_as_sold_or_already_ended_is_stored_inactive(self):
        past = utcnow() - timedelta(minutes=20)
        self.install(FakeAdapter(lots=[
            lot("sold", price=4300.0, price_kind="sold", auction_end=past),
            lot("sold-no-end", price=900.0, price_kind="sold", auction_end=None),
            lot("closed", price=2000.0, price_kind="current_bid", auction_end=past),
            lot("live", price=2000.0, price_kind="current_bid")]))
        ingest.run()
        sold = db.session.get(Listing, "pickles-sold")
        self.assertEqual((sold.is_active, sold.is_sold), (False, True))
        self.assertEqual(sold.price_amount, 4300.0)
        self.assertEqual([p.price_amount for p in sold.price_history], [4300.0])
        self.assertEqual((db.session.get(Listing, "pickles-sold-no-end").is_active,
                          db.session.get(Listing, "pickles-sold-no-end").is_sold), (False, True))
        closed = db.session.get(Listing, "pickles-closed")
        self.assertEqual((closed.is_active, closed.is_sold), (False, False))
        self.assertTrue(db.session.get(Listing, "pickles-live").is_active)

    def test_a_live_lot_that_then_closes_keeps_its_sale_price_in_history(self):
        adapter = self.install(FakeAdapter(lots=[lot("1", price=2000.0)]))
        ingest.run()
        adapter.lots = [lot("1", price=2750.0, price_kind="sold",
                            auction_end=utcnow() - timedelta(minutes=2))]
        ingest.run()
        row = db.session.get(Listing, "pickles-1")
        self.assertEqual((row.is_active, row.is_sold, row.price_amount), (False, True, 2750.0))
        self.assertEqual([p.price_amount for p in row.price_history], [2000.0, 2750.0])

    def test_a_stored_end_time_still_governs_when_the_payload_has_none(self):
        adapter = self.install(FakeAdapter(lots=[lot("1")]))
        ingest.run()
        end_auction("1")
        adapter.lots = [lot("1", auction_end=None)]
        ingest.run()
        self.assertFalse(db.session.get(Listing, "pickles-1").is_active)

    def test_a_soft_close_extension_reactivates(self):
        adapter = self.install(FakeAdapter(lots=[lot("1")]))
        ingest.run()
        end_auction("1")
        adapter.lots = []
        ingest.run()
        self.assertFalse(db.session.get(Listing, "pickles-1").is_active)
        later = utcnow() + timedelta(minutes=5)
        adapter.lots = [lot("1", auction_end=later)]
        ingest.run()
        row = db.session.get(Listing, "pickles-1")
        self.assertTrue(row.is_active)
        self.assertEqual(row.auction_end, later)

    def test_a_failed_source_expires_nothing(self):
        adapter = self.install(FakeAdapter(lots=[lot("1")]))
        ingest.run()
        end_auction("1")
        adapter.error = AuctionSourceError("blocked")
        stats = ingest.run()
        self.assertEqual(stats["expired"], 0)
        self.assertTrue(db.session.get(Listing, "pickles-1").is_active)

    def test_lots_with_no_end_time_expire_only_when_long_unseen(self):
        adapter = self.install(FakeAdapter(lots=[lot("1", auction_end=None), lot("2", auction_end=None)]))
        ingest.run()
        old = db.session.get(Listing, "pickles-2")
        old.last_seen_at = utcnow() - timedelta(days=ingest.NO_END_STALE_DAYS + 1)
        db.session.commit()
        adapter.lots = [lot("1", auction_end=None)]
        ingest.run()
        self.assertTrue(db.session.get(Listing, "pickles-1").is_active)
        self.assertFalse(db.session.get(Listing, "pickles-2").is_active)


class Isolation(Base):
    def test_one_failing_source_does_not_stop_the_others(self):
        broken = self.install(FakeAdapter("pickles", error=AuctionSourceError("cloudflare")))
        good = self.install(FakeAdapter("manheim", lots=[lot("9", source="manheim")]))
        os.environ["FB_AUCTION_SOURCES"] = "pickles,manheim,grays"
        # Stand in for an adapter that failed to import (None is what
        # load_adapter caches for one), so it is reported, not fatal.
        with mock.patch.dict(ingest._ADAPTERS, {"grays": None}):
            stats = ingest.run()
        self.assertEqual(list(stats["failed"]), ["pickles"])
        self.assertEqual(stats["unavailable"], ["grays"])
        self.assertEqual(stats["new"], 1)
        self.assertIsNotNone(db.session.get(Listing, "manheim-9"))
        self.assertEqual(len(broken.queries), 1)        # not hammered for the rest of the run
        self.assertEqual(len(good.queries), 2)          # MX-5 model + Skyline watch
        state = db.session.get(AuctionScanState, ("pickles", f"model:{self.mx5.id}"))
        self.assertEqual(state.last_error, "cloudflare")

    def test_a_crashing_adapter_is_contained_too(self):
        self.install(FakeAdapter("pickles", error=ValueError("schema changed")))
        self.install(FakeAdapter("manheim", lots=[lot("9", source="manheim")]))
        os.environ["FB_AUCTION_SOURCES"] = "pickles,manheim"
        stats = ingest.run()
        self.assertIn("ValueError", stats["failed"]["pickles"])
        self.assertEqual(stats["new"], 1)

    def test_a_missing_or_broken_adapter_module_disables_only_itself(self):
        with mock.patch.dict(ingest._ADAPTERS, clear=True):
            # Imported lazily by name: one that is missing, or fails to import
            # for any reason, comes back None and nothing else is affected.
            with mock.patch.object(ingest.importlib, "import_module",
                                   side_effect=ModuleNotFoundError("absent")):
                self.assertIsNone(ingest.load_adapter("slattery"))
            with mock.patch.object(ingest.importlib, "import_module",
                                   side_effect=SyntaxError("broken")):
                self.assertIsNone(ingest.load_adapter("grays"))
            with mock.patch.object(ingest.importlib, "import_module",
                                   return_value=types.SimpleNamespace(SOURCE="x")):
                self.assertIsNone(ingest.load_adapter("manheim"))      # no fetch()

    def test_unknown_sources_in_the_env_are_ignored(self):
        os.environ["FB_AUCTION_SOURCES"] = "pickles, nonsense"
        self.assertEqual(ingest.enabled_sources(), ["pickles"])
        os.environ["FB_AUCTION_SOURCES"] = ""
        self.assertEqual(ingest.enabled_sources(), list(ingest.SOURCES))


class QueryPlan(Base):
    def test_plan_has_a_query_per_model_and_per_local_category(self):
        cat = self.local_category()
        db.session.add(SearchCategory(name="National"))        # not local: not planned
        db.session.commit()
        plan = ingest.build_plan(["pickles", "grays"], pages=2)
        # Per source: the MX-5 model, the local category, the Skyline watch.
        self.assertEqual(len(plan), 6)
        watch = next(p for p in plan if p.key == "watch:nissan-skyline" and p.source == "grays")
        self.assertEqual((watch.query.make, watch.query.model, watch.query.state),
                         ("Nissan", "Skyline", None))
        model_q = next(p for p in plan if p.key == f"model:{self.mx5.id}" and p.source == "grays")
        self.assertEqual((model_q.query.make, model_q.query.model, model_q.query.state,
                          model_q.query.max_pages), ("Mazda", "MX-5", None, 2))
        cat_q = next(p for p in plan if p.key == f"category:{cat.id}")
        self.assertEqual((cat_q.query.state, cat_q.query.max_price, cat_q.query.make),
                         ("QLD", 10000, None))

    def test_budget_rotates_by_staleness(self):
        self.local_category()
        adapter = self.install(FakeAdapter(lots=[]))
        ingest.run(budget=1)
        ingest.run(budget=1)
        self.assertEqual(len(adapter.queries), 2)
        self.assertNotEqual(adapter.queries[0], adapter.queries[1])     # the other one came round
        self.assertEqual(AuctionScanState.query.count(), 2)
        with mock.patch.dict(os.environ, {"FB_AUCTION_BUDGET": "0"}):
            self.assertEqual(ingest.run()["queries"], 0)


class Geography(Base):
    def test_distance_admits_by_anchor_and_radius(self):
        self.local_category(radius=75)
        self.install(FakeAdapter(lots=[
            lot("near"),                                                   # Eagle Farm
            lot("far", location_text="Rocklea, QLD", lat=-23.38, lng=150.5),   # Rockhampton
            lot("perth", location_text="Welshpool, WA", state="WA", lat=-31.99, lng=115.95),
            lot("nowhere", location_text="Back of Bourke, NSW", state="NSW", lat=None, lng=None)]))
        ingest.run()
        run_matching()
        member = {l.fb_id for l in SearchCategory.query.one().listings}
        self.assertEqual(member, {"pickles-near"})
        self.assertLess(haversine_km(-27.47, 153.03, -27.4372, 153.0795), 10)

    def test_coordinates_fall_back_to_the_yard_table(self):
        self.local_category()
        self.install(FakeAdapter(lots=[
            lot("1", location_text="Pinkenba, QLD", lat=None, lng=None)]))
        ingest.run()
        row = db.session.get(Listing, "pickles-1")
        self.assertAlmostEqual(row.location_lat, -27.43, places=2)
        run_matching()
        self.assertEqual([c.name for c in row.categories], ["Fixer Cars"])

    def test_unplaceable_lot_is_not_admitted_to_a_geo_gated_category(self):
        self.local_category()
        self.install(FakeAdapter(lots=[
            lot("1", location_text="Somewhere, QLD", lat=None, lng=None)]))
        ingest.run()
        run_matching()
        self.assertEqual(db.session.get(Listing, "pickles-1").categories, [])

    def test_auction_price_rules_in_a_category(self):
        self.local_category()          # min 300, max 10000
        self.install(FakeAdapter(lots=[
            lot("opening", price=1.0), lot("over", price=12000.0), lot("none", price=None)]))
        ingest.run()
        run_matching()
        member = {l.fb_id for l in SearchCategory.query.one().listings}
        # A $1 opening bid is not "under the floor" and not a placeholder; a bid
        # past the ceiling is out of reach.
        self.assertEqual(member, {"pickles-opening", "pickles-none"})
        self.assertFalse(db.session.get(Listing, "pickles-opening").price_is_placeholder)

    def test_model_matching_works_like_any_listing(self):
        self.install(FakeAdapter(lots=[lot("1"), lot("2", title="2010 Toyota Camry",
                                                     make="Toyota", model="Camry")]))
        ingest.run()
        run_matching()
        self.assertEqual(db.session.get(Listing, "pickles-1").car_model_id, self.mx5.id)
        self.assertIsNone(db.session.get(Listing, "pickles-2").car_model_id)

    def test_locate(self):
        self.assertEqual(yards.locate("Eagle Farm, QLD", "QLD"), (-27.4372, 153.0795))
        self.assertEqual(yards.locate("PICKLES (Pinkenba)")[0], -27.43)
        self.assertEqual(yards.locate("Gold Coast QLD")[0], -28.0167)
        self.assertIsNone(yards.locate("Sunshine, QLD", "QLD"))     # Melbourne's Sunshine is VIC
        self.assertIsNone(yards.locate("nowhere in particular"))
        self.assertIsNone(yards.locate(None))
        for name in ("eagle farm", "pinkenba", "yatala", "cairns", "townsville",
                     "brendale", "rocklea", "toowoomba"):
            self.assertIn(name, yards.YARDS)
        self.assertEqual(yards.nearest_state(-27.47, 153.03), "QLD")


class FacebookPipelineSkipsAuctions(Base):
    def setUp(self):
        super().setUp()
        old = utcnow() - timedelta(days=30)
        self.install(FakeAdapter(lots=[lot("1", auction_end=utcnow() + timedelta(days=1))]))
        ingest.run()
        self.auction = db.session.get(Listing, "pickles-1")
        self.auction.fb_category_id = VEHICLE_CATEGORY_ID       # would otherwise qualify everywhere
        self.auction.year = 2001
        self.auction.last_seen_at = old
        self.auction.detail_fetched_at = None                   # even un-enriched...
        db.session.commit()

    def test_detail_and_recheck_never_fetch_them(self):
        with mock.patch.object(detail, "fetch_detail",
                               side_effect=AssertionError("fetched an auction lot")):
            self.assertEqual(detail.main()["attempted"], 0)
            self.auction.detail_fetched_at = utcnow()
            self.assertEqual(detail.recheck()["checked"], 0)

    def test_fetch_detail_refuses_non_facebook_ids_outright(self):
        with mock.patch.object(detail._http, "get", side_effect=AssertionError("network")):
            self.assertEqual(detail.fetch_detail("pickles-1"), (None, False))

    def test_the_gallery_never_refetches_from_facebook(self):
        self.auction.photos[0].local_path = None
        with mock.patch.object(detail, "fetch_detail",
                               side_effect=AssertionError("refetched")), \
             mock.patch.object(detail.images, "cache_image", return_value=None):
            self.assertEqual(detail.ensure_gallery(self.auction), 0)
        self.assertFalse(galleries.needs_repair(self.auction))
        self.auction.detail_fetched_at = utcnow() - timedelta(days=400)
        self.assertFalse(galleries.needs_repair(self.auction))

    def test_staleness_does_not_deactivate_them(self):
        self.assertEqual(search.deactivate_stale(), 0)
        self.assertTrue(db.session.get(Listing, "pickles-1").is_active)
        # ...while the same unclassified listing from Facebook is retired.
        db.session.add(Listing(fb_id="123", title="Tyres", last_seen_at=utcnow() - timedelta(days=30)))
        db.session.commit()
        self.assertEqual(search.deactivate_stale(), 1)

    def test_pricing_comparables_exclude_bids(self):
        def fb(fb_id, **kw):
            row = Listing(fb_id=fb_id, title="2001 Mazda MX-5", make="Mazda", model="MX-5",
                          year=2001, price_amount=6000.0, formatted_price="A$6,000",
                          fb_category_id=VEHICLE_CATEGORY_ID, odometer_km=150000,
                          location_state="QLD", location_text="Brisbane, QLD",
                          last_seen_at=utcnow(), first_seen_at=utcnow(), is_active=True,
                          detail_fetched_at=utcnow(), **kw)
            db.session.add(row)
            return row

        fb("111")
        self.auction.price_amount = 6000.0
        self.auction.last_seen_at = utcnow()
        self.auction.odometer_km = 150000
        self.auction.damage = None
        self.auction.description = "Good car."
        self.auction.location_state = "QLD"
        db.session.commit()
        ids = {c.listing_id if hasattr(c, "listing_id") else c.fb_id
               for c in pricing.load_pool()}
        self.assertNotIn("pickles-1", ids)
        self.assertIn("111", ids)       # the filter is doing the excluding, not the rules
        self.assertEqual(rule_report_total(), 1)

    def test_fixer_report_excludes_auction_lots(self):
        cat = SearchCategory(name=fixers.CATEGORY_NAME)
        db.session.add(cat)
        db.session.commit()
        common = dict(is_active=True, is_sold=False, location_state="QLD",
                      location_text="Brisbane, QLD", last_seen_at=utcnow(),
                      first_seen_at=utcnow(), fb_category_id=VEHICLE_CATEGORY_ID,
                      price_amount=2000.0, year=2005, make="Toyota", model="Camry",
                      is_part=False, detail_fetched_at=utcnow(),
                      description="Runs rough, needs a service.",
                      found_via_category_id=cat.id)
        db.session.add(Listing(fb_id="555", title="2005 Toyota Camry runs rough", **common))
        auction = db.session.get(Listing, "pickles-1")
        for key, value in common.items():
            setattr(auction, key, value)
        auction.title = "2005 Toyota Camry runs rough"
        db.session.commit()
        self.assertEqual([l.fb_id for l in fixers.find_candidates()], ["555"])

    def test_mx5_report_keeps_facebook_and_auction_candidates_apart(self):
        db.session.add(SearchLocation(name="Brisbane", latitude=-27.47, longitude=153.03))
        db.session.commit()
        mx5_parts.setup_category()
        cat = SearchCategory.query.filter_by(name="MX-5 Parts").one()
        self.auction.found_via_category_id = cat.id
        self.auction.last_seen_at = utcnow()
        self.auction.title = "Mazda MX5 front bumper"
        self.auction.description = "MX5"
        db.session.add(Listing(fb_id="777", title="Mazda MX5 front bumper", description="MX5",
                               found_via_category_id=cat.id, last_seen_at=utcnow(),
                               first_seen_at=utcnow(), is_active=True))
        db.session.commit()
        # Facebook candidates never include a lot (it has no Facebook page to
        # fetch); the lot is an AUCTION candidate, judged under its own kind.
        self.assertEqual([l.fb_id for l in mx5_parts.find_facebook_candidates()], ["777"])
        self.assertEqual([l.fb_id for l in mx5_parts.find_auction_candidates()], ["pickles-1"])
        self.assertEqual(sorted(l.fb_id for l in mx5_parts.find_candidates()),
                         ["777", "pickles-1"])


def rule_report_total():
    return pricing.rule_report()["total"]


class Routes(Base):
    def setUp(self):
        super().setUp()
        self.install(FakeAdapter(lots=[lot("1")]))
        ingest.run()
        run_matching()
        db.session.add(Listing(fb_id="900", title="2002 Mazda MX-5", car_model_id=self.mx5.id,
                               formatted_price="A$7,000", price_amount=7000.0,
                               first_seen_at=utcnow(), is_active=True))
        db.session.commit()

    def get(self, query=""):
        return self.client.get(f"/facebook/?{query}").get_data(as_text=True)

    def test_auction_lots_are_shown_by_default_when_classified(self):
        page = self.get()
        self.assertIn("bid $1,200", page)
        self.assertIn("A$7,000", page)

    def test_source_filter(self):
        self.assertIn("2 listing", self.get())
        only_auction = self.get("source=pickles")
        self.assertIn("1 listing", only_auction)
        self.assertIn("bid $1,200", only_auction)
        self.assertNotIn("A$7,000", only_auction)
        only_fb = self.get("source=facebook")
        self.assertIn("A$7,000", only_fb)
        self.assertNotIn("bid $1,200", only_fb)
        self.assertIn("2 listing", self.get("source=nonsense"))        # unknown: ignored
        self.assertIn("1 listing", self.get(f"source=pickles&model_id={self.mx5.id}"))
        self.assertIn("0 listing", self.get("source=grays"))

    def test_card_shows_the_auction_facts_and_links_out(self):
        page = self.get("source=pickles")
        self.assertIn("Pickles", page)
        self.assertIn("ends in", page)
        self.assertIn("Front impact", page)
        self.assertIn("Repairable write-off", page)
        self.assertIn("non-runner", page)
        self.assertIn('href="https://example.test/pickles/1"', page)
        self.assertIn('name="site" value="manheim"', page)       # the site tick-boxes

    def test_pagination_keeps_the_source(self):
        with mock.patch("facebook_scraper.routes.PER_PAGE", 1):
            page = self.get("source=pickles&status=all")
            self.assertNotIn("source=pickles&amp;page", page)           # one page only
            page = self.get("status=all")
            self.assertIn("page=2", page)

    def add_lot(self, fb_id, source, **kw):
        row = Listing(fb_id=fb_id, source=source, title=f"2001 Mazda MX-5 {fb_id}",
                      car_model_id=self.mx5.id, formatted_price="bid $900", price_amount=900.0,
                      first_seen_at=utcnow(), is_active=True,
                      auction_end=kw.pop("auction_end", utcnow() + timedelta(days=1)), **kw)
        db.session.add(row)
        db.session.commit()
        return row

    def test_channel_and_site_filters(self):
        self.add_lot("grays-5", "grays")
        self.add_lot("manheim-6", "manheim")
        self.assertIn("4 listing", self.get())
        self.assertIn("1 listing", self.get("channel=marketplace"))
        self.assertIn("3 listing", self.get("channel=auction"))
        self.assertIn("2 listing", self.get("channel=auction&site=pickles&site=grays"))
        page = self.get("channel=auction&site=grays")
        self.assertIn("1 listing", page)
        self.assertIn("MX-5 grays-5", page)
        # Sites alone narrow the auction houses but keep Marketplace.
        self.assertIn("2 listing", self.get("site=manheim"))
        self.assertIn("4 listing", self.get("channel=nonsense&site=nonsense"))
        # The old single-source links still mean what they meant.
        self.assertIn("1 listing", self.get("source=grays"))
        self.assertIn("1 listing", self.get("source=facebook"))
        page = self.get("channel=auction&site=grays")
        self.assertRegex(page, r'value="auction"\s+selected')
        self.assertRegex(page, r'value="grays"\s+checked')
        self.assertNotRegex(page, r'value="pickles"\s+checked')

    def test_a_lot_leaves_the_page_the_moment_it_ends(self):
        # Still flagged active (the next auction fetch hasn't run), but over.
        self.add_lot("grays-7", "grays", auction_end=utcnow() - timedelta(minutes=5))
        self.add_lot("grays-8", "grays")
        live = self.get("channel=auction&site=grays")
        self.assertIn("1 listing", live)
        self.assertNotIn("MX-5 grays-7", live)
        self.assertIn("1 listing", self.get("channel=auction&site=grays&status=active"))
        gone = self.get("channel=auction&site=grays&status=sold")
        self.assertIn("MX-5 grays-7", gone)
        self.assertIn("ENDED", gone)
        self.assertTrue(db.session.get(Listing, "grays-7").auction_over)
        self.assertFalse(db.session.get(Listing, "grays-8").auction_over)
        self.assertFalse(db.session.get(Listing, "900").auction_over)      # Facebook

    def test_pagination_keeps_channel_and_sites(self):
        self.add_lot("grays-5", "grays")
        self.add_lot("manheim-6", "manheim")
        with mock.patch("facebook_scraper.routes.PER_PAGE", 1):
            page = self.get("channel=auction&site=grays&site=manheim")
        self.assertIn("channel=auction", page)
        self.assertIn("site=grays&amp;site=manheim", page)
        self.assertIn("page=2", page)

    def test_detail_page_for_an_auction_lot(self):
        page = self.client.get("/facebook/listing/pickles-1").get_data(as_text=True)
        self.assertIn("Open on Pickles", page)
        self.assertIn("not an asking price", page)
        self.assertIn("Repairable write-off", page)


if __name__ == "__main__":
    unittest.main()
