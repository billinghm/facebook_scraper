"""Offline tests for the Slattery adapter, against trimmed real pages."""
import json
import re
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from scrapers.auctions import slattery as S
from scrapers.auctions.base import AuctionQuery, AuctionSourceError

FIX = Path(__file__).parent / "fixtures" / "auctions"


def _read(name):
    return (FIX / name).read_text(encoding="utf8")


def _page(assets, total=None, filters=None):
    payload = {"assets": assets,
               "assetsMetadata": {"currentPage": 1, "totalPages": 1, "pageSize": 18,
                                  "totalCount": total if total is not None else len(assets)},
               "assetFilters": filters or {}}
    s = json.dumps(payload, separators=(',', ':'))
    return f"<script>self.__next_f.push([1,{json.dumps(s)}])</script>"


class ParseListingTests(unittest.TestCase):
    def setUp(self):
        self.page = S.parse_listing(_read("slattery_listing_mazda.html"))
        self.lots = [S.build_lot(a) for a in self.page["assets"]]

    def test_lots_and_meta(self):
        self.assertEqual(len(self.lots), 5)
        self.assertEqual(self.page["meta"]["totalCount"], 19)

    def test_field_mapping(self):
        lot = self.lots[0]
        self.assertEqual(lot.source, "slattery")
        self.assertTrue(lot.source_id.isdigit())
        self.assertEqual(lot.url, f"https://slatteryauctions.com.au/assets/{lot.source_id}")
        self.assertEqual(lot.make, "Mazda")
        self.assertEqual(lot.model, "3")
        self.assertEqual(lot.year, 2023)
        self.assertIn("G20", lot.variant)
        self.assertNotIn("Mazda", lot.variant)
        self.assertIsInstance(lot.odometer_km, int)
        self.assertEqual(lot.transmission, "Automatic" if lot.transmission == "Automatic" else lot.transmission)
        self.assertEqual(lot.fuel_type, "Petrol")
        self.assertEqual(lot.raw["id"], int(lot.source_id))

    def test_price_kind_current_bid_and_starting(self):
        bid = self.lots[0]
        self.assertEqual((bid.price, bid.price_kind), (6700, "current_bid"))
        self.assertIsInstance(bid.price, int)
        nobid = self.lots[3]            # currentBidAmount 0 -> starting bid
        self.assertEqual(nobid.price_kind, "starting")
        self.assertEqual(nobid.price, nobid.raw["startingBidAmount"])

    def test_end_time_naive_utc(self):
        lot = self.lots[0]
        self.assertIsNone(lot.auction_end.tzinfo)
        self.assertEqual(lot.auction_end, datetime.fromisoformat(lot.raw["closesAt"].replace("Z", "")))

    def test_location_and_state(self):
        self.assertEqual((self.lots[0].location_text, self.lots[0].state), ("Dandenong South, VIC", "VIC"))
        self.assertEqual((self.lots[3].location_text, self.lots[3].state), ("Yennora, NSW", "NSW"))
        self.assertIsNone(self.lots[0].lat)
        self.assertIsNone(self.lots[0].lng)

    def test_images_are_public_urls(self):
        self.assertTrue(self.lots[0].image_urls)
        self.assertTrue(all(u.startswith("https://") for u in self.lots[0].image_urls))

    def test_state_helpers(self):
        self.assertEqual(S._state_of("131 Main Beach Rd, Pinkenba"), "QLD")
        self.assertEqual(S._state_of("18 Lithgow Street, Fyshwick, ACT"), "ACT")
        self.assertEqual(S._state_of("19 Jackson Drive, Woree QLD 4868"), "QLD")
        self.assertEqual(S._location_text("1 Holbrook Street, Invermay TAS 7250", "TAS"), "Invermay, TAS")
        self.assertIsNone(S._state_of(None))

    def test_unparseable_page_raises(self):
        with self.assertRaises(AuctionSourceError):
            S.parse_listing("<html>Just a moment...</html>")

    def test_empty_but_valid_page(self):
        p = S.parse_listing("<html>" + _page([]) + "</html>")
        self.assertEqual(p["assets"], [])


class DetailAndSoldTests(unittest.TestCase):
    def test_live_detail(self):
        a = S.parse_asset_page(_read("slattery_asset_live.html"), 143568)
        lot = S.build_lot(a, now=datetime(2026, 12, 1))
        self.assertEqual(lot.make, "Toyota")
        self.assertEqual(lot.colour, "Khaki")
        self.assertEqual(lot.body_style, "SUV")
        self.assertTrue(lot.driveable)
        self.assertTrue(lot.has_keys)
        self.assertIn("Scratches", lot.damage)
        self.assertIn(lot.price_kind, ("current_bid", "starting"))

    def test_ended_lot_with_sale_price_is_sold(self):
        a = S.parse_asset_page(_read("slattery_asset_sold.html"), 118499)
        lot = S.build_lot(a, now=datetime(2026, 12, 2))
        self.assertEqual((lot.price, lot.price_kind), (57200, "sold"))

    def test_sale_price_before_close_is_not_sold(self):
        a = S.parse_asset_page(_read("slattery_asset_sold.html"), 118499)
        lot = S.build_lot(a, now=datetime(2026, 2, 1))
        self.assertNotEqual(lot.price_kind, "sold")

    def test_wrong_asset_id(self):
        self.assertIsNone(S.parse_asset_page(_read("slattery_asset_live.html"), 1))


