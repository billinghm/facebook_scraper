"""On/off switches for the emailed reports, set from the Reports page (or
``tasks.py reports``). Kept in ``instance/report_toggles.json`` rather than the
systemd units, so turning a report off needs no deploy, no sudo and no restart:
the next scheduled run reads the file.

* ``fixers`` – the fixer report's recheck, Claude analysis and fixer cars. While
  off, its job still sends the Skyline/MX-5 auction watch list (no Claude
  usage) as long as the MX-5 or R33 switch is on.
* ``mx5``    – the MX-5 parts analysis and its part of the morning email.
* ``watchlist`` – the email about cars on the watchlist (watchlist.py), after each scan.
* ``r33``    – the R33 Skyline ratings and their part of the morning email.

The MX-5 and R33 switches share one job (report-mx5); with both off the job is
skipped. A missing or unreadable file means everything is on.
"""
from __future__ import annotations

import json
import os

from .logging_setup import logger

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "instance",
                    "report_toggles.json")

REPORTS = {
    "fixers": "Fixer report: Brisbane cars to fix up and flip, plus auction lots "
              "(4 times a day)",
    "mx5": "MX-5 parts: parts listings for your NB, in the 07:00 email",
    "r33": "R33 Skylines: rated for buying, in the 07:00 email",
    "watchlist": "Watchlist: price drops, auctions about to end and cars gone, after each scan",
}
# Which switches a scheduled job needs: the job is skipped when all are off.
JOBS = {"report-fixers": ("fixers", "mx5", "r33"), "report-mx5": ("mx5", "r33")}


def _load() -> dict:
    try:
        with open(PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.warning("Couldn't read %s; treating every report as on", PATH, exc_info=True)
        return {}


def enabled(name: str) -> bool:
    return _load().get(name, True) is not False


def states() -> dict[str, bool]:
    data = _load()
    return {name: data.get(name, True) is not False for name in REPORTS}


def set_enabled(name: str, on: bool) -> None:
    if name not in REPORTS:
        raise ValueError(f"Unknown report '{name}'. Valid: {', '.join(REPORTS)}")
    data = _load()
    data[name] = bool(on)
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, PATH)
    logger.info("Report '%s' turned %s", name, "on" if on else "off")


def job_enabled(job_name: str) -> bool:
    """False only for a report job whose every switch is off."""
    names = JOBS.get(job_name)
    return names is None or any(enabled(n) for n in names)
