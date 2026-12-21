"""The Trends page: daily price snapshots read back as lines, one per year of manufacture.
Every row here is made up."""
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from facebook_scraper import trends
from facebook_scraper.db_instance import db
from facebook_scraper.models import CarBrand, CarModel, PriceSnapshot
from facebook_scraper.tests.test_fixers import Base


class Trends(Base):
    def setUp(self):
        super().setUp()
        self.page = self.app.test_client()

    def snap(self, make, model, year, period, n=10, median=10000.0, state="AU", source="facebook"):
        db.session.add(PriceSnapshot(source=source, make=make, model=model, year=year, period=period, state=state,
                                     n=n, median=median, p25=median * 0.9, p75=median * 1.1))

    def data(self, status=200, **args):
        r = self.page.get("/facebook/api/trends", query_string=args)
        self.assertEqual(r.status_code, status)
        return r.json

    def corollas(self):
        for day, price in (("2026-11-03", 9000.0), ("2026-11-01", 9400.0), ("2026-11-02", 9200.0)):
            self.snap("toyota", "corolla", 2012, day, n=12, median=price)
            self.snap("toyota", "corolla", 2012, day, n=5, median=price + 300, state="QLD")
        self.snap("toyota", "corolla", 2015, "2026-11-03", n=3, median=13000.0)
        self.snap("toyota", "corolla", 2012, "2026-11-04", n=99, median=1.0, source="other")
        db.session.commit()

    def test_one_line_per_year_oldest_day_first(self):
        self.corollas()
        d = self.data(make="toyota", model="corolla")
        self.assertEqual((d["label"], d["state"], d["states"], d["thin"]), ("Toyota Corolla", "AU", ["AU", "QLD"], 8))
        self.assertEqual([y["year"] for y in d["years"]], [2012, 2015])
        line = d["years"][0]
        self.assertEqual([p["date"] for p in line["points"]], ["2026-11-01", "2026-11-02", "2026-11-03"])   # the other source isn't in it
        self.assertEqual(line["points"][0], {"date": "2026-11-01", "median": 9400.0, "p25": 9400.0 * 0.9,
                                             "p75": 9400.0 * 1.1, "n": 12})
        self.assertEqual(line["comparables"], 36)
        self.assertEqual(d["years"][1]["points"][0]["n"], 3)            # thin data still comes back, with its count

    def test_a_state(self):
        self.corollas()
        d = self.data(make="Toyota", model="Corolla", state="qld")
        self.assertEqual(d["state"], "QLD")
        self.assertEqual([y["year"] for y in d["years"]], [2012])
        self.assertEqual(d["years"][0]["points"][-1]["median"], 9300.0)
        self.assertEqual(self.data(make="toyota", model="corolla", state="WA")["state"], "AU")   # none there: the country

    def test_the_main_years_are_the_best_covered(self):
        for year in range(2000, 2010):
            self.snap("mazda", "mx5", year, "2026-11-01", n=4 + year % 2000)
        db.session.commit()
        self.assertEqual(self.data(make="mazda", model="mx5")["main"], [2004, 2005, 2006, 2007, 2008, 2009])

    def test_unknown(self):
        self.corollas()
        self.assertIn("error", self.data(404, make="toyota", model="camry"))
        self.assertIn("error", self.data(404))

    def test_models_most_listed_first_with_their_names(self):
        self.corollas()
        self.snap("mazda", "mx5", 2005, "2026-11-02", n=30)
        self.snap("mazda", "mx5", 2005, "2026-10-01", n=90)                # an older day doesn't count
        self.snap("mercedesbenz", "cclass", 2010, "2026-11-01", n=8)
        self.snap("mercedesbenz", "cclass", 2011, "2026-11-01", n=8)
        brand = CarBrand(name="Mazda")
        db.session.add(brand)
        db.session.flush()
        db.session.add(CarModel(brand_id=brand.id, name="MX-5", search_term="mx-5"))
        db.session.commit()
        index = trends.models_index()
        self.assertEqual([(m["label"], m["n"]) for m in index],
                         [("Mazda MX-5", 30), ("Mercedes-Benz C-Class", 16), ("Toyota Corolla", 15)])
        html = self.page.get("/facebook/trends").get_data(as_text=True)
        self.assertLess(html.index("Mazda MX-5 · 30"), html.index("Toyota Corolla · 15"))
        self.assertIn('value="mazda|mx5" selected', html)
        html = self.page.get("/facebook/trends", query_string={"make": "toyota", "model": "corolla"}).get_data(as_text=True)
        self.assertIn('value="toyota|corolla" selected', html)

    def test_labels_without_a_taxonomy(self):
        self.assertEqual(trends.label("mazda", "cx5"), "Mazda CX-5")
        self.assertEqual(trends.label("hyundai", "i30"), "Hyundai i30")
        self.assertEqual(trends.label("bmw", "3series"), "BMW 3 Series")
        self.assertEqual(trends.label("toyota", "rav4"), "Toyota RAV4")
        self.assertEqual(trends.label("mercedesbenz", "eclass"), "Mercedes-Benz E-Class")

    def test_the_page_with_nothing_yet(self):
        html = self.page.get("/facebook/trends").get_data(as_text=True)
        self.assertIn("No price snapshots yet", html)
        self.assertIn('href="/facebook/trends"', html)                      # in the navigation

    def test_a_listing_links_to_its_trend(self):
        self.corollas()
        self.add("c1", "2012 Toyota Corolla Ascent", year=2012, make="Toyota", model="Corolla")
        self.add("c2", "2019 Toyota Corolla", year=2019, make="Toyota", model="Corolla")
        self.add("h1", "2012 Honda Jazz", year=2012, make="Honda", model="Jazz")
        with mock.patch("facebook_scraper.scrapers.detail.ensure_gallery"):
            one, other_year, none = (self.page.get(f"/facebook/listing/{i}").get_data(as_text=True) for i in ("c1", "c2", "h1"))
        self.assertIn("/facebook/trends?make=toyota&amp;model=corolla&amp;year=2012", one)
        self.assertIn('/facebook/trends?make=toyota&amp;model=corolla"', other_year)
        self.assertNotIn("/facebook/trends?", none)


if __name__ == "__main__":
    unittest.main()
