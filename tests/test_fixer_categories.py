"""The category axis as a local fixer hunt: geography, gates, placeholder prices,
the availability recheck, and the routes that manage them.

No network, no real database: every test builds a throwaway SQLite file. Run
from the portal root or from apps/ with

    python -m unittest discover -s apps/facebook_scraper/tests -t apps
"""
import os
import shutil
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from flask import Flask

from facebook_scraper import facebook_bp
from facebook_scraper.db_instance import BIND_KEY, db
from facebook_scraper.matcher import (is_placeholder_price, match_categories, normalize,
                                      phrase_score, run_matching, build_category_index)
from facebook_scraper.models import (CarBrand, CarModel, CategoryPlace, CategoryTerm,
                                     Listing, PartTerm, PriceHistory, SearchCategory,
                                     SearchLocation, place_key, utcnow)
from facebook_scraper.scrapers import detail, search
from facebook_scraper.scrapers.parse import parse_detail_payload


def make_app(tmpdir: str) -> Flask:
    app = Flask("facebook_scraper_test")
    uri = "sqlite:///" + os.path.join(tmpdir, "facebook.db").replace(os.sep, "/")
    # A DIFFERENT default database, exactly as the portal has. Any query that
    # leaks onto the default bind fails here with "no such table" instead of
    # passing by coincidence, which is how such bugs escaped standalone testing.
    default_uri = "sqlite:///" + os.path.join(tmpdir, "portal-default.db").replace(os.sep, "/")
    app.config.update(SECRET_KEY="test", TESTING=True,
                      SQLALCHEMY_DATABASE_URI=default_uri, SQLALCHEMY_BINDS={BIND_KEY: uri},
                      SQLALCHEMY_TRACK_MODIFICATIONS=False)
    db.init_app(app)
    app.register_blueprint(facebook_bp)
    with app.app_context():
        db.create_all()
    return app


def anchor(name, lat, lng, radius=500, enabled=True):
    loc = SearchLocation(name=name, latitude=lat, longitude=lng, radius_km=radius, enabled=enabled)
    db.session.add(loc)
    db.session.flush()
    return loc


def listing(fb_id, title, price, city, **extra):
    row = Listing(fb_id=fb_id, title=title, price_amount=price,
                  formatted_price=None if price is None else f"A${price:,.0f}",
                  location_text=city, location_state=city.split(", ")[-1] if city else None,
                  **extra)
    db.session.add(row)
    return row


class PureFunctions(unittest.TestCase):
    def test_placeholder_prices(self):
        for amount in (0, 1, 5, 19, 111, 1111, 1234, 12345, 123456, 999999, 10_000_000,
                       321, 1243, 4321, 12453, 3456, 5678, 8765):
            self.assertTrue(is_placeholder_price(amount), amount)
        for amount in (20, 300, 1000, 1230, 1250, 2500, 4990, 12500, 55000, 1500.5,
                       999, 567, 789, 1222, 1433, 2340, 3210):
            self.assertFalse(is_placeholder_price(amount), amount)
        self.assertFalse(is_placeholder_price(None))

    def test_phrase_locality(self):
        def score(term, text):
            toks = normalize(text).split()
            return phrase_score(normalize(term).split(), toks, frozenset(toks), 90)
        # The words are all there, four apart, and mean the opposite.
        self.assertLess(score("no rego", "no work needed, rego till 2027"), 90)
        # One word of slack is allowed.
        self.assertEqual(score("needs work", "corolla needs some work"), 100)
        # Apostrophes are dropped, so both spellings are one phrase.
        self.assertEqual(score("won't start", "2004 camry wont start"), 100)

    def test_place_key(self):
        self.assertEqual(place_key("Brisbane, QLD"), "brisbane, qld")
        self.assertEqual(place_key("brisbane,qld"), "brisbane, qld")
        self.assertEqual(place_key(None), "")