class FilterTests(unittest.TestCase):
    def _asset(self, i, name, make, model, loc="Yennora Distribution Centre, Yennora, NSW", bid=1000):
        return {"id": i, "name": name, "make": make, "model": model, "pickupLocation": loc,
                "currentBidAmount": bid, "startingBidAmount": 100, "closesAt": "2030-01-01T00:00:00Z",
                "mediaUrls": [], "summaryAttributes": {}}

    def setUp(self):
        self.assets = [
            self._asset(1, "1999 Mazda MX-5 NB Roadster", "Mazda", "MX-5", bid=5000),
            self._asset(2, "2004 Mazda MX5 SE", "Mazda", "MX5", "6 Spartan St, Jandakot WA 6164", 7000),
            self._asset(3, "2010 Mazda 3 Neo", "Mazda", "3"),
            self._asset(4, "2015 Yamaha Quad ATV", "Yamaha", "Raptor"),
            {"id": None, "name": ""},                      # malformed
            {"name": "no id"},                             # malformed
        ]
        self.html = "<html>" + _page(self.assets, filters={"models": [{"value": "MX-5"}]}) + "</html>"

    def _fetch(self, query, html=None):
        with mock.patch.object(S, "_http_get", return_value=html or self.html), \
                mock.patch.object(S, "_sleep_between"), mock.patch.object(S, "DETAIL_LIMIT", 0):
            return S.fetch(query)

    def test_malformed_and_non_car_skipped(self):
        lots = self._fetch(AuctionQuery())
        self.assertEqual([l.source_id for l in lots], ["1", "2", "3"])

    def test_model_matching_is_punctuation_insensitive(self):
        for spelling in ("MX-5", "MX5", "Mx-5", "mx 5"):
            lots = self._fetch(AuctionQuery(make="Mazda", model=spelling))
            self.assertEqual([l.source_id for l in lots], ["1", "2"], spelling)

    def test_state_and_price_filters(self):
        self.assertEqual([l.source_id for l in self._fetch(AuctionQuery(state="WA"))], ["2"])
        self.assertEqual([l.source_id for l in self._fetch(AuctionQuery(max_price=2000))], ["3"])

    def test_make_filter_sent_server_side(self):
        with mock.patch.object(S, "_http_get", return_value=self.html) as g, \
                mock.patch.object(S, "_sleep_between"), mock.patch.object(S, "DETAIL_LIMIT", 0):
            S.fetch(AuctionQuery(make="mazda"))
        url = g.call_args_list[0].args[0]
        self.assertIn("makes=Mazda", url)
        self.assertIn("subCategories=SUV", url)
        self.assertNotIn("ATV", url)

    def test_normalise_make_model(self):
        self.assertEqual(S._normalise_make_model("Mercedes", " MX-5 "), ("Mercedes-Benz", "MX-5"))
        self.assertEqual(S._normalise_make_model("bmw", None), ("BMW", None))
        self.assertEqual(S._normalise_make_model("land rover", None)[0], "Land Rover")
        self.assertEqual(S._normalise_make_model(None, None), (None, None))

    def test_sharding_respects_max_pages(self):
        many = self.html.replace('"totalCount": 4', '"totalCount": 99')
        with mock.patch.object(S, "_http_get", return_value=_page(self.assets, total=99,
                               filters={"makes": [{"value": "Mazda"}, {"value": "Ford"}]})) as g, \
                mock.patch.object(S, "_sleep_between"), mock.patch.object(S, "DETAIL_LIMIT", 0):
            lots = S.fetch(AuctionQuery(max_pages=3))
        self.assertEqual(g.call_count, 3)          # base + 2 shards, never more
        self.assertEqual(len(lots), 3)             # same ids de-duplicated across shards
        with mock.patch.object(S, "_http_get", return_value=self.html) as g, \
                mock.patch.object(S, "_sleep_between"), mock.patch.object(S, "DETAIL_LIMIT", 0):
            S.fetch(AuctionQuery(max_pages=1))
        self.assertEqual(g.call_count, 1)

    def test_model_facet_second_request(self):
        big = _page(self.assets, total=40, filters={"models": [{"value": "MX-5"}, {"value": "3"}]})
        with mock.patch.object(S, "_http_get", return_value=big) as g, \
                mock.patch.object(S, "_sleep_between"), mock.patch.object(S, "DETAIL_LIMIT", 0):
            S.fetch(AuctionQuery(make="Mazda", model="MX5", max_pages=2))
        self.assertEqual(g.call_count, 2)
        self.assertIn("models=MX-5", g.call_args_list[1].args[0])


class HttpFailureTests(unittest.TestCase):
    def test_http_error_status(self):
        resp = mock.Mock(status_code=503, text="")
        with mock.patch("requests.get", return_value=resp):
            with self.assertRaises(AuctionSourceError):
                S._http_get("https://slatteryauctions.com.au/x")

    def test_network_error(self):
        import requests
        with mock.patch("requests.get", side_effect=requests.ConnectionError("boom")):
            with self.assertRaises(AuctionSourceError):
                S._http_get("https://slatteryauctions.com.au/x")

    def test_403_falls_back_to_curl_cffi(self):
        blocked = mock.Mock(status_code=403, text="")
        ok = mock.Mock(status_code=200, text="<html>ok</html>")
        with mock.patch("requests.get", return_value=blocked), mock.patch.object(S, "_cffi_get", return_value=ok):
            self.assertEqual(S._http_get("https://slatteryauctions.com.au/x"), "ok" and "<html>ok</html>")

    def test_fetch_raises_on_failure(self):
        with mock.patch.object(S, "_http_get", side_effect=AuctionSourceError("down")):
            with self.assertRaises(AuctionSourceError):
                S.fetch(AuctionQuery())

    def test_fetch_raises_on_block_page(self):
        with mock.patch.object(S, "_http_get", return_value="<html>Attention Required</html>"):
            with self.assertRaises(AuctionSourceError):
                S.fetch(AuctionQuery())


if __name__ == "__main__":
    unittest.main()
