"""Statutory write-offs: kept out of categories unless the category opts in.

No network. Run from apps/ with

    python -m unittest discover -s facebook_scraper/tests -t .
"""
import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))          # apps/

from flask import Flask

from facebook_scraper.analysis import mx5_parts
from facebook_scraper.db_instance import BIND_KEY, db
from facebook_scraper.matcher import is_statutory_write_off, run_matching
from facebook_scraper.models import (CategoryTerm, Listing, SearchCategory, SearchLocation,
                                     ensure_schema, utcnow)
from facebook_scraper.tests.test_fixer_categories import make_app


def thing(title="", description="", wovr=None):
    return SimpleNamespace(title=title, description=description, wovr=wovr)


class Detection(unittest.TestCase):
    def test_statutory_write_offs(self):
        for kw in (dict(wovr="Statutory Write-Off"), dict(wovr="Statutory write off"),
                   dict(wovr="Stat WOVR"), dict(title="2004 Camry statutory write off"),
                   dict(description="It is a stat write off, sold for parts"),
                   dict(description="Stat. W/O, no rego"), dict(title="Statutory writeoff car"),
                   dict(description="STATUTORY WRITE-OFF")):
            self.assertTrue(is_statutory_write_off(thing(**kw)), kw)

    def test_things_that_are_not(self):
        for kw in (dict(wovr="Repairable write-off"), dict(wovr="WOVR"), dict(wovr=None),
                   dict(title="2004 Camry", description="Written off, repairable, WOVR inspected"),
                   dict(description="not a statutory write off, clean title"),
                   dict(description="No stat write off history"),
                   dict(description="Never been a statutory write-off"),
                   dict(description="Static suspension, statistic"), dict(title="")):
            self.assertFalse(is_statutory_write_off(thing(**kw)), kw)


class Admission(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = make_app(self.tmp)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def category(self, name, allow=False):
        cat = SearchCategory(name=name, allow_statutory_wo=allow, exclude_parts=False)
        db.session.add(cat)
        db.session.flush()
        db.session.add(CategoryTerm(category_id=cat.id, term="does not start", search=False))
        db.session.commit()
        return cat

    def add(self, fb_id, **kw):
        row = Listing(fb_id=fb_id, title="2003 Mazda MX-5 does not start", is_active=True,
                      first_seen_at=utcnow(), last_seen_at=utcnow(), **kw)
        db.session.add(row)
        db.session.commit()

    def members(self, cat):
        return sorted(l.fb_id for l in db.session.get(SearchCategory, cat.id).listings)

    def test_default_vetoes_and_the_flag_lets_them_in(self):
        strict = self.category("Fixer Cars")
        parts = self.category("MX-5 Parts", allow=True)
        self.add("repairable", wovr="Repairable write-off", source="pickles")
        self.add("statutory", wovr="Statutory write-off", source="pickles")
        self.add("said-in-text", description="Statutory write off, sold as is")
        self.add("denied-in-text", description="not a statutory write off")
        self.add("plain")
        run_matching()
        self.assertEqual(self.members(strict),
                         ["denied-in-text", "plain", "repairable"])
        self.assertEqual(self.members(parts),
                         ["denied-in-text", "plain", "repairable", "said-in-text", "statutory"])

    def test_default_is_false(self):
        cat = SearchCategory(name="X")
        db.session.add(cat)
        db.session.commit()
        self.assertFalse(cat.allow_statutory_wo)

    def test_the_settings_form_edits_it(self):
        cat = self.category("Fixer Cars")
        self.client.post(f"/facebook/categories/{cat.id}/update",
                         data={"name": "Fixer Cars", "enabled": "on", "exclude_parts": "on",
                               "allow_statutory_wo": "on"})
        self.assertTrue(db.session.get(SearchCategory, cat.id).allow_statutory_wo)
        page = self.client.get("/facebook/categories").get_data(as_text=True)
        self.assertIn("allow statutory write-offs", page)
        self.client.post(f"/facebook/categories/{cat.id}/update",
                         data={"name": "Fixer Cars", "enabled": "on"})
        self.assertFalse(db.session.get(SearchCategory, cat.id).allow_statutory_wo)

    def test_setup_mx5_allows_them_new_and_existing(self):
        db.session.add(SearchLocation(name="Brisbane", latitude=-27.47, longitude=153.03))
        db.session.commit()
        self.assertTrue(mx5_parts.setup_category()["created"])
        cat = SearchCategory.query.filter_by(name="MX-5 Parts").one()
        self.assertTrue(cat.allow_statutory_wo)
        cat.allow_statutory_wo = False           # an older row, from before the column
        db.session.commit()
        out = mx5_parts.setup_category()
        self.assertEqual((out["created"], out["allow_statutory_wo_set"]), (False, True))
        self.assertTrue(db.session.get(SearchCategory, cat.id).allow_statutory_wo)
        self.assertFalse(mx5_parts.setup_category()["allow_statutory_wo_set"])


class Migration(unittest.TestCase):
    """ensure_schema runs on the default engine, so this app has ONE database
    (as the standalone app does) rather than make_app's separate bind."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        uri = "sqlite:///" + os.path.join(self.tmp, "one.db").replace(os.sep, "/")
        self.app = Flask("migration_test")
        self.app.config.update(SQLALCHEMY_DATABASE_URI=uri, SQLALCHEMY_BINDS={BIND_KEY: uri},
                               SQLALCHEMY_TRACK_MODIFICATIONS=False)
        db.init_app(self.app)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        for engine in db.engines.values():
            engine.dispose()
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_adds_the_column_and_flags_only_the_mx5_row_once(self):
        db.session.add_all([SearchCategory(name="MX-5 Parts"), SearchCategory(name="Fixer Cars")])
        db.session.commit()
        # The table as an old database has it: no such column.
        db.session.execute(db.text("ALTER TABLE search_category DROP COLUMN allow_statutory_wo"))
        db.session.commit()
        self.assertIn("search_category.allow_statutory_wo", ensure_schema())
        flags = {c.name: c.allow_statutory_wo for c in SearchCategory.query.all()}
        self.assertEqual(flags, {"MX-5 Parts": True, "Fixer Cars": False})
        # Later the owner turns it off in the UI; another migration run leaves it.
        SearchCategory.query.filter_by(name="MX-5 Parts").one().allow_statutory_wo = False
        db.session.commit()
        self.assertEqual(ensure_schema(), [])
        self.assertFalse(SearchCategory.query.filter_by(name="MX-5 Parts").one().allow_statutory_wo)


if __name__ == "__main__":
    unittest.main()
