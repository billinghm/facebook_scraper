"""Logged-out-only mode (login_mode.py): with it on, nothing uses the Facebook
login. No network: every Facebook-facing call is replaced."""
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from facebook_scraper import login_mode
from facebook_scraper.scrapers import bootstrap, detail, gql_client, search


class LoginModeTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, True))
        p = mock.patch.object(login_mode, "FLAG_PATH", os.path.join(d, "instance", "logged_out_only"))
        p.start()
        self.addCleanup(p.stop)
        e = mock.patch.dict(os.environ, {"FB_LOGGED_OUT_ONLY": ""})
        e.start()
        self.addCleanup(e.stop)

    def test_switch(self):
        self.assertFalse(login_mode.logged_out_only())
        login_mode.set_logged_out_only(True)
        self.assertTrue(login_mode.logged_out_only())
        login_mode.set_logged_out_only(False)
        login_mode.set_logged_out_only(False)                         # idempotent
        self.assertFalse(login_mode.logged_out_only())
        with mock.patch.dict(os.environ, {"FB_LOGGED_OUT_ONLY": "1"}):
            self.assertTrue(login_mode.logged_out_only())

    def test_detail_pages_drop_the_cookies(self):
        with mock.patch.object(detail, "load_gql_session", return_value={"cookies": {"xs": "secret"}}):
            self.assertEqual(detail._cookies(), {})                  # logged out by default
            with mock.patch.dict(os.environ, {"FB_DETAIL_LOGGED_IN": "1"}):
                self.assertEqual(detail._cookies(), {"xs": "secret"})
                login_mode.set_logged_out_only(True)
                self.assertEqual(detail._cookies(), {})

    def test_no_logged_in_search_or_capture(self):
        login_mode.set_logged_out_only(True)
        with mock.patch.object(gql_client, "load_gql_session") as load, \
                mock.patch.object(gql_client, "_post") as post:
            with self.assertRaises(gql_client.GraphQLError):
                gql_client.search(query="toyota", latitude=0, longitude=0, radius_km=10)
        load.assert_not_called()
        post.assert_not_called()
        with self.assertRaises(login_mode.LoggedOutOnly):
            bootstrap.capture()

    def test_scan_term_goes_public_even_when_asked_for_logged_in(self):
        login_mode.set_logged_out_only(True)
        loc = mock.Mock(name="loc")
        with mock.patch.object(search, "_scan_term_public", return_value=(3, 1)) as pub, \
                mock.patch.object(search, "gql_search") as gql:
            self.assertEqual(search._scan_term("toyota", loc, label="t", public=False), (3, 1))
        pub.assert_called_once()
        gql.assert_not_called()


if __name__ == "__main__":
    unittest.main()
