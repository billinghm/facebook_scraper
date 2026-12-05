"""Test package. Alert bookkeeping (alerts.py) and the Claude pause file are
redirected to a throwaway directory so no test ever writes the real
``instance/alerts.json`` or ``instance/claude_pause.json``."""
import atexit
import shutil
import tempfile

from facebook_scraper import alerts as _alerts
from facebook_scraper.analysis import claude_pause as _pause

_DIR = tempfile.mkdtemp(prefix="fb_alerts_")
atexit.register(shutil.rmtree, _DIR, True)
_alerts.ALERTS_PATH = f"{_DIR}/alerts.json"
_alerts.STATE_PATH = f"{_DIR}/alert_state.json"
_alerts.LOCK_PATH = f"{_DIR}/alerts.lock"
_pause.PAUSE_PATH = f"{_DIR}/claude_pause.json"

from facebook_scraper.scrapers import search as _search
_search.BUDGET_PATH = f"{_DIR}/search_budget.json"

from facebook_scraper import report_toggles as _toggles
_toggles.PATH = f"{_DIR}/report_toggles.json"

# No test fetches a real item page before "emailing"; the tests of that check
# turn it back on with their own stub.
import os as _os
_os.environ.setdefault("FB_CONFIRM_MAX_AGE_HOURS", "0")
