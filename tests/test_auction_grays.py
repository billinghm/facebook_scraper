"""Grays adapter, offline: parsing runs over saved RENDERED pages, and the
browser layer is replaced by a fake session. Nothing here needs Playwright.

The listing fixture is real rendered card markup (classes stripped) from the
public Motor Vehicles category. Where the live site had no suitable lot, a real
card was edited and its id/url changed: the MX-5 cards, the motorcycle, the
Buy Now card, the card with no price, the Slattery redirect card and the two
malformed cards are synthetic.
"""
import os
import unittest
from datetime import datetime
from unittest import mock

from scrapers.auctions import grays
from scrapers.auctions.base import AuctionQuery, AuctionSourceError

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "auctions")
NOW = datetime(2026, 12, 2, 0, 0, 0)


def read(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


class FakeSession:
    """Stands in for the Chromium session."""

    def __init__(self, listing_html, detail_html=None):
        self.listing_html = listing_html
        self.detail_html = detail_html
        self.listing_calls = []
        self.detail_calls = []
        self.timings = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def listing(self, url, pages):
        self.listing_calls.append((url, pages))
        return self.listing_html

    def detail(self, url):
        self.detail_calls.append(url)
        return self.detail_html


def run_fetch(query, listing="grays_listing.html", detail=None, robots=True):
    sess = FakeSession(read(listing), read(detail) if detail else "<html></html>")
    with mock.patch.object(grays, "_open_session", return_value=sess), \
            mock.patch.object(grays, "_robots_allows", return_value=robots), \
            mock.patch.object(grays, "DETAIL_LIMIT", 0 if not detail else 10):
        lots = grays.fetch(query)
    return lots, sess


class ParseListingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lots = {l.source_id: l for l in grays.parse_listing(read("grays_listing.html"), NOW)}

    def test_field_mapping(self):
        l = self.lots["0081-23503122"]
        self.assertEqual(l.source, "grays")
        self.assertEqual(l.listing_id, "grays-0081-23503122")
        self.assertEqual(l.url, "https://www.grays.com/lot/0081-23503122/motor-vehicles-motor-cycles/2020-hyundai-i30-active-petrol")
        self.assertEqual((l.year, l.make, l.model, l.variant), (2020, "Hyundai", "i30", "Active"))
        self.assertEqual(l.odometer_km, 93081)
        self.assertEqual(l.transmission, "Sports Automatic")
        self.assertEqual(l.fuel_type, "Petrol")
        self.assertEqual(l.location_text, "Pinkenba, QLD")
        self.assertEqual(l.state, "QLD")
        self.assertEqual(l.price, 4400)
        self.assertEqual(l.price_kind, "current_bid")
        self.assertEqual(l.raw["reserve"], "Reserve not met")
        self.assertTrue(l.image_urls[0].startswith("https://res2.grays.com/handlers/imagehandler.ashx"))

    def test_countdown_becomes_naive_utc_end(self):
        # 6h58m06s remaining at NOW (no timezone arithmetic involved).
        self.assertEqual(self.lots["0081-23503122"].auction_end, datetime(2026, 12, 2, 6, 58, 6))
        # 1 day 2 hours.
        self.assertEqual(self.lots["0011-23503122"].auction_end, datetime(2026, 12, 3, 2, 0, 0))
        self.assertIsNone(self.lots["0081-23503122"].auction_end.tzinfo)

    def test_empty_countdown_gives_no_end(self):
        self.assertIsNone(self.lots["0015-23503122"].auction_end)

    def test_price_kind_from_label(self):
        self.assertEqual(self.lots["9996-1111"].price_kind, "buy_now")
        self.assertEqual(self.lots["9996-1111"].price, 5950)
        self.assertIsNone(self.lots["9995-1111"].price)
        self.assertIsNone(self.lots["9995-1111"].price_kind)

    def test_price_kind_helper(self):
        for label, kind in (("Current bid:", "current_bid"), ("Buy Now:", "buy_now"),
                            ("Starting bid:", "starting"), ("Sold for:", "sold"),
                            ("Guide price:", "guide"), ("Something:", None), (None, None)):
            self.assertEqual(grays._price_kind(label), kind, label)

    def test_wovr_and_damage_from_title(self):
        self.assertEqual(self.lots["9999-1111"].wovr, "Repairable write-off")
        self.assertEqual(self.lots["9998-1111"].damage, "Hail damaged")
        self.assertIsNone(self.lots["0081-23503122"].wovr)

    def test_other_seller_and_malformed_cards_skipped(self):
        ids = set(self.lots)
        self.assertFalse(any("Slattery" in i or "1-2-1" in i for i in ids))
        self.assertNotIn("0001-1", ids)           # card with an empty title
        self.assertEqual(len(ids), 10)

    def test_multiword_make_split(self):
        self.assertEqual(grays._split_title("2016 Land Rover Discovery Sport SE Diesel"),
                         (2016, "Land Rover", "Discovery", "Sport SE"))
        self.assertEqual(grays._split_title("2013 Mercedes-Benz B-Class B180 BlueEFFICIENCY Petrol"),
                         (2013, "Mercedes-Benz", "B-Class", "B180 BlueEFFICIENCY"))
        self.assertEqual(grays._split_title("Mystery lot"), (None, None, None, None))

    def test_listing_state(self):
        st = grays.listing_state(read("grays_listing.html"))
        self.assertEqual(st["total"], 68)
        self.assertTrue(st["has_results"])
        self.assertTrue(st["has_more"])
        self.assertFalse(st["blocked"])
        empty = grays.listing_state(read("grays_listing_empty.html"))
        self.assertEqual((empty["total"], empty["cards"]), (0, 0))
        self.assertTrue(grays.listing_state(read("grays_blocked.html"))["blocked"])


class DetailTests(unittest.TestCase):
    def test_parse_detail(self):
        d = grays.parse_detail(read("grays_lot_detail.html"))
        self.assertEqual(d["colour"], "Blue")
        self.assertTrue(d["has_keys"])
        self.assertTrue(d["starts"])
        self.assertEqual(d["odometer_km"], 93081)
        self.assertEqual(d["body_style"], "Hatchback")
        self.assertIn("Dent(s) under 5cm", d["description"])
        self.assertNotIn("Terms & conditions", d["description"])

    def test_detail_enriches_lots(self):
        lots, sess = run_fetch(AuctionQuery(make="Hyundai", max_pages=1),
                               detail="grays_lot_detail.html")
        self.assertEqual(len(lots), 1)
        self.assertEqual(lots[0].colour, "Blue")
        self.assertTrue(lots[0].has_keys)
        self.assertEqual(len(sess.detail_calls), 1)


class FetchTests(unittest.TestCase):
    def test_cars_only(self):
        lots, _ = run_fetch(AuctionQuery())
        titles = " ".join(l.title for l in lots)
        self.assertNotIn("Motor Home", titles)
        self.assertNotIn("Motorcycle", titles)
        self.assertEqual(len(lots), 8)

    def test_make_model_filter_squashed(self):
        lots, sess = run_fetch(AuctionQuery(make="mazda", model="MX-5"))
        self.assertEqual({l.source_id for l in lots}, {"9999-1111", "9998-1111"})   # 'MX-5' and 'Mx5'
        self.assertIn("Make=Mazda", sess.listing_calls[0][0])

    def test_make_filter_only(self):
        lots, _ = run_fetch(AuctionQuery(make="Mazda"))
        self.assertEqual({l.model for l in lots}, {"CX-5", "Tribute", "MX-5", "Mx5"})

    def test_state_and_price_filter_and_url(self):
        lots, sess = run_fetch(AuctionQuery(state="QLD", max_price=3000, max_pages=2))
        self.assertTrue(all(l.state == "QLD" and l.price <= 3000 for l in lots if l.price))
        url, pages = sess.listing_calls[0]
        self.assertIn("ObjectState=QLD", url)
        self.assertIn("ObjectPrice=%3A3000", url)
        self.assertEqual(pages, 2)
        none_vic, _ = run_fetch(AuctionQuery(state="VIC"))
        self.assertEqual(none_vic, [])

    def test_normalise_make_model(self):
        self.assertEqual(grays._normalise_make_model("mazda", " MX-5 "), ("Mazda", "MX-5"))
        self.assertEqual(grays._normalise_make_model("Mercedes", None), ("Mercedes-Benz", None))
        self.assertEqual(grays._normalise_make_model("bmw", ""), ("BMW", None))
        self.assertEqual(grays._normalise_make_model(None, None), (None, None))

    def test_short_model_not_a_substring_match(self):
        lots = grays.parse_listing(read("grays_listing.html"), NOW)
        mazdas = [l for l in lots if l.make == "Mazda"]
        self.assertEqual([l for l in mazdas if grays._matches(l, "Mazda", "3", None, None)], [])

    def test_empty_results_is_an_empty_list(self):
        lots, _ = run_fetch(AuctionQuery(make="Delorean"), listing="grays_listing_empty.html")
        self.assertEqual(lots, [])

    def test_bot_wall_raises(self):
        with self.assertRaises(AuctionSourceError):
            run_fetch(AuctionQuery(), listing="grays_blocked.html")

    def test_unrendered_page_raises(self):
        sess = FakeSession("<html><body><div id='__next'></div></body></html>")
        with mock.patch.object(grays, "_open_session", return_value=sess), \
                mock.patch.object(grays, "_robots_allows", return_value=True):
            with self.assertRaises(AuctionSourceError):
                grays.fetch(AuctionQuery())

    def test_robots_disallow_raises(self):
        with self.assertRaises(AuctionSourceError):
            run_fetch(AuctionQuery(), robots=False)

    def test_browser_failure_propagates(self):
        class Boom:
            def __enter__(self):
                raise AuctionSourceError("grays: could not start the browser")

            def __exit__(self, *a):
                return False
        with mock.patch.object(grays, "_open_session", return_value=Boom()), \
                mock.patch.object(grays, "_robots_allows", return_value=True):
            with self.assertRaises(AuctionSourceError):
                grays.fetch(AuctionQuery())

    def test_import_needs_no_browser(self):
        # The module imports without playwright; it is only imported inside the session.
        import sys
        self.assertNotIn("playwright", grays.__dict__)
        self.assertTrue(hasattr(sys.modules["scrapers.auctions.grays"], "fetch"))


class HelperTests(unittest.TestCase):
    def test_duration(self):
        self.assertEqual(grays._end_from_duration("P0Y0M0DT0H0M30S", NOW), datetime(2026, 12, 2, 0, 0, 30))
        self.assertEqual(grays._end_from_duration("P0Y0M2DT1H0M0S", NOW), datetime(2026, 12, 4, 1, 0, 0))
        self.assertIsNone(grays._end_from_duration("", NOW))
        self.assertIsNone(grays._end_from_duration("soon", NOW))

    def test_state_of(self):
        self.assertEqual(grays._state_from("Pinkenba, QLD"), "QLD")
        self.assertEqual(grays._state_from("Yennora, nsw"), "NSW")
        self.assertIsNone(grays._state_from("Somewhere"))

    def test_build_url_plain(self):
        self.assertEqual(grays.build_url(AuctionQuery()), grays.BASE_URL + grays.LISTING_PATH)


if __name__ == "__main__":
    unittest.main()
