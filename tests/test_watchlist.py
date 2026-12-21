"""Market prices on listings, and the watchlist: what it says, once, and only in the notifications."""
import glob
import json
import os
import sys
import unittest
from datetime import timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from facebook_scraper import maintenance, pricing, report_toggles, runner, valuation, watchlist
from facebook_scraper.db_instance import db
from facebook_scraper.models import Listing, ListingAnalysis, PriceHistory, WatchedListing, utcnow
from facebook_scraper.notify import mailer
from facebook_scraper.scrapers import detail, search
from facebook_scraper.tests.test_fixers import Base


class Own(Base):
    def setUp(self):
        super().setUp()
        for target, name, value in ((report_toggles, "PATH", os.path.join(self.tmp, "toggles.json")),):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        for key in ("SMTP_HOST", "MAIL_FROM", "MAIL_TO"):
            os.environ.pop(key, None)                                # Base restores the environment
        self.page = self.app.test_client()

    def get(self, path, **args):
        return self.page.get("/facebook" + path, query_string=args).get_data(as_text=True)


class MarketPrices(Own):
    def setUp(self):
        super().setUp()
        for i, price in enumerate((8000, 8400, 8800, 9000, 9200, 9600, 10000, 10400, 11000)):
            self.add(f"c{i}", "2012 Toyota Corolla", year=2012, make="Toyota", model="Corolla", price_amount=price,
                     description="Tidy, full history.", seller_id=f"s{i}")

    def price(self):
        with mock.patch.object(pricing, "assert_scrape_lock_held"):
            stats = valuation.main()
        db.session.expire_all()
        return stats

    def one(self, fb_id="x", price=6500, **kw):
        return self.add(fb_id, kw.pop("title", "2012 Toyota Corolla"), **{"year": 2012, "make": "Toyota", "model": "Corolla",
                        "price_amount": price, "description": "Tidy.", "seller_id": fb_id, **kw})

    def test_a_cheap_one_is_marked_and_sorts_first(self):
        x = self.one()
        self.assertEqual(self.price()["priced"], 10)
        self.assertEqual((x.market_price, x.market_confidence, x.market_n), (9200.0, "high", 9))      # not counting itself
        self.assertAlmostEqual(x.below_market, (9200 - 6500) / 9200 * 100)
        marked = Listing.query.filter(Listing.below_market.isnot(None)).order_by(Listing.below_market.desc()).all()
        self.assertEqual(marked[0], x)
        self.assertEqual(set(marked), {l for l in Listing.query if l.below_market is not None})       # SQL and Python agree
        html = self.get("/", status="active", sort="below")
        self.assertIn("29% below market", html)
        self.assertLess(html.index("/facebook/listing/x"), html.index("/facebook/listing/c0"))
        self.assertEqual(self.price()["changed"], 0)                                                  # nothing rewritten
        x.price_amount = 9000.0                                      # the discount follows the price at once
        db.session.commit()
        self.assertIsNone(x.below_market)

    def test_what_is_never_marked(self):
        rows = {
            "a wreck": self.one("wreck", 3900, description="Blown engine, sold as is, needs towing."),
            "a part": self.one("part", 3900, is_part=True),
            "a deposit or a scam": self.one("scam", 2500),
            "a placeholder": self.one("token", 1234, price_is_placeholder=True),
            "an auction bid": self.one("lot", 3900, source="pickles"),
            "one of a kind": self.one("rare", 3900, title="1999 Lexus LX470", make="Lexus", model="LX470", year=1999),
            "hardly under": self.one("near", 8700),
        }
        self.price()
        for why, row in rows.items():
            self.assertIsNone(row.below_market, why)
        self.assertIsNone(rows["a wreck"].market_price)
        marked = Listing.query.filter(Listing.below_market.isnot(None)).all()
        self.assertEqual([l.fb_id for l in marked], ["c0"])           # the cheapest honest one

    def test_one_that_stops_qualifying_loses_its_figure(self):
        x = self.one()
        self.price()
        x.fb_category_id = "999"
        db.session.commit()
        self.price()
        self.assertIsNone(x.market_price)

    def test_a_marked_one_has_its_description_fetched_first(self):
        x = self.one(detail_fetched_at=None, found_via_category_id=None, first_seen_at=utcnow() - timedelta(days=5))
        self.add("new", "2015 Tyres", detail_fetched_at=None, found_via_category_id=None)
        self.price()
        self.assertIsNotNone(x.below_market)
        fetched = []
        with mock.patch.object(detail, "fetch_detail", lambda i: (fetched.append(i), (None, False))[1]), \
             mock.patch.object(detail.pacing, "quiet_now", return_value=False):
            detail.main(1)
        self.assertEqual(fetched, ["x"])