class CategoryMatching(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.brisbane = anchor("Brisbane", -27.47, 153.03)
        self.perth = anchor("Perth", -31.95, 115.86)
        db.session.add(PartTerm(term="tow bar"))
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fixer(self, local=True, places=("Brisbane, QLD",), disabled=()):
        cat = SearchCategory(name="Fixer Cars", min_price=300, max_price=10000,
                             exclude_parts=True,
                             location_id=self.brisbane.id if local else None,
                             radius_km=75 if local else None)
        db.session.add(cat)
        db.session.flush()
        db.session.add(CategoryTerm(category_id=cat.id, term="needs work", search=True))
        db.session.add(CategoryTerm(category_id=cat.id, term="wtb", is_negative=True, search=False))
        for label in places:
            db.session.add(CategoryPlace(category_id=cat.id, label=label))
        for label in disabled:
            db.session.add(CategoryPlace(category_id=cat.id, label=label, enabled=False))
        db.session.commit()
        return cat

    def members(self, cat):
        return {l.fb_id for l in cat.listings}

    def test_gates(self):
        cat = self.fixer(disabled=("Gold Coast, QLD",))
        listing("A", "Toyota Corolla needs work", 2500, "Brisbane, QLD")
        listing("B", "Toyota Corolla needs work", 2500, "Perth, WA")          # geography
        listing("C", "Tow bar needs work", 80, "Brisbane, QLD")              # a part
        listing("D", "Camry needs work", 1, "Brisbane, QLD")                 # placeholder price
        listing("E", "Camry needs work", 50, "Brisbane, QLD")                # under the floor
        listing("F", "Hilux needs work", 5000, "Gold Coast, QLD")            # disabled place
        listing("G", "WTB corolla needs work", 2000, "Brisbane, QLD")        # negative
        listing("H", "Landcruiser needs work", 15000, "Brisbane, QLD")       # over the ceiling
        listing("I", "Falcon needs work", None, "Brisbane, QLD")             # unpriced: allowed
        db.session.commit()

        stats = run_matching()

        self.assertEqual(self.members(cat), {"A", "D", "I"})
        self.assertTrue(db.session.get(Listing, "C").is_part)
        self.assertTrue(db.session.get(Listing, "D").price_is_placeholder)
        self.assertFalse(db.session.get(Listing, "E").price_is_placeholder)
        self.assertEqual(stats["categorised"], 3)
        self.assertEqual(stats["placeholder_prices"], 1)

    def test_local_category_admits_nothing_before_it_has_places(self):
        cat = self.fixer(places=())
        listing("A", "Toyota Corolla needs work", 2500, "Brisbane, QLD")
        db.session.commit()
        run_matching()
        self.assertEqual(self.members(cat), set())

    def test_national_category_has_no_geography_gate(self):
        cat = self.fixer(local=False, places=())
        listing("A", "Toyota Corolla needs work", 2500, "Brisbane, QLD")
        listing("B", "Toyota Corolla needs work", 2500, "Perth, WA")
        db.session.commit()
        run_matching()
        self.assertEqual(self.members(cat), {"A", "B"})

    def test_parts_gate_can_be_turned_off(self):
        cat = self.fixer()
        cat.exclude_parts = False
        listing("C", "Tow bar needs work", 800, "Brisbane, QLD")
        db.session.commit()
        run_matching()
        self.assertEqual(self.members(cat), {"C"})

    def test_description_counts_for_positives_but_not_negatives(self):
        cat = self.fixer()
        listing("A", "Toyota Corolla", 2500, "Brisbane, QLD",
                description="Been sitting a while, needs work to get going.")
        listing("B", "Toyota Corolla needs work", 2500, "Brisbane, QLD",
                description="WTB a set of wheels for it too")
        db.session.commit()
        run_matching()
        self.assertEqual(self.members(cat), {"A", "B"})


class Sweep(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.brisbane = anchor("Brisbane", -27.47, 153.03)
        self.sydney = anchor("Sydney", -33.87, 151.21)
        self.hobart = anchor("Hobart", -42.88, 147.33, enabled=False)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def category(self, name, local, terms):
        cat = SearchCategory(name=name, location_id=self.brisbane.id if local else None,
                             radius_km=75 if local else None)
        db.session.add(cat)
        db.session.flush()
        for t in terms:
            db.session.add(CategoryTerm(category_id=cat.id, term=t, search=True))
        db.session.commit()
        return cat

    def test_local_category_is_searched_from_its_anchor_only(self):
        local = self.category("Fixer Cars", True, ["needs work", "project car"])
        national = self.category("Cheap Utes", False, ["ute"])
        triples = search.select_category_pairs(budget=100)
        by_cat = {}
        for cat, term, loc in triples:
            by_cat.setdefault(cat.name, set()).add((term.term, loc.name))
        self.assertEqual(by_cat["Fixer Cars"],
                         {("needs work", "Brisbane"), ("project car", "Brisbane")})
        # National: every ENABLED anchor; Hobart is disabled and absent.
        self.assertEqual(by_cat["Cheap Utes"], {("ute", "Brisbane"), ("ute", "Sydney")})
        self.assertEqual(search.category_pair_total(), 2 + 2)
        self.assertEqual(local.effective_radius(self.brisbane), 75)
        self.assertEqual(national.effective_radius(self.brisbane), 500)

    def test_pinned_to_disabled_anchor_still_searches_it(self):
        cat = SearchCategory(name="Hobart Fixers", location_id=self.hobart.id, radius_km=40)
        db.session.add(cat)
        db.session.flush()
        db.session.add(CategoryTerm(category_id=cat.id, term="needs work", search=True))
        db.session.commit()
        triples = search.select_category_pairs(budget=10)
        self.assertEqual([(t.term, l.name) for _, t, l in triples], [("needs work", "Hobart")])

    def test_learn_place(self):
        cat = self.category("Fixer Cars", True, ["needs work"])
        known = {}
        search._learn_place(cat, "Ipswich, QLD", known)
        search._learn_place(cat, "ipswich,qld", known)      # same town, seller's spelling
        search._learn_place(cat, None, known)
        db.session.commit()
        places = CategoryPlace.query.filter_by(category_id=cat.id).all()
        self.assertEqual([(p.label, p.seen_count, p.source) for p in places],
                         [("Ipswich, QLD", 2, "learned")])

    def test_scan_term_learns_places_and_uses_the_category_radius(self):
        cat = self.category("Fixer Cars", True, ["needs work"])
        payload_listings = [
            {"fb_id": "1", "title": "Corolla needs work", "price_amount": 2000.0,
             "location_text": "Brisbane, QLD", "location_state": "QLD"},
            {"fb_id": "2", "title": "Camry needs work", "price_amount": 3000.0,
             "location_text": "Ipswich, QLD", "location_state": "QLD"},
        ]
        seen_calls = []

        def fake_search(**kwargs):
            seen_calls.append(kwargs)
            return {"fake": True}

        with mock.patch.object(search, "gql_search", fake_search), \
             mock.patch.object(search, "parse_search_payload",
                               return_value=(payload_listings, {"has_next_page": False})), \
             mock.patch.object(search, "_throttle"):
            seen, new = search._scan_term("needs work", self.brisbane, price_min=300,
                                          price_max=10000, category=cat,
                                          radius_km=cat.effective_radius(self.brisbane))
        self.assertEqual((seen, new), (2, 2))
        self.assertEqual(seen_calls[0]["radius_km"], 75)
        self.assertEqual(seen_calls[0]["price_max"], 10000)
        labels = sorted(p.label for p in CategoryPlace.query.filter_by(category_id=cat.id))
        self.assertEqual(labels, ["Brisbane, QLD", "Ipswich, QLD"])
        self.assertEqual(db.session.get(Listing, "1").found_via_category_id, cat.id)

    def test_deactivate_stale_exempts_classified_listings(self):
        cat = self.category("Fixer Cars", False, ["needs work"])
        brand = CarBrand(name="Toyota")
        db.session.add(brand)
        db.session.flush()
        model = CarModel(brand_id=brand.id, name="Corolla", search_term="toyota corolla")
        db.session.add(model)
        db.session.flush()
        old = utcnow() - timedelta(days=20)
        junk = listing("J", "Tyres", 200, "Brisbane, QLD", last_seen_at=old)
        member = listing("M", "Corolla needs work", 2000, "Brisbane, QLD", last_seen_at=old)
        matched = listing("X", "Toyota Corolla", 9000, "Brisbane, QLD", last_seen_at=old,
                          car_model_id=model.id)
        pending = listing("P", "Toyota Corola", 9000, "Brisbane, QLD", last_seen_at=old,
                          review_state="pending")
        db.session.commit()
        member.categories = [cat]
        db.session.commit()

        flipped = search.deactivate_stale(days=14)

        self.assertEqual(flipped, 1)
        self.assertFalse(db.session.get(Listing, "J").is_active)
        for fb_id in ("M", "X", "P"):
            self.assertTrue(db.session.get(Listing, fb_id).is_active, fb_id)


class Recheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()
        cat = SearchCategory(name="Fixer Cars")
        db.session.add(cat)
        db.session.flush()
        enriched = utcnow() - timedelta(days=3)
        self.gone = listing("G", "Corolla needs work", 2000, "Brisbane, QLD",
                            detail_fetched_at=enriched)
        self.live = listing("L", "Camry needs work", 5000, "Brisbane, QLD",
                            detail_fetched_at=enriched)
        self.unenriched = listing("U", "Hilux needs work", 7000, "Brisbane, QLD")
        self.junk = listing("J", "Tyres", 200, "Brisbane, QLD", detail_fetched_at=enriched)
        db.session.commit()
        for row in (self.gone, self.live, self.unenriched):
            row.categories = [cat]
        db.session.add(PriceHistory(listing_id="L", price_amount=5000))
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_recheck_marks_gone_and_records_price_drops(self):
        def fake_fetch(fb_id):
            if fb_id == "G":
                return None, True
            if fb_id == "L":
                return {"price_amount": 4000.0, "formatted_price": "A$4,000",
                        "is_sold": False, "photo_urls": [], "description": "still here"}, False
            raise AssertionError(f"unexpected fetch of {fb_id}")

        with mock.patch.object(detail, "fetch_detail", fake_fetch), \
             mock.patch.object(detail, "_throttle"):
            stats = detail.recheck()

        self.assertEqual(stats["checked"], 2)          # never the unenriched or the junk
        self.assertEqual((stats["gone"], stats["live"], stats["price_changes"]), (1, 1, 1))
        self.assertFalse(db.session.get(Listing, "G").is_active)
        live = db.session.get(Listing, "L")
        self.assertTrue(live.is_active)
        self.assertEqual(live.price_amount, 4000.0)
        self.assertIsNotNone(live.last_checked_at)
        self.assertEqual([p.price_amount for p in live.price_history], [5000, 4000.0])
        self.assertIsNone(db.session.get(Listing, "U").last_checked_at)

    def test_recheck_budget_zero_is_a_no_op(self):
        with mock.patch.dict(os.environ, {"FB_RECHECK_BUDGET": "0"}), \
             mock.patch.object(detail, "fetch_detail",
                               side_effect=AssertionError("must not fetch")):
            self.assertEqual(detail.recheck()["checked"], 0)


class DetailParsing(unittest.TestCase):
    PAYLOAD = [{"data": {"viewer": {"marketplace_product_details_page": {
        "target": {"id": "111", "marketplace_listing_title": "2004 Camry",
                   "listing_price": {"amount": "5500.00", "formatted_amount": "A$5,500"},
                   "is_sold": False, "is_pending": False,
                   "redacted_description": {"text": "Needs a head gasket, otherwise tidy car."}},
        "more_like_this": [
            {"id": "222", "marketplace_listing_title": "2006 Camry",
             "listing_price": {"amount": "1.00"}, "is_sold": True},
        ]}}}}]

    def test_price_and_sold_flag_come_only_from_this_listing(self):
        mine = parse_detail_payload(self.PAYLOAD, fb_id="111")
        self.assertEqual((mine["price_amount"], mine["formatted_price"], mine["is_sold"]),
                         (5500.0, "A$5,500", False))
        other = parse_detail_payload(self.PAYLOAD, fb_id="222")
        self.assertEqual((other["price_amount"], other["is_sold"]), (1.0, True))
        neither = parse_detail_payload(self.PAYLOAD)
        self.assertNotIn("price_amount", neither)
        self.assertNotIn("is_sold", neither)
        self.assertIn("head gasket", mine["description"])


class Routes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.client = self.app.test_client()
        with self.app.app_context():
            anchor("Brisbane", -27.47, 153.03)
            anchor("Sydney", -33.87, 151.21)
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            for engine in db.engines.values():
                engine.dispose()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_starter_is_pinned_to_brisbane(self):
        r = self.client.post("/facebook/categories/load-defaults")
        self.assertEqual(r.status_code, 302)
        with self.app.app_context():
            cat = SearchCategory.query.filter_by(name="Fixer Cars").one()
            self.assertEqual((cat.location.name, cat.radius_km, cat.exclude_parts,
                              cat.min_price, cat.max_price), ("Brisbane", 75, True, 300, 10000))
            self.assertEqual(len(cat.searchable_terms), 14)
            self.assertTrue(any(t.is_negative and t.term == "wtb" for t in cat.terms))
            self.assertTrue(any(t.is_negative and t.term == "skyline" for t in cat.terms))
            self.assertFalse(any(t.term in ("damage", "rust", "project") for t in cat.terms))
        page = self.client.get("/facebook/categories")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("Fixer Cars", html)
        self.assertIn("Brisbane", html)
        self.assertIn("None yet", html)             # no places learned before a sweep

    def test_starter_without_its_anchor_is_created_national_with_a_warning(self):
        with self.app.app_context():
            SearchLocation.query.filter_by(name="Brisbane").delete()
            db.session.commit()
        self.client.post("/facebook/categories/load-defaults")
        with self.app.app_context():
            cat = SearchCategory.query.filter_by(name="Fixer Cars").one()
            self.assertIsNone(cat.location_id)
            self.assertIsNone(cat.radius_km)
        page = self.client.get("/facebook/categories")
        self.assertIn("No anchor named", page.get_data(as_text=True))

    def test_create_pin_and_manage_places(self):
        with self.app.app_context():
            brisbane_id = SearchLocation.query.filter_by(name="Brisbane").one().id
        self.client.post("/facebook/categories/add", data={
            "name": "Cheap Utes", "location_id": brisbane_id, "radius_km": "50",
            "exclude_parts": "on", "min_price": "1000"})
        with self.app.app_context():
            cat = SearchCategory.query.filter_by(name="Cheap Utes").one()
            self.assertEqual((cat.location_id, cat.radius_km, cat.exclude_parts),
                             (brisbane_id, 50, True))
            cat_id = cat.id
        # Places by hand, comma separated, deduped by key.
        self.client.post(f"/facebook/categories/{cat_id}/places",
                         data={"label": "Ipswich, QLD; ipswich,qld ; Logan, QLD"})
        with self.app.app_context():
            labels = [p.label for p in SearchCategory.query.get(cat_id).places]
            self.assertEqual(labels, ["Ipswich, QLD", "Logan, QLD"])
            place_id = CategoryPlace.query.filter_by(label="Logan, QLD").one().id
        self.client.post(f"/facebook/categories/places/{place_id}/toggle")
        with self.app.app_context():
            self.assertFalse(db.session.get(CategoryPlace, place_id).enabled)
        # Unpinning drops the radius; parts gate can be turned off.
        self.client.post(f"/facebook/categories/{cat_id}/update", data={
            "name": "Cheap Utes", "priority": "1", "enabled": "on"})
        with self.app.app_context():
            cat = db.session.get(SearchCategory, cat_id)
            self.assertEqual((cat.location_id, cat.radius_km, cat.exclude_parts),
                             (None, None, False))

    def test_anchor_delete_refused_while_a_category_is_pinned_to_it(self):
        self.client.post("/facebook/categories/load-defaults")
        with self.app.app_context():
            brisbane_id = SearchLocation.query.filter_by(name="Brisbane").one().id
        self.client.post(f"/facebook/locations/{brisbane_id}/delete")
        with self.app.app_context():
            self.assertIsNotNone(db.session.get(SearchLocation, brisbane_id))
        page = self.client.get("/facebook/locations")
        self.assertIn("is the anchor for", page.get_data(as_text=True))

    def test_listing_pages_render_placeholder_prices(self):
        with self.app.app_context():
            row = listing("P", "Camry needs work", 1, "Brisbane, QLD")
            row.price_is_placeholder = True
            db.session.commit()
        html = self.client.get("/facebook/?status=all").get_data(as_text=True)
        self.assertIn("Price on enquiry", html)
        html = self.client.get("/facebook/listing/P").get_data(as_text=True)
        self.assertIn("Price on enquiry", html)


if __name__ == "__main__":
    unittest.main()
