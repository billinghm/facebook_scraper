"""Offline tests for the Manheim auction adapter (saved HTML fixtures)."""
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from scrapers.auctions import manheim
from scrapers.auctions.base import AuctionLot, AuctionQuery, AuctionSourceError

FIX = Path(__file__).parent / "fixtures" / "auctions"


def _read(name):
    return (FIX / name).read_text(encoding="utf-8")


class FakeResponse:
    def __init__(self, status=200, text=""):
        self.status_code = status
        self.text = text


class FakeSession:
    def __init__(self, routes):
        self.routes = routes   # substring -> FakeResponse | Exception
        self.urls = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        for needle, resp in self.routes.items():
            if needle in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        return FakeResponse(404)


class EventTests(unittest.TestCase):
    def test_events_discovered_from_index(self):
        events = {e["code"]: e for e in manheim.parse_events(_read("manheim_index.html"))}
        self.assertEqual(set(events), {"BIKE054", "TCC0071", "REP054", "STAT054", "NEE1226"})
        rep = events["REP054"]
        self.assertEqual((rep["franchise"], rep["count"]), ("REP", 284))
        self.assertIn("Repairable", rep["name"])
        self.assertEqual(events["TCC0071"]["state"], "QLD")
        self.assertIsNone(rep["state"])


class LotParseTests(unittest.TestCase):
    def setUp(self):
        self.lots = manheim.parse_lots_page(_read("manheim_lots_damaged.html"), "damaged-vehicles")
        self.by_id = {l.source_id: l for l in self.lots}

    def test_lots_parse(self):
        self.assertEqual(len(self.lots), 6)

    def test_field_mapping(self):
        lot = self.by_id["7486704"]
        self.assertEqual(lot.source, "manheim")
        self.assertEqual(lot.listing_id, "manheim-7486704")
        self.assertEqual(lot.title, "2012 Mitsubishi Lancer CJ ES Sedan")
        self.assertEqual((lot.year, lot.make, lot.model, lot.variant), (2012, "Mitsubishi", "Lancer", "CJ ES Sedan"))
        self.assertEqual(lot.odometer_km, 191265)
        self.assertEqual(lot.wovr, "Repairable Write-off")
        self.assertEqual((lot.state, lot.location_text), ("QLD", "Yatala, QLD"))
        self.assertTrue(lot.body_style)
        self.assertTrue(lot.transmission)
        self.assertTrue(lot.colour)
        self.assertEqual(lot.url, "https://www.manheim.com.au/damaged-vehicles/7486704/2012-mitsubishi-lancer-cj-es-sedan")

    def test_starting_bid_zero_is_no_price(self):
        for lot in self.lots:
            self.assertIsNone(lot.price)
            self.assertIsNone(lot.price_kind)

    def test_end_is_event_end_in_naive_utc(self):
        # Mon 07 Dec 2026 01:00 pm AEDT == 02:00 UTC
        for lot in self.lots:
            self.assertEqual(lot.auction_end, datetime(2026, 12, 7, 2, 0))
            self.assertIsNone(lot.auction_end.tzinfo)

    def test_no_wovr_record_is_not_a_write_off(self):
        self.assertIsNone(self.by_id["7486904"].wovr)
        self.assertEqual(self.by_id["7486295"].wovr, "Inspected Write-off (SA)")

    def test_location_variants(self):
        self.assertEqual(manheim._location("Altona North, Melbourne, Victoria"), ("Altona North, VIC", "VIC"))
        self.assertEqual(manheim._location("Berrimah, Darwin, Northern Territory"), ("Berrimah, NT", "NT"))
        self.assertEqual(manheim._location("Perth Int'l Airport, Western Australia"),
                         ("Perth Int'l Airport, WA", "WA"))
        self.assertEqual(manheim._location(None), (None, None))

    def test_images_are_full_size_unique(self):
        lot = self.by_id["7486704"]
        self.assertEqual(len(lot.image_urls), 6)
        self.assertEqual(len(set(lot.image_urls)), 6)
        self.assertTrue(all(u.startswith("https://img.manheim.com.au/FP1300/") for u in lot.image_urls))

    def test_has_next_page(self):
        self.assertTrue(manheim.has_next_page(_read("manheim_lots_damaged.html")))
        self.assertFalse(manheim.has_next_page(_read("manheim_lots_passenger.html")))

    def test_bid_price_parsing(self):
        html = _read("manheim_lots_damaged.html").replace(
            "class=current-status>Starting Bid", "class=current-status>Current Bid", 1
        ).replace("class=price>$0", "class=price>$2,500", 1)
        lots = manheim.parse_lots_page(html, "damaged-vehicles")
        self.assertEqual((lots[0].price, lots[0].price_kind), (2500.0, "current_bid"))
        self.assertIsNone(lots[1].price)

    def test_malformed_card_is_skipped(self):
        html = _read("manheim_lots_damaged.html").replace(
            '<h2 class="heading vehicle">2012 Mitsubishi Lancer CJ ES Sedan</h2>', "", 1)
        lots = manheim.parse_lots_page(html, "damaged-vehicles")
        self.assertEqual(len(lots), 5)
        self.assertNotIn("7486704", [l.source_id for l in lots])

    def test_passenger_catalogue_same_shape(self):
        lots = manheim.parse_lots_page(_read("manheim_lots_passenger.html"), "passenger-vehicles")
        self.assertEqual(len(lots), 2)
        self.assertEqual(lots[0].location_text, "Eagle Farm, QLD")
        self.assertIn("/passenger-vehicles/", lots[0].url)
        self.assertIsNone(lots[0].price)
        # simulcast: date from endDate, time from startDate (10:00 AEST == 00:00 UTC)
        self.assertEqual(lots[0].auction_end, datetime(2026, 12, 8, 0, 0))


