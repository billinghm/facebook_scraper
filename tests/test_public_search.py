"""Logged-out Marketplace search (scrapers.public_search): URL building, the
location and Sold checks, and reading the listings embedded in the page.

The page here is synthetic but has the shape measured on 2026-12-03: the search
variables in one script tag, the results (``marketplace_search.feed_units``) in
another. No network."""
import json
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from facebook_scraper.scrapers import public_search

BRISBANE = (-27.47, 153.03)


def node(fb_id, title, price, city="Brisbane", state="QLD", sold=False):
    return {"node": {"__typename": "MarketplaceFeedListingStoryObject", "listing": {
        "__typename": "GroupCommerceProductItem", "id": fb_id,
        "listing_price": {"formatted_amount": f"AU${price:,}", "amount": f"{price}.00"},
        "location": {"reverse_geocode": {"city": city, "state": state, "city_page": {
            "display_name": f"{city}, Australia", "id": "102146663160831"}}},
        "is_pending": False, "is_sold": sold, "is_hidden": False, "is_live": True,
        "marketplace_listing_category_id": "807311116002614",
        "marketplace_listing_title": title,
        "custom_sub_titles_with_rendering_flags": [{"subtitle": "150K km"}],
        "marketplace_listing_seller": {"__typename": "User", "name": "A Seller", "id": "s1"},
        "primary_listing_photo": {"image": {"uri": "https://example.invalid/p.jpg"}},
    }}}


def page(nodes, lat=-27.4699, lng=153.0284, available=True):
    variables = {"params": {"browse_request_params": {
        "filter_location_latitude": lat, "filter_location_longitude": lng,
        "filter_radius_km": 300, "commerce_search_and_rp_available": available}}}
    results = {"require": [["x", {"__bbox": {"result": {"data": {
        "marketplace_search": {"feed_units": {"edges": nodes,
                                              "page_info": {"has_next_page": True}}}}}}}]]}
    return (f'<html><script type="application/json" data-sjs>{json.dumps(variables)}</script>'
            f'<script type="application/json" data-sjs>{json.dumps(results)}</script></html>')


class PublicSearch(unittest.TestCase):
    def test_every_anchor_has_a_city_page_id(self):
        for name in ("Brisbane", "Sydney", "Melbourne", "Perth", "Adelaide", "Canberra",
                     "Hobart", "Darwin", "Cairns", "Townsville", "Alice Springs", "Kalgoorlie"):
            self.assertRegex(public_search.city_slug(name) or "", r"^\d{12,}$", name)

    def test_url_carries_radius_price_and_sold(self):
        url = public_search.build_url("102146663160831", query="mazda mx-5", radius_km=300,
                                      price_min=1000, price_max=20000, available=False)
        self.assertTrue(url.startswith(
            "https://www.facebook.com/marketplace/102146663160831/search?"))
        for part in ("query=mazda+mx-5", "minPrice=1000", "maxPrice=20000", "radius=300",
                     "availability=out+of+stock", "exact=false"):
            self.assertIn(part, url)
        self.assertNotIn("availability", public_search.build_url("1", query="x"))

    def test_reads_the_embedded_listings(self):
        html = page([node("11", "1990 Mazda MX-5", 20450), node("12", "2004 Mazda MX-5", 10800)])
        rows = public_search.parse_page(html, latitude=BRISBANE[0], longitude=BRISBANE[1])
        by_id = {r["fb_id"]: r for r in rows}
        self.assertEqual(set(by_id), {"11", "12"})
        self.assertEqual(by_id["11"]["price_amount"], 20450.0)
        self.assertEqual(by_id["11"]["location_state"], "QLD")
        self.assertEqual(by_id["11"]["fb_category_id"], "807311116002614")

    def test_a_page_that_searched_somewhere_else_is_refused(self):
        """Facebook falls back to San Francisco for a city it doesn't know."""
        html = page([node("11", "1993 Nissan Skyline", 16500)], lat=37.7793, lng=-122.419)
        with self.assertRaises(public_search.PublicSearchError):
            public_search.parse_page(html, latitude=BRISBANE[0], longitude=BRISBANE[1])

    def test_a_page_that_ignored_the_sold_filter_is_refused(self):
        html = page([node("11", "1990 Mazda MX-5", 20450)], available=True)
        with self.assertRaises(public_search.PublicSearchError):
            public_search.parse_page(html, latitude=BRISBANE[0], longitude=BRISBANE[1],
                                     available=False)

    def test_search_sends_no_cookies_and_refuses_unknown_anchors(self):
        resp = mock.Mock(status_code=200, text=page([node("11", "1990 Mazda MX-5", 20450)]))
        with mock.patch.object(public_search.requests, "get", return_value=resp) as get:
            rows = public_search.search(query="mazda mx-5", location_name="Brisbane",
                                        latitude=BRISBANE[0], longitude=BRISBANE[1])
        self.assertEqual([r["fb_id"] for r in rows], ["11"])
        self.assertNotIn("cookies", get.call_args.kwargs)
        with mock.patch.object(public_search, "_city_id_from_listings", return_value=None):
            with self.assertRaises(public_search.PublicSearchError):
                public_search.search(query="x", location_name="Atlantis",
                                     latitude=0, longitude=0)


if __name__ == "__main__":
    unittest.main()
