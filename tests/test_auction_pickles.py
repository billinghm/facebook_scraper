"""Offline tests for the Pickles auction adapter (fixture-based, no network)."""
import base64
import json
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from scrapers.auctions import pickles
from scrapers.auctions.base import AuctionQuery, AuctionSourceError

FIXTURE = Path(__file__).parent / "fixtures" / "auctions" / "pickles_search.json"


def _payload():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _decode(body: dict) -> dict:
    return json.loads(base64.b64decode(body["data"]))


class FakeResponse:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class ParseTests(unittest.TestCase):
    def setUp(self):
        lots, self.total = pickles.parse_response(_payload())
        self.by_id = {lot.source_id: lot for lot in lots}

    def test_all_fixture_lots_parse(self):
        self.assertEqual(len(self.by_id), 4)
        self.assertEqual(self.total, 4)

    def test_salvage_auction_lot(self):
        lot = self.by_id["62487268"]
        self.assertEqual(lot.source, "pickles")
        self.assertEqual(lot.listing_id, "pickles-62487268")
        self.assertEqual((lot.make, lot.model, lot.year), ("Mazda", "3", 2007))
        self.assertEqual(lot.title, "2007 Mazda 3")
        self.assertEqual(lot.wovr, "Inspection Passed Repairable Writeoff")
        self.assertEqual(lot.damage, "Impact")
        self.assertEqual(lot.state, "QLD")
        self.assertEqual(lot.location_text, "Archerfield, QLD")
        self.assertIsNone(lot.price)          # auction price 0 / no bid = unknown
        self.assertIsNone(lot.price_kind)
        self.assertEqual(lot.auction_end, datetime(2026, 12, 9, 13, 59, 59))
        self.assertIsNone(lot.auction_end.tzinfo)
        self.assertEqual(lot.url, "https://www.pickles.com.au/used/details/cars/2007-mazda-3/62487268")

    def test_buy_now_lot_has_price_and_no_end(self):
        lot = self.by_id["62470204"]
        self.assertEqual(lot.price, 33990)
        self.assertEqual(lot.price_kind, "buy_now")
        self.assertIsNone(lot.auction_end)    # 2027-06-30 placeholder
        self.assertIsNone(lot.wovr)
        self.assertTrue(lot.driveable)

    def test_wovr_not_applicable_is_dropped(self):
        self.assertIsNone(self.by_id["62461372"].wovr)

    def test_minimum_bid_is_not_a_price(self):
        # minimumBid is the bid increment, not a starting price
        self.assertEqual(self.by_id["62490339"].raw["minimumBid"], 1)
        self.assertIsNone(self.by_id["62490339"].price)

    def test_images_are_public_cdn_urls_in_sequence_order(self):
        lot = self.by_id["62461372"]
        self.assertTrue(lot.image_urls)
        for url in lot.image_urls:
            self.assertTrue(url.startswith("https://www.pickles.com.au/images/"))
        seqs = [i["sequence"] for i in lot.raw["images"]]
        by_seq = {i["sequence"]: i["cdnUrl"] for i in lot.raw["images"]}
        self.assertEqual(lot.image_urls, [by_seq[s] for s in sorted(seqs)])

    def test_raw_is_untouched_document(self):
        self.assertEqual(self.by_id["62461372"].raw["stockNumber"], "62461372")
        self.assertIn("productLocation", self.by_id["62461372"].raw)

    def test_malformed_lots_are_skipped(self):
        payload = _payload()
        payload["value"] += [{"title": "No stock number"}, "garbage", None, {"stockNumber": "1"}]
        lots, _ = pickles.parse_response(payload)
        self.assertEqual(len(lots), 4)

    def test_error_or_wrong_shape_raises(self):
        for bad in ({"error": {"message": "x"}}, {"nope": 1}, [], None):
            with self.assertRaises(AuctionSourceError):
                pickles.parse_response(bad)

    def test_bid_and_fixed_price_kinds(self):
        self.assertEqual(pickles._price({"highestBid": 4200, "price": 0}), (4200.0, "current_bid"))
        self.assertEqual(pickles._price({"price": 5000, "buyMethod": "Buy Now"}), (5000.0, "buy_now"))
        self.assertEqual(pickles._price({"price": 0}), (None, None))