class FilterTests(unittest.TestCase):
    def lot(self, title, state="QLD", price=None):
        year, make, model, variant = manheim._split_title(title)
        return AuctionLot(source="manheim", source_id="1", url="u", title=title, make=make, model=model,
                          year=year, state=state, price=price)

    def test_mx5_spellings_all_match(self):
        for title in ("1999 Mazda MX-5 NB Roadster", "1999 Mazda MX5 Roadster", "2001 Mazda Mx-5 SP"):
            self.assertTrue(manheim.matches_query(self.lot(title), AuctionQuery(make="Mazda", model="MX-5")), title)
            self.assertTrue(manheim.matches_query(self.lot(title), AuctionQuery(make="mazda", model="mx5")), title)

    def test_model_match_is_token_bounded(self):
        q = AuctionQuery(make="Mazda", model="3")
        self.assertTrue(manheim.matches_query(self.lot("2007 Mazda 3 Sedan"), q))
        self.assertTrue(manheim.matches_query(self.lot("2020 Mazda MAZDA3 G25 Evolve"), q))
        self.assertFalse(manheim.matches_query(self.lot("1995 Mazda 323 Astina"), q))
        self.assertFalse(manheim.matches_query(self.lot("2015 Mazda CX-3 Maxx"), q))

    def test_make_must_match(self):
        self.assertFalse(manheim.matches_query(self.lot("2001 Nissan MX-5 Fake"), AuctionQuery(make="Mazda", model="MX-5")))

    def test_multiword_make(self):
        lot = self.lot("2012 Land Rover Discovery 4 TDV6")
        self.assertEqual((lot.make, lot.model), ("Land Rover", "Discovery"))
        self.assertTrue(manheim.matches_query(lot, AuctionQuery(make="Land Rover", model="Discovery")))

    def test_state_and_price(self):
        self.assertTrue(manheim.matches_query(self.lot("2007 Mazda 3", "QLD"), AuctionQuery(state="QLD")))
        self.assertFalse(manheim.matches_query(self.lot("2007 Mazda 3", "VIC"), AuctionQuery(state="QLD")))
        self.assertFalse(manheim.matches_query(self.lot("2007 Mazda 3", None), AuctionQuery(state="QLD")))
        self.assertTrue(manheim.matches_query(self.lot("2007 Mazda 3", "QLD", None), AuctionQuery(max_price=6000)))
        self.assertTrue(manheim.matches_query(self.lot("2007 Mazda 3", "QLD", 5000), AuctionQuery(max_price=6000)))
        self.assertFalse(manheim.matches_query(self.lot("2007 Mazda 3", "QLD", 7000), AuctionQuery(max_price=6000)))

    def test_normalise_make_model(self):
        self.assertEqual(manheim._normalise_make_model("mazda", "mx5"), ("Mazda", "MX-5"))
        self.assertEqual(manheim._normalise_make_model("VW", "Golf"), ("Volkswagen", "Golf"))
        self.assertEqual(manheim._normalise_make_model("Nissan", "Skyline"), ("Nissan", "Skyline"))


