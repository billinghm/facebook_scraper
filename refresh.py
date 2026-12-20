"""Dashboard refresh trigger.

Launches a job OUT OF PROCESS (a detached ``tasks.py`` run) so scraping never
ties up a gunicorn/gevent worker, and so a manual run shares the exact same code
path, lock and status file as the systemd timers. The HTTP endpoint returns
immediately; the page polls ``/refresh/status``.

Concurrency is handled entirely in runner.py: the manual marker coalesces
duplicate clicks (and the 4 gunicorn workers), and the file lock serialises a
manual run against any scheduled run.
"""
import os
import subprocess
import sys

from .logging_setup import logger
from .runner import JOBS, clear_manual_marker, create_manual_marker, note_manual_pid, read_status

# tasks.py lives next to this file. Manual runs use sys.executable — the same
# (shared) venv running the portal, which carries every scrape dependency.
_TASKS_PY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tasks.py")


def get_status() -> dict:
    """Status for the dashboard poller: {running, result, ...}."""
    return read_status()


def _spawn(cmd, env) -> subprocess.Popen:
    """Start a fully detached background process that outlives this request."""
    kwargs = dict(
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,   # steps log to logs/app.log via logging_setup
        stderr=subprocess.DEVNULL,
        env=env,
    )
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        )
    else:
        kwargs["start_new_session"] = True   # detach from the worker's session
        kwargs["close_fds"] = True
    return subprocess.Popen(cmd, **kwargs)


def start_refresh(job: str = "all") -> bool:
    """Kick off a job as a detached process.

    Returns False (coalesced) if a manual run is already pending or in progress.
    The marker claim is atomic across the gunicorn workers and repeated clicks.
    """
    if job not in JOBS:
        logger.error("Refusing to start unknown job %r", job)
        return False

    if not create_manual_marker():
        logger.info("Refresh requested but one is already pending/running — coalescing")
        return False

    # Manual refresh = incremental sweep. Deliberate backfills stay a CLI action
    # via `tasks.py all` with FB_LOOKBACK_PAGES set in the environment.
    env = os.environ.copy()
    env["FB_LOOKBACK_PAGES"] = "0"

    try:
        note_manual_pid(_spawn([sys.executable, _TASKS_PY, job, "--manual"], env).pid)
        logger.info("Launched manual '%s' subprocess (%s)", job, _TASKS_PY)
        return True
    except Exception:
        logger.exception("Failed to launch manual refresh subprocess")
        clear_manual_marker()   # don't leave the button wedged if spawn failed
        return False