class QueryTests(unittest.TestCase):
    def test_normalise_make_model(self):
        self.assertEqual(pickles._normalise_make_model("Mazda", "mx5"), ("mazda", "MX-5"))
        self.assertEqual(pickles._normalise_make_model("Mazda", "MX-5"), ("mazda", "MX-5"))
        self.assertEqual(pickles._normalise_make_model("Land Rover", "Discovery"), ("land-rover", "Discovery"))
        self.assertEqual(pickles._normalise_make_model("Nissan", "Skyline"), ("nissan", "Skyline"))
        self.assertEqual(pickles._normalise_make_model(None, None), (None, None))

    def test_filter_building(self):
        f = pickles.build_filter(AuctionQuery(make="Mazda", model="MX5", state="qld", max_price=6000))
        self.assertEqual(
            f, "productTypeFilter eq 'Cars' and makeFilter eq 'mazda' and model eq 'MX-5' "
               "and productLocation/state eq 'QLD' and price le 6000")
        self.assertEqual(pickles.build_filter(AuctionQuery()), "productTypeFilter eq 'Cars'")

    def test_quotes_are_escaped(self):
        self.assertIn("model eq 'O''Neil'", pickles.build_filter(AuctionQuery(model="O'Neil")))

    def test_body_is_base64_json_with_paging(self):
        body = _decode(pickles.build_body(AuctionQuery(), skip=100))
        self.assertEqual((body["top"], body["skip"]), (pickles.PAGE_SIZE, 100))


class FetchTests(unittest.TestCase):
    def test_fetch_parses_and_sends_encoded_request(self):
        session = FakeSession([FakeResponse(payload=_payload())])
        lots = pickles.fetch(AuctionQuery(model="MX-5", max_pages=2), session=session)
        self.assertEqual(len(lots), 4)
        url, kwargs = session.calls[0]
        self.assertEqual(url, pickles.SEARCH_URL)
        self.assertEqual(kwargs["headers"]["x-encode-base64"], "true")
        sent = _decode(json.loads(kwargs["data"]))
        self.assertIn("model eq 'MX-5'", sent["filter"])
        self.assertEqual(len(session.calls), 1)   # short page: no second request

    def test_max_pages_is_honoured_and_delay_applied(self):
        full = {"@odata.count": 500, "value": [
            {"stockNumber": str(i), "make": "Mazda", "model": "3", "title": "Mazda 3", "year": 2010}
            for i in range(pickles.PAGE_SIZE)]}
        full2 = {"@odata.count": 500, "value": [
            {"stockNumber": str(1000 + i), "make": "Mazda", "model": "3", "title": "Mazda 3", "year": 2010}
            for i in range(pickles.PAGE_SIZE)]}
        session = FakeSession([FakeResponse(payload=full), FakeResponse(payload=full2),
                               FakeResponse(payload=full)])
        with mock.patch.object(pickles.time, "sleep") as sleep:
            lots = pickles.fetch(AuctionQuery(max_pages=2), session=session)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(len(lots), 2 * pickles.PAGE_SIZE)
        self.assertEqual(sleep.call_count, 1)
        self.assertTrue(2.0 <= sleep.call_args[0][0] <= 4.0)

    def test_http_failure_raises(self):
        for resp in (FakeResponse(status=403, text="Cloudflare"),
                     FakeResponse(status=200, payload=None, text="<html>challenge</html>"),
                     FakeResponse(status=200, payload={"error": {"message": "bad"}}),
                     ConnectionError("down")):
            with self.assertRaises(AuctionSourceError):
                pickles.fetch(AuctionQuery(), session=FakeSession([resp]))


if __name__ == "__main__":
    unittest.main()
