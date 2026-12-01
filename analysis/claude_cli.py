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
import shutil
import subprocess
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
                              "raw_session_id": None}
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
        return result

    result["cost_usd"] = envelope.get("total_cost_usd")
    result["duration_ms"] = envelope.get("duration_ms")
    result["raw_session_id"] = envelope.get("session_id")

    subtype = envelope.get("subtype")
    if envelope.get("is_error") or (subtype and subtype != "success"):
        detail = envelope.get("result") or envelope.get("error") or ""
        result["error"] = f"CLI reported failure (subtype={subtype}): {str(detail)[:400]}"
        return result

    data = envelope.get("structured_output")
    if not isinstance(data, dict) or not data:
        result["error"] = ("CLI succeeded but returned no structured_output "
                           f"(result text: {str(envelope.get('result'))[:200]!r})")
        return result

    result["ok"] = True
    result["data"] = data
    return result


def analyse(prompt: str, image_paths: list[str], schema: dict, *,
            model: str | None = None, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """Run one analysis. Returns ``{ok, data, error, cost_usd, duration_ms,
    raw_session_id}`` and never raises.

    ``image_paths`` must be absolute: the prompt is extended to tell the model
    to Read each one, and their directories are granted via ``--add-dir`` (the
    session runs from an empty working directory, so it has no other access).
    """
    failed = {"ok": False, "data": None, "error": None, "cost_usd": None,
              "duration_ms": None, "raw_session_id": None}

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
        return {**failed, "error": f"claude CLI timed out after {timeout}s"}
    except Exception as exc:        # never raise: the caller records and moves on
        return {**failed, "error": f"couldn't run the claude CLI: {exc}"}

    result = parse_envelope(proc.stdout)
    if not result["ok"] and proc.returncode != 0:
        stderr = (proc.stderr or "").strip()[:300]
        result["error"] = (f"{result['error']} (exit {proc.returncode}; stderr: {stderr})"
                           if result["error"] else f"claude CLI exited {proc.returncode}: {stderr}")
    return result