class FetchTests(unittest.TestCase):
    def routes(self):
        return {
            "/damaged-vehicles/auction-catalogue": FakeResponse(text=_read("manheim_index.html")),
            "/auctions/REP054/page1/P": FakeResponse(text=_read("manheim_lots_damaged.html")),
            "/auctions/REP054/page2/P": FakeResponse(text=_read("manheim_lots_passenger.html")),
            "/auctions/": FakeResponse(text="<html><body>no lots</body></html>"),
        }

    def run_fetch(self, query, routes=None, **kw):
        session = FakeSession(routes or self.routes())
        with mock.patch.object(manheim.time, "sleep") as sleep:
            lots = manheim.fetch(query, session=session, **kw)
        return lots, session, sleep

    def test_fetch_filters_client_side_and_skips_bike_events(self):
        lots, session, _ = self.run_fetch(AuctionQuery(make="Mazda", model="3", state="QLD", max_pages=1))
        self.assertEqual([l.source_id for l in lots], ["7483996"])
        self.assertFalse(any("BIKE054" in u for u in session.urls))

    def test_state_skips_events_in_other_states(self):
        _, session, _ = self.run_fetch(AuctionQuery(state="QLD", max_pages=1))
        self.assertFalse(any("NEE1226" in u for u in session.urls))   # TAS depot
        self.assertTrue(any("TCC0071" in u for u in session.urls))    # QLD depot

    def test_a_sale_is_read_to_its_last_page_whatever_max_pages_says(self):
        lots, session, sleep = self.run_fetch(AuctionQuery(max_pages=1))
        rep_urls = [u for u in session.urls if "REP054" in u]
        self.assertEqual(len(rep_urls), 2)       # page1 has rel=next, page2 doesn't
        self.assertIn("rowsPerPage=100", rep_urls[0])
        self.assertIn("franchiseID=REP", rep_urls[0])
        self.assertGreater(sleep.call_count, 0)
        for call in sleep.call_args_list:
            self.assertTrue(2.0 <= call[0][0] <= 4.0)

    def test_an_empty_catalogue_or_lots_page_is_asked_for_again(self):
        index, lots_page = _read("manheim_index.html"), _read("manheim_lots_damaged.html")
        good, _, _ = self.run_fetch(AuctionQuery())
        for hiccup in ("/damaged-vehicles/auction-catalogue", "/auctions/REP054/page1/P"):
            routes, left = self.routes(), [1]
            page = index if "catalogue" in hiccup else lots_page

            class Flaky(FakeResponse):
                @property
                def text(self):
                    if left:
                        left.pop()
                        return "<html><title>Manheim</title></html>"
                    return page

                @text.setter
                def text(self, value):
                    pass
            routes[hiccup] = Flaky(text="")
            lots, _, _ = self.run_fetch(AuctionQuery(), routes=routes)
            self.assertEqual([l.source_id for l in lots], [l.source_id for l in good], hiccup)

    def test_lots_that_stay_missing_are_reported(self):
        routes = self.routes()
        routes["/auctions/REP054/page1/P"] = FakeResponse(text="<html></html>")
        with self.assertLogs("facebook_scraper", level="WARNING") as logs:
            self.run_fetch(AuctionQuery(), routes=routes)
        self.assertTrue(any("read 0 of the" in line and "REP054" in line for line in logs.output))

    def test_one_run_reads_each_page_once_for_all_its_queries(self):
        session = FakeSession(self.routes())
        with mock.patch.object(manheim.time, "sleep"), mock.patch.object(manheim, "_site", None), \
                mock.patch.object(manheim, "_new_session", return_value=session):
            every = manheim.fetch(AuctionQuery())
            first = [u for u in session.urls if "REP054" in u]
            mazdas = manheim.fetch(AuctionQuery(make="Mazda"))
        self.assertEqual([u for u in session.urls if "REP054" in u], first)
        self.assertTrue(mazdas)
        self.assertLess(len(mazdas), len(every))

    def test_duplicate_lots_collapsed(self):
        routes = self.routes()
        routes["/auctions/REP054/page2/P"] = FakeResponse(text=_read("manheim_lots_damaged.html"))
        lots, _, _ = self.run_fetch(AuctionQuery(max_pages=2))
        ids = [l.source_id for l in lots]
        self.assertEqual(len(ids), len(set(ids)))

    def test_both_catalogues_fetched_and_a_broken_one_costs_only_itself(self):
        # The default routes serve no passenger catalogue (404): the damaged
        # lots still come back, and the passenger catalogue was asked for.
        with self.assertLogs("facebook_scraper", level="WARNING") as logs:
            lots, session, _ = self.run_fetch(AuctionQuery(max_pages=1))
        self.assertTrue(lots)
        self.assertTrue(any("/passenger-vehicles/auction-catalogue" in u for u in session.urls))
        self.assertTrue(any("passenger-vehicles section failed" in line for line in logs.output))
        # (Every catalogue down still raises: test_http_failure_raises.)

    def test_http_failure_raises(self):
        for routes in ({"/auction-catalogue": FakeResponse(status=503)},
                       {"/auction-catalogue": ConnectionError("down")},
                       {"/auction-catalogue": FakeResponse(text="<html>layout changed</html>")}):
            with self.assertRaises(AuctionSourceError):
                self.run_fetch(AuctionQuery(max_pages=1), routes=routes)

    def test_lots_page_failure_raises(self):
        routes = self.routes()
        routes["/auctions/REP054/page1/P"] = FakeResponse(status=500)
        with self.assertRaises(AuctionSourceError):
            self.run_fetch(AuctionQuery(max_pages=1), routes=routes)

    def test_unparseable_cards_raise(self):
        broken = _read("manheim_lots_damaged.html").replace('heading vehicle"', 'heading veh"')
        routes = self.routes()
        routes["/auctions/REP054/page1/P"] = FakeResponse(text=broken)
        with self.assertRaises(AuctionSourceError):
            self.run_fetch(AuctionQuery(max_pages=1), routes=routes)


if __name__ == "__main__":
    unittest.main()
