"""The MX-5 report's geography and its auction-lot watcher. No network, no real
database, no real `claude` calls. Run from apps/ with

    python -m unittest discover -s facebook_scraper/tests -t .
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from facebook_scraper.analysis import claude_cli, galleries, mx5_parts
from facebook_scraper.db_instance import db
from facebook_scraper.models import (CategoryPlace, Listing, ListingAnalysis, ListingPhoto,
                                     utcnow)
from facebook_scraper.notify import mailer
from facebook_scraper.scrapers import detail, images
from facebook_scraper.tests.test_mx5_report import ReportBase, good_result


def ok(data):
    return {"ok": True, "data": data, "error": None, "cost_usd": 0.1, "duration_ms": 1,
            "raw_session_id": "s"}


class AuctionBase(ReportBase):
    def lot(self, fb_id, title="2001 Mazda MX-5", **kw):
        defaults = dict(
            source="pickles", url=f"https://pickles.test/{fb_id}", is_active=True, is_sold=False,
            year=2001, make="Mazda", model="MX-5", location_text="Eagle Farm, QLD",
            location_state="QLD", location_lat=-27.43, location_lng=153.08,
            price_amount=1500.0, price_kind="current_bid", formatted_price="bid $1,500",
            auction_end=utcnow() + timedelta(days=2), damage="Rear impact",
            wovr="Repairable write-off", driveable=False, last_seen_at=utcnow(),
            first_seen_at=utcnow(), detail_fetched_at=utcnow())
        defaults.update(kw)
        row = Listing(fb_id=fb_id, title=title, **defaults)
        db.session.add(row)
        db.session.commit()
        return row

    def ids(self, rows):
        return [l.fb_id for l in rows]


class FacebookGeography(ReportBase):
    def test_only_the_brisbane_area_counts(self):
        self.seed()      # no places learned: falls back to the home area
        self.add("bris", "Mazda MX-5 2001", car_model_id=self.mx5.id)
        self.add("yep", "Mazda MX-5 2001", car_model_id=self.mx5.id,
                 location_text="Yeppoon, QLD")
        self.add("cairns", "Mazda MX-5 2001", car_model_id=self.mx5.id,
                 location_text="Cairns, QLD")
        self.add("bund-fv", "NB MX5 bonnet", found_via_category_id=self.cat.id,
                 location_text="Bundaberg, QLD")
        self.add("ipswich-fv", "NB MX5 bonnet", found_via_category_id=self.cat.id,
                 location_text="Ipswich, QLD")
        self.assertEqual({l.fb_id for l in mx5_parts.find_candidates()}, {"bris", "ipswich-fv"})

    def test_the_category_s_own_learned_places_win_when_it_has_any(self):
        self.seed()
        for label in ("Brisbane, QLD", "Caboolture, QLD"):
            db.session.add(CategoryPlace(category_id=self.cat.id, label=label))
        db.session.add(CategoryPlace(category_id=self.cat.id, label="Gold Coast, QLD",
                                     enabled=False))
        db.session.commit()
        self.add("1", "MX5 bonnet", found_via_category_id=self.cat.id)
        self.add("2", "MX5 bonnet", found_via_category_id=self.cat.id,
                 location_text="caboolture,qld")
        self.add("3", "MX5 bonnet", found_via_category_id=self.cat.id,
                 location_text="Ipswich, QLD")          # a home town, but not learned here
        self.add("4", "MX5 bonnet", found_via_category_id=self.cat.id,
                 location_text="Gold Coast, QLD")       # learned but disabled
        # No location at all: the category's own Brisbane search found it, so it
        # stays; a model-matched listing that can't be placed does not.
        self.add("5", "MX5 bonnet", found_via_category_id=self.cat.id, location_text=None)
        self.add("6", "Mazda MX-5 2001", car_model_id=self.mx5.id, location_text=None)
        self.assertEqual({l.fb_id for l in mx5_parts.find_candidates()}, {"1", "2", "5"})


class AuctionCandidates(AuctionBase):
    def test_national_nb_years_live_lots_only_soonest_first(self):
        self.seed()
        now = utcnow()
        self.lot("perth", location_text="Welshpool, WA", location_state="WA",
                 auction_end=now + timedelta(days=3))                       # yes: nationwide
        self.lot("soon", auction_end=now + timedelta(hours=3))             # yes, first
        self.lot("nc", year=2008, auction_end=now + timedelta(days=1))     # NC: no fit
        self.lot("noyear", year=None, auction_end=now + timedelta(days=1))  # unknown stays
        self.lot("ended", auction_end=now - timedelta(minutes=5))          # over
        self.lot("sold", is_sold=True, price_kind="sold")                  # sold
        self.lot("inactive", is_active=False)
        self.lot("camry", title="2005 Toyota Camry", make="Toyota", model="Camry")
        self.lot("noend", auction_end=None)                                # unknown end: live
        self.lot("stale", last_seen_at=now - timedelta(days=30))
        self.lot("model-only", title="Mazda roadster", car_model_id=self.mx5.id)
        self.add("fb", "NB MX5 bonnet", found_via_category_id=self.cat.id)
        got = self.ids(mx5_parts.find_auction_candidates())
        self.assertEqual(got[:1], ["soon"])
        self.assertEqual(set(got), {"soon", "noyear", "perth", "model-only", "noend"})
        self.assertEqual(got[-1], "noend")                          # unknown end sorts last
        ends = [l.auction_end for l in mx5_parts.find_auction_candidates()[:-1]]
        self.assertEqual(ends, sorted(ends))
        # Facebook ones never show up on the auction side, nor the reverse.
        self.assertEqual(self.ids(mx5_parts.find_facebook_candidates()), ["fb"])

    def test_analysed_lots_are_not_redone_but_errors_retry(self):
        self.seed()
        self.lot("done")
        self.lot("failed")
        self.lot("gave-up")
        db.session.add_all([
            ListingAnalysis(listing_id="done", kind=mx5_parts.AUCTION_KIND, status="ok", attempts=1,
                         result_json='{"_analysis_version": %d}' % mx5_parts.ANALYSIS_VERSION),
            ListingAnalysis(listing_id="failed", kind=mx5_parts.AUCTION_KIND, status="error",
                            attempts=1),
            ListingAnalysis(listing_id="gave-up", kind=mx5_parts.AUCTION_KIND, status="error",
                            attempts=3)])
        db.session.commit()
        self.assertEqual(self.ids(mx5_parts.find_auction_candidates()), ["failed"])

    def test_the_cap_reserves_up_to_half_for_auctions_and_unused_room_flows_over(self):
        self.seed()
        for i in range(10):
            self.add(f"fb{i}", f"MX5 part {i}", found_via_category_id=self.cat.id,
                     first_seen_at=utcnow() - timedelta(minutes=i))
        for i in range(10):
            self.lot(f"au{i}", auction_end=utcnow() + timedelta(hours=i + 1))
        got = self.ids(mx5_parts.find_candidates(limit=4))
        self.assertEqual(got, ["fb0", "fb1", "au0", "au1"])        # 2 + 2, soonest auctions
        self.assertEqual(len(mx5_parts.find_candidates()), 20)
        # Few Facebook candidates: auctions take the room.
        Listing.query.filter(Listing.fb_id.in_([f"fb{i}" for i in range(1, 10)])).delete()
        db.session.commit()
        self.assertEqual(self.ids(mx5_parts.find_candidates(limit=4)),
                         ["fb0", "au0", "au1", "au2"])
        # Few auctions: Facebook takes the room.
        Listing.query.filter(Listing.fb_id.like("au%")).delete()
        self.lot("only", auction_end=utcnow() + timedelta(hours=1))
        for i in range(1, 6):
            self.add(f"x{i}", f"MX5 part {i}", found_via_category_id=self.cat.id)
        self.assertEqual(len(mx5_parts.find_candidates(limit=4)), 4)
        self.assertIn("only", self.ids(mx5_parts.find_candidates(limit=4)))


class AuctionPhotos(AuctionBase):
    def test_photos_download_without_touching_facebook(self):
        self.seed()
        row = self.lot("p1", detail_fetched_at=None)        # even without the ingest stamp
        db.session.add_all([ListingPhoto(listing_id="p1", idx=i, remote_url=f"https://img.test/{i}.jpg")
                            for i in range(2)])
        db.session.commit()
        static = tempfile.mkdtemp()

        def cache(name, url):
            path = f"photos/{name}.jpg"
            os.makedirs(os.path.join(static, "photos"), exist_ok=True)
            with open(os.path.join(static, path), "wb") as fh:
                fh.write(b"jpeg")
            return path

        with mock.patch.object(detail, "fetch_detail", side_effect=AssertionError("facebook!")), \
                mock.patch.object(images, "cache_image", side_effect=cache), \
                mock.patch.object(images, "_STATIC_DIR", static):
            paths = galleries.prepare_photos(row, 10)
        self.assertEqual(len(paths), 2)
        self.assertTrue(all(os.path.isfile(p) for p in paths))


class AuctionPrompt(AuctionBase):
    def test_the_prompt_describes_a_whole_car_at_auction(self):
        self.seed()
        row = self.lot("1", description="Sold as is.", colour_ext="Blue", odometer_km=150000,
                       driveable=False, starts=None, has_keys=True)
        prompt = mx5_parts.build_auction_prompt(row)
        for needle in ("AUCTION LOT", "RIGHT-hand drive", "front guard", "Pickles",
                       "Eagle Farm, QLD", "Rear impact", "Repairable write-off",
                       "Driveable: no", "Starts: unknown", "Keys: yes", "bid $1,500",
                       "Brisbane time", "PRESENT on the car", "Sold as is."):
            self.assertIn(needle, prompt)
        self.assertIn("RIGHT-hand drive", mx5_parts.build_prompt(self.add("fb", "MX5 door")))
        self.assertNotIn("AUCTION LOT", mx5_parts.build_prompt(self.add("fb2", "MX5 door")))


class AuctionRunAndEmail(AuctionBase):
    def run_report(self, outcomes, cap="10"):
        calls = []

        def fake_analyse(prompt, photos, schema, **kw):
            calls.append(prompt)
            return outcomes.pop(0)

        with mock.patch.object(mx5_parts, "prepare_photos", return_value=[]), \
                mock.patch.object(claude_cli, "analyse", fake_analyse), \
                mock.patch.dict(os.environ, {"MX5_MAX_PER_RUN": cap}):
            return mx5_parts.main(), calls

    def hit(self, **part):
        data = good_result()
        data["parts"]["soft_top"].update(available="yes", condition="good", fits_nb="yes")
        data["parts"]["bonnet"].update(available="yes", is_blue=True, fits_nb="yes", **part)
        return data

    def test_an_auction_lot_is_analysed_under_its_own_kind_and_emailed_in_its_own_section(self):
        self.seed()
        end = datetime(2026, 12, 4, 5, 30) + timedelta(days=3650)       # naive UTC, ten years out
        self.lot("au1", auction_end=end, location_text="Eagle Farm, QLD")
        self.add("fb1", "NB MX5 bonnet blue", found_via_category_id=self.cat.id)
        stats, calls = self.run_report([ok(self.hit()), ok(self.hit())])
        self.assertEqual((stats["candidates"], stats["auction_candidates"], stats["analysed"],
                          stats["new_matches"], stats["emailed_matches"]), (2, 1, 2, 2, 2))
        self.assertTrue(any("AUCTION LOT" in c for c in calls))
        self.assertTrue(any("Facebook Marketplace listing" in c for c in calls))
        rows = {r.listing_id: r for r in ListingAnalysis.query.all()}
        self.assertEqual((rows["au1"].kind, rows["fb1"].kind),
                         (mx5_parts.AUCTION_KIND, mx5_parts.KIND))
        self.assertTrue(rows["au1"].is_match and rows["au1"].notified_at is not None)

        files = sorted(os.listdir(self.outbox))
        with open(os.path.join(self.outbox, files[0]), encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("At auction", body)
        self.assertIn("Facebook Marketplace", body)
        self.assertIn("https://pickles.test/au1", body)
        self.assertIn("Pickles", body)
        self.assertIn("Eagle Farm, QLD", body)
        self.assertIn("bid $1,500", body)
        self.assertIn("Rear impact", body)
        self.assertIn("Repairable write-off", body)
        self.assertIn("Driveable", body)
        self.assertLess(body.index("Facebook Marketplace"), body.index("At auction"))
        self.assertIn("plus 1 at auction", " ".join(files + [body]))

        # Once per lot: a second run analyses and emails nothing.
        stats, _ = self.run_report([])
        self.assertEqual((stats["candidates"], stats["emailed_matches"]), (0, 0))

    def test_digest_formats_the_end_in_brisbane_time(self):
        self.seed()
        row = self.lot("au1", auction_end=datetime(2026, 12, 4, 5, 30))
        db.session.add(ListingAnalysis(listing_id="au1", kind=mx5_parts.AUCTION_KIND,
                                       status="ok", is_match=True,
                                       result_json=json.dumps(self.hit())))
        db.session.commit()
        subject, html, text = mx5_parts.build_digest(ListingAnalysis.query.all())
        self.assertIn("Fri 4 Dec, 3:30 pm", html)
        self.assertIn("Fri 4 Dec, 3:30 pm", text)
        self.assertIn("auction lot", subject)
        self.assertNotIn("Facebook Marketplace", html)            # no heading when alone
        self.assertEqual(mx5_parts.brisbane_time(datetime(2026, 12, 4, 14, 5)), "Sat 5 Dec, 12:05 am")
        self.assertEqual(mx5_parts.brisbane_time(datetime(2026, 12, 4, 2, 0)), "Fri 4 Dec, 12:00 pm")

    def test_lots_whose_auction_has_ended_are_not_emailed(self):
        self.seed()
        self.lot("over", auction_end=utcnow() - timedelta(minutes=1))
        self.lot("sold", is_sold=True)
        self.lot("live")
        for lot_id in ("over", "sold", "live"):
            db.session.add(ListingAnalysis(listing_id=lot_id, kind=mx5_parts.AUCTION_KIND,
                                           status="ok", is_match=True,
                                           result_json=json.dumps(self.hit())))
        db.session.commit()
        out = mx5_parts.notify_pending()
        self.assertEqual((out["matches"], out["ended"], out["emailed"]), (1, 2, True))
        rows = {r.listing_id: r for r in ListingAnalysis.query.all()}
        self.assertIsNotNone(rows["live"].notified_at)
        self.assertIsNone(rows["over"].notified_at)
        self.assertIsNone(rows["sold"].notified_at)
        with open(os.path.join(self.outbox, sorted(os.listdir(self.outbox))[0]),
                  encoding="utf-8") as fh:
            self.assertNotIn("pickles.test/over", fh.read())

    def test_only_ended_matches_means_no_email_at_all(self):
        self.seed()
        self.lot("over", auction_end=utcnow() - timedelta(minutes=1))
        db.session.add(ListingAnalysis(listing_id="over", kind=mx5_parts.AUCTION_KIND,
                                       status="ok", is_match=True,
                                       result_json=json.dumps(self.hit())))
        db.session.commit()
        with mock.patch.object(mailer, "send") as send:
            out = mx5_parts.notify_pending()
        send.assert_not_called()
        self.assertEqual((out["matches"], out["emailed"], out["ended"]), (0, False, 1))

    def test_the_verdict_is_the_same_code_for_both_kinds(self):
        self.seed()
        self.lot("au1")
        stats, _ = self.run_report([ok(good_result())])
        self.assertEqual((stats["analysed"], stats["new_matches"], stats["emailed_matches"]),
                         (1, 0, 0))
        row = ListingAnalysis.query.one()
        self.assertEqual((row.kind, row.is_match), (mx5_parts.AUCTION_KIND, False))


if __name__ == "__main__":
    unittest.main()
