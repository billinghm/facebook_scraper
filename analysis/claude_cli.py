"""Judge a listing by driving the Claude Code CLI in headless mode.

Deliberately the CLI, not the Anthropic API or SDK: the owner's subscription
covers CLI usage, whereas API calls are billed per token. Everything here is a
thin, defensive wrapper around one subprocess call::

    claude -p "<prompt>" --model <model> --allowedTools Read \
           --output-format json --json-schema '<schema>' ...

stdout is a single JSON envelope. The schema-validated answer is in its
``structured_output`` key; ``is_error``, ``subtype``, ``total_cost_usd``,
``duration_ms``, ``num_turns`` and ``session_id`` ride alongside.

The model "sees" photos by calling its Read tool on image files, so callers pass
ABSOLUTE image paths and the prompt tells it to Read each one. One call carries
all of a listing's photos, never one call per photo, since every call spends
the owner's weekly usage.

:func:`analyse` never raises. A failed analysis comes back as ``ok=False`` with
the reason, because the caller's job is to record it and move on to the next
listing, not to die halfway through a batch.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Any

from ..logging_setup import logger
from ..scrapers.images import PHOTO_DIR

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_TIMEOUT = 420

# The headless session must not inherit THIS repo's context: no .claude/ config,
# no CLAUDE.md, no developer memory. Running it from a dedicated empty directory
# is what achieves that: the CLI discovers project settings by walking up from
# its working directory, and this one sits under instance/, which is gitignored.
_INSTANCE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "instance")
WORKDIR = os.path.join(_INSTANCE, "analysis_workdir")

# Credentials that would silently move the call from the subscription onto
# per-token API billing. The CLI prefers an API key over its OAuth login when
# one is in the environment, so a key exported for some other tool would turn
# every analysis into a charge. Stripped from the child's environment.
_BILLING_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

# Flags that shrink what the headless session loads or may do, all taken from
# `claude --help` (2.1.x). Deliberately NOT --bare: it reads no OAuth login,
# only ANTHROPIC_API_KEY, which is the opposite of the requirement.
#
#   --safe-mode            disables CLAUDE.md, skills, plugins, hooks, MCP
#                          servers, custom commands/agents; auth is unaffected
#   --strict-mcp-config    with no --mcp-config given, loads NO MCP servers
#   --disable-slash-commands  no skills or commands
#   --setting-sources ""   load no user/project/local settings files
#   --tools Read           the only built-in tool that exists at all
#                          (--allowedTools only pre-approves, it doesn't remove)
#   --permission-prompts none  anything that would prompt is denied, so a
#                          headless run can never hang waiting for an answer
#   --no-session-persistence   leave no transcript behind
_MINIMAL_CONTEXT_FLAGS = [
    "--safe-mode",
    "--strict-mcp-config",
    "--disable-slash-commands",
    "--setting-sources", "",
    "--tools", "Read",
    "--permission-prompts", "none",
    "--no-session-persistence",
]


# -- Failure classification ----------------------------------------------------
# Why a call failed decides what the caller does. A usage limit, a logged-out
# CLI or an overloaded API is NOT the listing's fault: every other call in the
# run will fail the same way, so the reports stop, leave the listing's retry
# count alone, and pause (see claude_pause.py). A timeout or anything else is
# charged to the listing as before.
USAGE_LIMIT, AUTH, OVERLOADED, TIMEOUT, OTHER = (
    "usage_limit", "auth", "overloaded", "timeout", "other")
# Kinds that are about the account or the service, not the listing.
PAUSING_KINDS = (USAGE_LIMIT, AUTH, OVERLOADED)

# First kind with a matching pattern wins, so order matters: a limit message
# can mention "authentication" or "rate limit" in passing, never the reverse.
# All matched case-insensitively against the envelope's result/error text, the
# subtype, and stderr. The CLI's real wording has changed between versions and
# could not be confirmed without spending usage, hence the generous net.
_KIND_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    (USAGE_LIMIT, (
        r"usage limit",                  # "Claude AI usage limit reached|<epoch>"
        r"limit reached",
        # The real message (CLI 2.1.x, error type rate_limit, HTTP 429):
        #   "You've hit your 5-hour limit \u00b7 resets 4:50pm (Australia/Brisbane)"
        # with "weekly" in place of "5-hour" for the weekly cap.
        r"hit your (?:[\w-]+ )?limit",
        r"rate[ _-]?limit",              # rate_limit_error, "rate limit exceeded"
        r"\bquota\b",
        r"\bresets?\s+(?:at\s+)?(?:in\s+)?\d",   # "resets 3pm", "reset at 15:00"
        r"\b429\b",                      # HTTP Too Many Requests
    )),
    (AUTH, (
        r"not logged in",
        r"please run\s+/login",
        r"invalid api key",
        r"authentication",               # authentication_error, "failed to authenticate"
        r"\boauth\b",                    # "OAuth token has expired"
        r"\b401\b",
        r"\b403\b",                      # forbidden / token revoked
        r"token (?:has )?expired",
    )),
    (OVERLOADED, (
        r"overloaded",                   # overloaded_error
        r"\b529\b",                      # Anthropic's "overloaded" status
        r"\b50[023]\b",                  # 500 / 502 / 503 API errors
        r"internal server error",
        r"service unavailable",
        r"bad gateway",
    )),
    (TIMEOUT, (
        r"timed out",
        r"\btimeout\b",
    )),
]
_COMPILED = [(kind, [re.compile(p, re.I) for p in pats]) for kind, pats in _KIND_PATTERNS]

# Reset times: the legacy "Claude AI usage limit reached|1760000000" epoch, and
# the newer "resets 3pm (Australia/Brisbane)" / "reset at 15:00" prose, with an
# optional "Dec 5," date in front of the time.
_EPOCH_RE = re.compile(r"limit reached\s*\|\s*(\d{9,13})\b", re.I)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_RESET_RE = re.compile(
    r"\bresets?\s+(?:at\s+)?"
    r"(?:(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?:at\s+)?)?"
    r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)?"
    r"(?:\s*\((?P<tz>[A-Za-z_/+\-0-9]+)\))?", re.I)
# Brisbane has no daylight saving, so a fixed offset is exact, and it is the
# fallback when the tz database is absent (Windows without tzdata).
_BRISBANE = timezone(timedelta(hours=10), "Australia/Brisbane")


def _zone(name: str | None):
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:
            pass
    return _BRISBANE


def parse_reset_time(text: str | None, now: datetime | None = None) -> datetime | None:
    """Best-effort reset moment from a limit message, as naive UTC, else None.

    ``now`` (naive UTC) is injectable for tests. A bare time of day means the
    next such time in the zone the text names, Australia/Brisbane when none.
    """
    text = text or ""
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    match = _EPOCH_RE.search(text)
    if match:
        epoch = int(match.group(1))
        if epoch > 10 ** 11:                         # milliseconds
            epoch //= 1000
        try:
            return datetime.fromtimestamp(epoch, timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    match = _RESET_RE.search(text)
    if not match:
        return None
    hour = int(match["h"])
    minute = int(match["m"] or 0)
    ap = (match["ap"] or "").lower()
    if ap == "pm" and hour < 12:
        hour += 12
    elif ap == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59 or (not ap and not match["m"]):
        return None                                  # "resets 5" is not a time
    zone = _zone(match["tz"])
    local_now = now.replace(tzinfo=timezone.utc).astimezone(zone)
    try:
        if match["mon"]:
            month = _MONTHS.index(match["mon"].lower()[:3]) + 1
            when = local_now.replace(month=month, day=int(match["day"]), hour=hour,
                                     minute=minute, second=0, microsecond=0)
            if when <= local_now:
                when = when.replace(year=when.year + 1)
        else:
            when = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if when <= local_now:
                when += timedelta(days=1)
    except ValueError:
        return None
    return when.astimezone(timezone.utc).replace(tzinfo=None)


def classify_error(*texts: str | None, now: datetime | None = None) -> tuple[str, datetime | None]:
    """``(kind, reset_at)`` for a failure described by any of these texts
    (envelope result, subtype, stderr, a stored error string). Unknown is
    ``("other", None)``; ``reset_at`` is only ever set for a usage limit."""
    blob = "\n".join(t for t in texts if t)
    for kind, patterns in _COMPILED:
        if any(p.search(blob) for p in patterns):
            return kind, (parse_reset_time(blob, now) if kind == USAGE_LIMIT else None)
    return OTHER, None


def claude_binary() -> str | None:
    """The CLI to run: ``CLAUDE_BIN`` if set, else whatever is on PATH."""
    return os.environ.get("CLAUDE_BIN") or shutil.which("claude")


def analysis_model() -> str:
    return os.environ.get("CLAUDE_ANALYSIS_MODEL") or DEFAULT_MODEL


def build_command(binary: str, prompt: str, schema: dict, model: str,
                  add_dirs: list[str]) -> list[str]:
    """The argv for one analysis. Split out so it can be inspected and tested
    without running anything. Never includes --dangerously-skip-permissions,
    and never grants a tool beyond Read."""
    cmd = [binary, "-p", prompt, "--model", model,
           "--allowedTools", "Read",
           "--output-format", "json",
           "--json-schema", json.dumps(schema, separators=(",", ":"))]
    for directory in add_dirs:
        cmd += ["--add-dir", directory]
    cmd += _MINIMAL_CONTEXT_FLAGS
    return cmd


def parse_envelope(stdout: str) -> dict:
    """Decode the CLI's JSON envelope, tolerating noise around it.

    Returns the :func:`analyse` result shape. A warning line printed before the
    JSON must not turn a good analysis into a failure, so if the whole of stdout
    isn't JSON the last line that is a JSON object is used.
    """
    result: dict[str, Any] = {"ok": False, "data": None, "error": None,
                              "cost_usd": None, "duration_ms": None,
                              "raw_session_id": None, "error_kind": None,
                              "reset_at": None}
    text = (stdout or "").strip()
    envelope = None
    try:
        envelope = json.loads(text)
    except ValueError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    envelope = json.loads(line)
                    break
                except ValueError:
                    continue
    if isinstance(envelope, list):          # stream-style: take the result event
        envelope = next((e for e in reversed(envelope)
                         if isinstance(e, dict) and e.get("type") == "result"), None)
    if not isinstance(envelope, dict):
        result["error"] = f"CLI output was not a JSON envelope: {text[:300]!r}"
        # Some failures print plain text instead (e.g. "Claude AI usage limit
        # reached|<epoch>"), so classify the raw output too.
        result["error_kind"], result["reset_at"] = classify_error(text)
        return result

    result["cost_usd"] = envelope.get("total_cost_usd")
    result["duration_ms"] = envelope.get("duration_ms")
    result["raw_session_id"] = envelope.get("session_id")

    subtype = envelope.get("subtype")
    if envelope.get("is_error") or (subtype and subtype != "success"):
        detail = envelope.get("result") or envelope.get("error") or ""
        result["error"] = f"CLI reported failure (subtype={subtype}): {str(detail)[:400]}"
        # Classify from every field that may carry the reason, including an
        # HTTP status if the envelope exposes one.
        hints = [str(detail), str(subtype or ""), str(envelope.get("api_error_status") or ""),
                 str(envelope.get("error_status") or ""), str(envelope.get("status") or "")]
        result["error_kind"], result["reset_at"] = classify_error(*hints)
        return result

    data = envelope.get("structured_output")
    if not isinstance(data, dict) or not data:
        result["error"] = ("CLI succeeded but returned no structured_output "
                           f"(result text: {str(envelope.get('result'))[:200]!r})")
        result["error_kind"] = OTHER
        return result

    result["ok"] = True
    result["data"] = data
    return result


def analyse(prompt: str, image_paths: list[str], schema: dict, *,
            model: str | None = None, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """Run one analysis. Returns ``{ok, data, error, error_kind, reset_at,
    cost_usd, duration_ms, raw_session_id}`` and never raises. ``error_kind`` is
    None on success, else one of usage_limit/auth/overloaded/timeout/other.

    ``image_paths`` must be absolute: the prompt is extended to tell the model
    to Read each one, and their directories are granted via ``--add-dir`` (the
    session runs from an empty working directory, so it has no other access).
    """
    failed = {"ok": False, "data": None, "error": None, "cost_usd": None,
              "duration_ms": None, "raw_session_id": None, "error_kind": OTHER,
              "reset_at": None}

    binary = claude_binary()
    if not binary:
        return {**failed, "error": "claude CLI not found (set CLAUDE_BIN or put it on PATH)"}

    images = [os.path.abspath(p) for p in image_paths or []]
    missing = [p for p in images if not os.path.isfile(p)]
    if missing:
        return {**failed, "error": f"image file(s) missing: {missing[:3]}"}

    if images:
        listing = "\n".join(f"{n}. {p}" for n, p in enumerate(images, 1))
        prompt = (f"{prompt}\n\nPhotos: use the Read tool on EACH of these absolute "
                  f"paths to view them, and base your judgement on what you see:\n{listing}")

    add_dirs = sorted({os.path.dirname(p) for p in images} or {PHOTO_DIR})
    try:
        os.makedirs(WORKDIR, exist_ok=True)
    except OSError as exc:
        return {**failed, "error": f"couldn't create the analysis workdir: {exc}"}

    used_model = model or analysis_model()
    cmd = build_command(binary, prompt, schema, used_model, add_dirs)
    env = {k: v for k, v in os.environ.items() if k not in _BILLING_ENV}

    logger.info("claude analysis: %d photo(s), model %s", len(images), used_model)
    try:
        proc = subprocess.run(cmd, cwd=WORKDIR, env=env, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {**failed, "error": f"claude CLI timed out after {timeout}s",
                "error_kind": TIMEOUT}
    except Exception as exc:        # never raise: the caller records and moves on
        return {**failed, "error": f"couldn't run the claude CLI: {exc}"}

    result = parse_envelope(proc.stdout)
    if not result["ok"] and proc.returncode != 0:
        stderr = (proc.stderr or "").strip()[:300]
        result["error"] = (f"{result['error']} (exit {proc.returncode}; stderr: {stderr})"
                           if result["error"] else f"claude CLI exited {proc.returncode}: {stderr}")
        # An unclassified failure may still be explained by stderr (no JSON at all).
        if result["error_kind"] in (None, OTHER):
            kind, reset_at = classify_error(proc.stderr, result["error"])
            if kind != OTHER:
                result["error_kind"], result["reset_at"] = kind, reset_at
    if not result["ok"] and not result["error_kind"]:
        result["error_kind"] = OTHER
    return result