class Watchlist(Own):
    def setUp(self):
        super().setUp()
        self.car = self.add("1", "2005 Mazda MX-5", price_amount=9000.0, formatted_price="A$9,000", url="https://example.test/1")

    def news(self, **changes):
        """Change the listing the way a scan would (a new price goes in its history),
        and return the watchlist's notices by key."""
        for k, v in changes.items():
            setattr(self.car, k, v)
            if k == "price_amount":
                db.session.add(PriceHistory(listing_id=self.car.fb_id, seen_at=utcnow(), price_amount=v))
        db.session.commit()
        return {n["key"]: n for n in watchlist.notices(utcnow())}

    def test_watching_from_the_pages(self):
        star = self.page.post("/facebook/listing/1/watch", data={"on": "1"}, headers={"HX-Request": "true"}).get_data(as_text=True)
        self.assertIn('aria-pressed="true"', star)
        self.assertIn('aria-pressed="true"', self.get("/", status="active"))
        self.page.post("/facebook/listing/1/watch", data={"on": "1", "note": "  ask about <the> roof "})
        self.assertIn("ask about &lt;the&gt; roof", self.get("/watchlist"))
        self.page.post("/facebook/listing/1/watch", data={"on": "1"}, headers={"HX-Request": "true"})
        self.assertEqual(db.session.get(WatchedListing, "1").note, "ask about <the> roof")             # the star keeps the note
        with mock.patch("facebook_scraper.scrapers.detail.ensure_gallery"):
            self.assertIn("ask about &lt;the&gt; roof", self.get("/listing/1"))
        r = self.page.post("/facebook/listing/1/watch", data={"on": "0", "back": "list"})
        self.assertTrue(r.headers["Location"].endswith("/facebook/watchlist"))
        self.assertIn("Nothing watched", self.get("/watchlist"))
        self.assertEqual(self.page.post("/facebook/listing/nope/watch", data={"on": "1"}).status_code, 404)

    def test_a_drop_is_news_once(self):
        watchlist.watch(self.car, "swap the hardtop")
        self.assertEqual(self.news(), {})
        drop = self.news(price_amount=8200.0)
        self.assertEqual(list(drop), ["facebook:watch:1:drop:8200"])
        self.assertEqual(drop["facebook:watch:1:drop:8200"]["detail"], "Dropped from $9,000 to $8,200")
        self.assertEqual(list(self.news(price_amount=8600.0)), ["facebook:watch:1:drop:8200"])   # up: nothing new
        self.assertEqual(list(self.news(price_amount=8400.0)), ["facebook:watch:1:drop:8200"])   # not a new low
        self.assertEqual(list(self.news(price_amount=8000.0)), ["facebook:watch:1:drop:8000"])
        self.assertEqual(self.news(price_amount=1.0), {})                       # "make an offer" isn't a drop
        self.assertEqual(self.news(price_amount=9500.0), {})
        self.assertIn("was $9,000", self.get("/watchlist"))

    def test_a_first_real_price_is_where_a_drop_starts(self):
        self.car.price_amount = 1.0
        watchlist.watch(self.car)
        self.assertEqual(self.news(price_amount=7000.0), {})
        self.assertEqual(list(self.news(price_amount=6500.0)), ["facebook:watch:1:drop:6500"])

    def test_an_auction_about_to_end_then_ended(self):
        self.news(source="pickles", auction_end=utcnow() + timedelta(hours=30), price_kind="current_bid")
        watchlist.watch(self.car)
        self.assertEqual(self.news(), {})                                       # more than a day off
        end = utcnow().replace(hour=12) + timedelta(days=1)
        self.news(auction_end=end)
        soon = {n["key"]: n for n in watchlist.notices(end - timedelta(hours=5))}
        key = f"facebook:watch:1:ending:{end:%Y%m%d}"
        self.assertEqual(list(soon), [key])
        self.assertFalse(soon[key]["soon"])
        self.assertTrue(watchlist.notices(end - timedelta(hours=2))[0]["soon"])
        self.news(price_amount=100.0)                                           # a bid isn't a price
        late = end + timedelta(minutes=4)                                       # a late bid moved it: the same news
        self.news(auction_end=late)
        self.assertEqual([n["key"] for n in watchlist.notices(late - timedelta(hours=2))], [key])
        relisted = end + timedelta(days=7)                                      # a later auction: new news
        self.news(auction_end=relisted)
        self.assertEqual([n["key"] for n in watchlist.notices(relisted - timedelta(hours=2))],
                         [f"facebook:watch:1:ending:{relisted:%Y%m%d}"])
        self.assertEqual(list(self.news(auction_end=utcnow() - timedelta(minutes=1))), ["facebook:watch:1:ended"])

    def test_gone(self):
        watchlist.watch(self.car)
        self.assertEqual(self.news(is_sold=True)["facebook:watch:1:sold"]["detail"], "Sold")
        self.assertEqual(self.news(is_sold=False), {})
        self.assertEqual(self.news(is_active=False)["facebook:watch:1:gone"]["detail"], "No longer listed")

    def test_nothing_is_emailed(self):
        """The bell is the only way the watchlist speaks: no runner step, no switch, no mail."""
        self.assertFalse(hasattr(watchlist, "run"))
        self.assertNotIn("watchlist", runner.STEPS)
        for job, steps in runner.JOBS.items():
            self.assertNotIn("watchlist", steps, job)
        for _, fn in runner.STEPS.values():
            self.assertNotEqual(getattr(fn, "__module__", ""), watchlist.__name__)
        self.assertNotIn("watchlist", report_toggles.REPORTS)
        self.assertNotIn("Watchlist:", self.get("/reports"))
        other = self.add("2", "2001 Honda S2000", price_amount=20000.0)
        watchlist.watch(self.car); watchlist.watch(other)
        other.is_sold = True
        with mock.patch.object(mailer, "send", side_effect=AssertionError("emailed")):
            news = self.news(price_amount=8000.0)
            self.page.get("/facebook/api/notices")
        self.assertEqual(set(news), {"facebook:watch:1:drop:8000", "facebook:watch:2:sold"})
        self.assertEqual(glob.glob(os.path.join(self.outbox, "*")), [])

    def test_a_watched_one_is_kept_and_looked_at_first(self):
        self.news(found_via_category_id=None, last_seen_at=utcnow() - timedelta(days=60),
                  detail_fetched_at=utcnow() - timedelta(hours=5), last_checked_at=None)
        keep = maintenance.unassigned_filter(Listing.query).filter(Listing.fb_id == "1")
        self.assertEqual(keep.count(), 1)
        looked = []
        def recheck():
            looked.clear()
            with mock.patch.object(detail, "fetch_detail", lambda i: (looked.append(i), (None, False))[1]), \
                 mock.patch.object(detail.pacing, "quiet_now", return_value=False), \
                 mock.patch.dict(os.environ, {"FB_RECHECK_BUDGET": "2", "FB_RECHECK_MIN_AGE_HOURS": "48"}):
                detail.recheck()
            return list(looked)
        self.assertEqual(recheck(), [])                                          # unclassified: nobody's asking
        watchlist.watch(self.car)
        self.assertEqual(keep.count(), 0)
        search.deactivate_stale()
        db.session.refresh(self.car)
        self.assertTrue(self.car.is_active)
        self.assertEqual(recheck(), ["1"])
        self.assertEqual(recheck(), [])                                          # checked a moment ago

    def test_notices(self):
        def get():
            return {n["key"]: n for n in self.page.get("/facebook/api/notices").json["notices"]}
        self.assertEqual(get(), {})
        for n, (verdict, age) in enumerate((("strong_buy", 1), ("strong_buy", 9), ("consider", 1))):
            self.add(f"site:j{n}", "Project car", price_amount=2000.0)
            db.session.add(ListingAnalysis(listing_id=f"site:j{n}", kind="fixer", status="ok", score=50,
                                           analysed_at=utcnow() - timedelta(days=age), result_json=json.dumps({"verdict": verdict})))
        db.session.commit()
        self.assertEqual({k: n["url"] for k, n in get().items()}, {"facebook:buy:site:j0": "/facebook/listing/site:j0"})
        watchlist.watch(self.car)
        self.assertEqual(len(get()), 1)                                          # nothing has happened to it
        self.car.price_amount = 8200.0
        db.session.commit()
        self.assertEqual(get()["facebook:watch:1:drop:8200"]["detail"], "Dropped from $9,000 to $8,200")
        self.car.source, self.car.auction_end = "pickles", utcnow() + timedelta(hours=30)
        db.session.commit()
        self.assertEqual(len(get()), 1)
        self.car.auction_end = utcnow() + timedelta(hours=2, minutes=10)
        db.session.commit()
        self.assertTrue(get()[f"facebook:watch:1:ending:{self.car.auction_end:%Y%m%d}"]["soon"])
        self.car.is_sold = True
        db.session.commit()
        self.assertEqual(get()["facebook:watch:1:sold"]["detail"], "Sold")


if __name__ == "__main__":
    unittest.main()
