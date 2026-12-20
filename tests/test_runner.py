"""The run's state as the page reads it, and the one bulk delete (a job like any other)."""
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from facebook_scraper import maintenance, runner
from facebook_scraper.db_instance import db
from facebook_scraper.models import (CarBrand, CarModel, Listing, ListingAnalysis, ListingPhoto, PriceHistory)
from facebook_scraper.tests.test_fixer_categories import make_app


class StoppedRun(unittest.TestCase):
    """A run killed part-way (power cut, restart) leaves "running" in the status file."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        for name, file in (("_INSTANCE", ""), ("LOCK_PATH", "scrape.lock"), ("STATUS_PATH", "status.json"), ("MARKER_PATH", "pending")):
            p = mock.patch.object(runner, name, os.path.join(self.dir.name, file))
            p.start()
            self.addCleanup(p.stop)

    def test_running_needs_someone_holding_the_lock(self):
        runner._write_status(running=True, job="all", result=None)
        lock = runner.FileLock(runner.LOCK_PATH)
        lock.acquire()
        try:
            self.assertTrue(runner.read_status()["running"])
        finally:
            lock.release()
        status = runner.read_status()
        self.assertFalse(status["running"])
        self.assertFalse(status["result"]["success"])
        self.assertIn("stopped", status["result"]["error"])

    def test_a_finished_run_is_left_as_it_was(self):
        runner._write_status(running=False, result={"success": True})
        self.assertEqual(runner.read_status()["result"], {"success": True})

    def test_the_marker_goes_with_its_process(self):
        self.assertTrue(runner.create_manual_marker())
        self.assertTrue(runner.read_status()["running"])            # queued: no process known yet
        with mock.patch.object(runner.os.path, "isdir", return_value=True), \
                mock.patch.object(runner, "open", create=True) as fake:
            real = open

            def opener(path, *a, **k):
                if str(path).startswith("/proc/"):
                    if gone:
                        raise FileNotFoundError(path)
                    return __import__("io").BytesIO(b"python\0tasks.py\0all\0--manual")
                return real(path, *a, **k)
            fake.side_effect = opener
            gone = False
            runner.note_manual_pid(4242)
            self.assertTrue(runner.manual_marker_active())
            gone = True
            self.assertFalse(runner.manual_marker_active())
        self.assertFalse(os.path.exists(runner.MARKER_PATH))
        runner.note_manual_pid(4242)                                # cleared already: not brought back
        self.assertFalse(os.path.exists(runner.MARKER_PATH))


class Purge(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.dir.cleanup)
        self.app = make_app(self.dir.name)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.addCleanup(self.ctx.pop)
        brand = CarBrand(name="Mazda")
        model = CarModel(brand=brand, name="MX-5", search_term="mazda mx-5")
        db.session.add(model)
        db.session.flush()
        for i in range(10):
            db.session.add(Listing(fb_id=f"keep{i}", title="MX-5", car_model_id=model.id))
        db.session.add(Listing(fb_id="ask", title="maybe", review_state="pending"))
        for i in range(7):
            db.session.add(Listing(fb_id=f"junk{i}", title="tyres", thumbnail_path=f"listing_photos/junk{i}.jpg"))
            db.session.add(ListingPhoto(listing_id=f"junk{i}", idx=0, local_path=f"listing_photos/junk{i}-0.jpg"))
            db.session.add(PriceHistory(listing_id=f"junk{i}", price_amount=5))
            db.session.add(ListingAnalysis(listing_id=f"junk{i}", kind="fixer"))
        db.session.add(ListingPhoto(listing_id="keep0", idx=0, local_path="listing_photos/keep0-0.jpg"))
        db.session.commit()

    def test_deletes_the_unmatched_in_batches_and_nothing_else(self):
        gone = []
        with mock.patch.object(maintenance, "PURGE_BATCH", 3), \
                mock.patch("facebook_scraper.scrapers.images.delete_images", side_effect=lambda p: gone.extend(p) or len(p)):
            stats = maintenance.purge_unmatched()
        self.assertEqual((stats["deleted"], stats["images"]), (7, 14))
        self.assertEqual(len(gone), 14)
        self.assertEqual({r.fb_id for r in Listing.query}, {f"keep{i}" for i in range(10)} | {"ask"})
        self.assertEqual([p.listing_id for p in ListingPhoto.query], ["keep0"])
        self.assertEqual((PriceHistory.query.count(), ListingAnalysis.query.count()), (0, 0))

    def test_refuses_to_delete_nearly_everything(self):
        Listing.query.filter(Listing.fb_id.like("keep%")).update({"car_model_id": None}, synchronize_session=False)
        db.session.commit()
        with self.assertRaisesRegex(RuntimeError, "Refusing"):
            maintenance.purge_unmatched()
        self.assertEqual(Listing.query.count(), 18)
        with mock.patch("facebook_scraper.scrapers.images.delete_images", return_value=0):
            self.assertEqual(maintenance.purge_unmatched_anyway()["deleted"], 17)

    def test_the_button_starts_the_job_and_refresh_cannot(self):
        with mock.patch("facebook_scraper.routes.start_refresh", return_value=True) as start:
            c = self.app.test_client()
            c.post("/facebook/listings/purge-unmatched")
            start.assert_called_once_with("purge")
            start.reset_mock()
            for job in ("purge", "purge-anyway", "report-fixers", "nope"):
                self.assertEqual(c.post("/facebook/refresh", data={"job": job}).status_code, 400)
            start.assert_not_called()
            c.post("/facebook/refresh")
            start.assert_called_once_with("all")
        self.assertEqual(Listing.query.count(), 18)                 # the request itself deletes nothing


if __name__ == "__main__":
    unittest.main()
