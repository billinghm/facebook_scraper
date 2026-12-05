"""Send an email digest, configured entirely by environment variables.

    SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASSWORD,
    SMTP_STARTTLS (on), MAIL_FROM, MAIL_TO (comma-separated)

When SMTP is NOT configured (no host, sender or recipient) this is a DRY RUN:
the message is written to ``instance/outbox/<timestamp>_<slug>.html`` and
``.txt`` instead, and those paths are returned. That lets a report job run
end to end, and be judged by reading the file, before any credentials exist.
Callers treat a dry-run write as "delivered" for bookkeeping, so switching SMTP
on later starts sending from that moment without re-announcing old matches.

The password is read from the environment at send time and never logged.
"""
from __future__ import annotations

import os
import re
import smtplib
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from ..logging_setup import logger
from ..models import utcnow

_INSTANCE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "instance")
OUTBOX_DIR = os.path.join(_INSTANCE, "outbox")

SMTP_TIMEOUT = 30

# Every environment variable this module reads. The deploy env example must list
# each one (tests/test_server_config.py checks).
ENV_KEYS = ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD",
            "SMTP_STARTTLS", "MAIL_FROM", "MAIL_TO")


def _recipients() -> list[str]:
    return [a.strip() for a in os.environ.get("MAIL_TO", "").split(",") if a.strip()]


def is_configured() -> bool:
    """SMTP is "configured" once there is somewhere to send, someone to send
    as, and someone to send to. Credentials are optional: a local relay may
    need none."""
    return bool(os.environ.get("SMTP_HOST") and os.environ.get("MAIL_FROM")
                and _recipients())


def _starttls() -> bool:
    return os.environ.get("SMTP_STARTTLS", "1").strip().lower() not in ("0", "false", "no", "off")


def _port() -> int:
    try:
        return int(os.environ.get("SMTP_PORT", 587))
    except ValueError:
        return 587


def _slug(subject: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", subject.lower()).strip("-")[:50] or "mail"


def _write_outbox(subject: str, html: str, text: str, images: dict | None = None) -> dict:
    os.makedirs(OUTBOX_DIR, exist_ok=True)
    stem = f"{utcnow().strftime('%Y%m%d-%H%M%S')}_{_slug(subject)}"
    # Two digests with the same subject in the same second must not overwrite
    # each other, so take the first free suffix.
    base, n = stem, 1
    while os.path.exists(os.path.join(OUTBOX_DIR, f"{stem}.html")):
        n += 1
        stem = f"{base}-{n}"
    paths = {}
    # Inline photos become files next to the .html, so the preview shows them.
    for i, (cid, data) in enumerate((images or {}).items()):
        name = f"{stem}_img{i}.jpg"
        with open(os.path.join(OUTBOX_DIR, name), "wb") as fh:
            fh.write(data)
        html = html.replace(f"cid:{cid}", name)
    for ext, body in (("html", html), ("txt", f"Subject: {subject}\n\n{text}")):
        path = os.path.join(OUTBOX_DIR, f"{stem}.{ext}")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        paths[ext] = path
    logger.info("SMTP not configured: wrote dry-run email to %s", paths["html"])
    return {"sent": False, "dry_run": True, "paths": paths, "error": None}


def send(subject: str, html: str, text: str, images: dict | None = None) -> dict:
    """Send one multipart (text + HTML) email, or dry-run it to the outbox.

    Returns ``{"sent": bool, "dry_run": bool, "paths": {...}, "error": str|None}``.
    ``sent`` is True only for a real SMTP delivery; a dry run is
    ``dry_run=True, sent=False``. A real failure returns ``error`` rather than
    raising, so the caller leaves its notified flags unset and retries next run.
    ``images`` ({cid: JPEG bytes}) are attached inline for ``<img src="cid:...">``.
    """
    if not is_configured():
        return _write_outbox(subject, html, text, images)

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ["MAIL_FROM"]
    msg["To"] = ", ".join(_recipients())
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    if images:
        html_part = msg.get_payload()[-1]
        for cid, data in images.items():
            html_part.add_related(data, maintype="image", subtype="jpeg", cid=f"<{cid}>")

    host, port = os.environ["SMTP_HOST"], _port()
    user, password = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    try:
        # Port 465 is implicit TLS; everything else starts plain and upgrades.
        smtp_cls = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
        with smtp_cls(host, port, timeout=SMTP_TIMEOUT) as smtp:
            if port != 465 and _starttls():
                smtp.starttls()
            if user and password:
                smtp.login(user, password)
            smtp.send_message(msg)
    except Exception as exc:
        # str(exc) from smtplib can echo the server's reply but never the
        # password we sent; still, log only the exception type and message.
        logger.error("Sending email via %s:%s failed: %s", host, port, exc)
        return {"sent": False, "dry_run": False, "paths": {}, "error": str(exc)}

    logger.info("Sent %r to %d recipient(s) via %s", subject, len(_recipients()), host)
    return {"sent": True, "dry_run": False, "paths": {}, "error": None}
