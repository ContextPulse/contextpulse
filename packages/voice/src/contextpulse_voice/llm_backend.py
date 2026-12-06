# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""One call to a language model, by whichever route is available, that says whether it ran.

Two routes:

- ``claude-cli``: the local Claude Code CLI (``claude -p``), signed in to the
  user's own Claude plan. No API key and no per-call charge. The child process
  gets no ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN, because the CLI prefers an
  API key in its environment over the signed-in plan and would bill it. It runs
  from an empty temporary folder with project-only settings, no tools and no
  MCP servers, so the user's hooks, CLAUDE.md files and MCP servers never see
  the dictation and nothing from the working folder leaks into the answer.
- ``api``: the Anthropic API with the configured key.

``auto`` uses the CLI when it is installed, otherwise the API when a key is set.

Every failure returns ``LLMResult(ok=False, error=...)`` rather than raising or
handing back the input, so a caller can always tell whether the model ran.
That is the defect this module exists to avoid: ``clean_with_llm`` returns its
input unchanged on four different failures, and its caller recorded
``cleanup_applied: True`` on all of them.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

BACKENDS = ("auto", "claude-cli", "api")

# The CLI prefers either of these over the signed-in plan.
_STRIPPED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

# Model aliases for the API route; the CLI accepts the alias itself.
_API_MODELS = {"haiku": "claude-haiku-4-5-20251001"}

Runner = Callable[..., subprocess.CompletedProcess]

_MAX_ARGV_CHARS = 24_000

# The CLI's own failure messages. Some arrive as an ordinary result with
# is_error false and exit 0 (seen for "Credit balance is too low"), and a
# caller that trusted them would paste the error over the user's dictation.
# Anchored at the start, so a dictation that merely mentions a credit balance
# is still a cleanup.
_CLI_ERROR_TEXT = re.compile(
    r"^\s*(credit balance is too low|invalid api key|not logged in|please run /login"
    r"|api error:|oauth token has expired|claude ai usage limit reached"
    r"|your organization does not have access)",
    re.IGNORECASE,
)

# After a timeout the process tree is killed, then given this long to exit.
_KILL_GRACE_S = 5.0


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill ``proc`` and everything it started. Never raises."""
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=_KILL_GRACE_S)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        logger.debug("Process-tree kill failed; killing the parent only", exc_info=True)
    try:
        proc.kill()
    except OSError:
        pass  # already gone


def run_bounded(
    cmd: list[str],
    *,
    timeout: float,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
    stdin: int | None = subprocess.DEVNULL,
    encoding: str = "utf-8",
    errors: str = "replace",
    input_text: str | None = None,
    **_ignored: object,
) -> subprocess.CompletedProcess:
    """``subprocess.run(capture_output=True, text=True)`` whose timeout actually holds.

    On Windows, ``subprocess.run`` kills only the direct child on timeout and
    then waits, with no bound, for its pipes to close. A grandchild holding
    them keeps that wait going (measured: a 1 s timeout returned after 25 s).
    Output goes to temporary files instead of pipes, so nothing waits on EOF,
    and on timeout the whole process tree is killed. Raises TimeoutExpired.

    ``input_text``, when given, is written to a temporary file that becomes the
    child's stdin (encoded with ``encoding``), so a large prompt needs no pipe
    and no writer thread either. It overrides ``stdin``.
    """
    with (
        tempfile.TemporaryFile() as out,
        tempfile.TemporaryFile() as err,
        tempfile.TemporaryFile() as inp,
    ):
        if input_text is not None:
            inp.write(input_text.encode(encoding, errors))
            inp.seek(0)
            stdin = inp.fileno()
        extra: dict[str, object] = {}
        if sys.platform != "win32":
            extra["start_new_session"] = True  # own process group, for killpg
        proc = subprocess.Popen(cmd, stdin=stdin, stdout=out, stderr=err, env=env, cwd=cwd,
                                **extra)
        try:
            returncode = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            try:
                proc.wait(timeout=_KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                logger.warning("claude-cli did not exit after kill (pid %s)", proc.pid)
            raise subprocess.TimeoutExpired(cmd, timeout) from None
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(
            cmd, returncode,
            out.read().decode(encoding, errors), err.read().decode(encoding, errors),
        )


@dataclass(frozen=True)
class LLMResult:
    ok: bool
    text: str
    backend: str
    error: str = ""
    model: str = ""
    duration_s: float = 0.0


def find_claude() -> str | None:
    """Full path of the Claude Code CLI, or None.

    shutil.which honours PATHEXT, so on Windows this can be the npm shim
    (``claude.cmd``) as well as the native ``claude.exe``. Each caller decides
    whether a shim is acceptable: run_claude_cli refuses one (its prompt is in
    argv); the fact consolidator accepts one (its prompt is on stdin).
    """
    return shutil.which("claude")


def child_env() -> dict[str, str]:
    """A copy of this process's environment without Anthropic credentials."""
    env = dict(os.environ)
    for name in _STRIPPED_ENV:
        env.pop(name, None)
    return env


def locked_cli_flags(model: str, system_prompt: str) -> list[str]:
    """The ``claude -p`` flags that make a call text-in, text-out and nothing else.

    Shared by every product route that hands untrusted text to the CLI (dictation
    here, screen OCR in scripts/probe_consolidator.py), so there is one
    definition of the lock. Each flag, as documented by ``claude --help``
    (2.1.310):

    - ``--safe-mode``: no CLAUDE.md, skills, plugins, hooks, MCP servers or
      custom agents; auth and model selection work normally. Without it the
      user's ~/.claude/CLAUDE.md still loaded (measured 2026-10-24: 8,293 cache
      tokens on a one-line prompt, 768 with it).
    - ``--setting-sources project``: never read the user's settings, whose
      ``defaultMode`` skips permission prompts.
    - ``--permission-mode dontAsk``: anything not pre-approved is denied, never
      bypassed.
    - ``--tools ""`` and ``--strict-mcp-config``: no built-in tools, no MCP servers.
    - ``--system-prompt``: replaces the Claude Code agent prompt.
    - ``--no-session-persistence``: no transcript of the untrusted text on disk.

    Not ``--bare``: it reads only ANTHROPIC_API_KEY, so it would bill the API
    instead of running on the signed-in plan.
    """
    return [
        "--model", model,
        "--output-format", "json",
        "--no-session-persistence",
        "--safe-mode",
        "--setting-sources", "project",
        "--permission-mode", "dontAsk",
        "--system-prompt", system_prompt,
        "--tools", "",
        "--strict-mcp-config",
        "--exclude-dynamic-system-prompt-sections",
    ]


def build_cli_command(exe: str, system_prompt: str, user_text: str, model: str) -> list[str]:
    return [exe, "-p", user_text, *locked_cli_flags(model, system_prompt)]


def run_claude_cli(
    system_prompt: str,
    user_text: str,
    *,
    model: str = "haiku",
    timeout: float = 30.0,
    exe: str | None = None,
    runner: Runner | None = None,
) -> LLMResult:
    """Run one prompt through ``claude -p``. Never raises."""
    exe = exe or find_claude()
    if not exe:
        return LLMResult(ok=False, text="", backend="claude-cli", error="claude CLI not found")
    if exe.lower().endswith((".cmd", ".bat")):
        # A script shim (npm install) runs through cmd.exe, which cuts the
        # multi-line prompt at its first newline and expands % and &.
        return LLMResult(ok=False, text="", backend="claude-cli",
                         error=f"claude CLI is a script shim ({exe}); native claude.exe needed")

    start = time.monotonic()

    def fail(error: str) -> LLMResult:
        return LLMResult(ok=False, text="", backend="claude-cli", error=error,
                         duration_s=time.monotonic() - start)

    # Prompt and dictation travel in argv. Windows caps a command line at
    # 32,767 characters; refuse well before that rather than fail obscurely.
    if len(system_prompt) + len(user_text) > _MAX_ARGV_CHARS:
        return fail(f"claude-cli prompt too long ({len(user_text)} chars of dictation)")
    cmd = build_cli_command(exe, system_prompt, user_text, model)
    try:
        with tempfile.TemporaryDirectory(prefix="cp-llm-", ignore_cleanup_errors=True) as empty:
            # stdin=DEVNULL: `claude -p` also reads piped stdin and waits for its
            # EOF, so an inherited open pipe hangs the call until the timeout.
            proc = (runner or run_bounded)(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=child_env(), cwd=empty, timeout=timeout, stdin=subprocess.DEVNULL,
            )
    except subprocess.TimeoutExpired:
        return fail(f"claude-cli timeout after {timeout:g}s")
    except OSError as exc:
        return fail(f"claude-cli OSError: {exc}")

    if proc.returncode != 0:
        # stderr can echo the prompt; log its length, not its text.
        return fail(f"claude-cli exit {proc.returncode} ({len(proc.stderr or '')} chars stderr)")
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return fail("claude-cli output was not JSON")
    if not isinstance(payload, dict):
        return fail("claude-cli output was not JSON object")
    if payload.get("is_error"):
        return fail(f"claude-cli is_error: {str(payload.get('result', ''))[:200]}")
    text = str(payload.get("result") or "").strip()
    if not text:
        return fail("claude-cli returned empty result")
    if _CLI_ERROR_TEXT.match(text):
        # The error text, not a reply: report it as a failure so it is never pasted.
        return fail(f"claude-cli error text: {text[:200]}")
    usage = payload.get("modelUsage")
    reported_model = next(iter(usage), "") if isinstance(usage, dict) else ""
    return LLMResult(ok=True, text=text, backend="claude-cli", model=reported_model,
                     duration_s=time.monotonic() - start)


def run_api(
    system_prompt: str,
    user_text: str,
    *,
    model: str,
    api_key: str,
    timeout: float,
) -> LLMResult:
    """Run one prompt through the Anthropic API. Never raises."""
    if not api_key:
        return LLMResult(ok=False, text="", backend="api", error="no API key")
    start = time.monotonic()
    model_id = _API_MODELS.get(model, model)
    try:
        import anthropic

        client = anthropic.Anthropic(api_key=api_key, timeout=timeout)
        response = client.messages.create(
            model=model_id,
            max_tokens=1500,
            system=system_prompt,
            messages=[{"role": "user", "content": user_text}],
        )
        text = response.content[0].text.strip()
    except Exception as exc:  # noqa: BLE001 -- any SDK or network failure is a not-ran result
        logger.warning("API call failed: %s", type(exc).__name__)
        return LLMResult(ok=False, text="", backend="api", error=f"api {type(exc).__name__}",
                         duration_s=time.monotonic() - start)
    if not text:
        return LLMResult(ok=False, text="", backend="api", error="api returned empty result",
                         duration_s=time.monotonic() - start)
    return LLMResult(ok=True, text=text, backend="api", model=model_id,
                     duration_s=time.monotonic() - start)


def resolve_backend(backend: str, api_key: str = "") -> str | None:
    """The route ``complete`` would take, or None when no route can run.

    ``auto`` picks the CLI when installed, then the API when a key is set.
    An explicit route is returned as named when its prerequisite exists, so a
    caller can decide before a call whether to show "cleaning" at all.
    """
    if backend == "auto":
        if find_claude():
            return "claude-cli"
        return "api" if api_key else None
    if backend == "claude-cli":
        return "claude-cli" if find_claude() else None
    if backend == "api":
        return "api" if api_key else None
    return None


def complete(
    system_prompt: str,
    user_text: str,
    *,
    backend: str = "auto",
    model: str = "haiku",
    timeout: float = 30.0,
    api_key: str = "",
    runner: Runner | None = None,
) -> LLMResult:
    """Send one prompt by the chosen route. Never raises; ``ok`` says whether it ran."""
    if backend not in BACKENDS:
        return LLMResult(ok=False, text="", backend="none", error=f"unknown backend {backend!r}")
    if backend == "auto":
        resolved = resolve_backend("auto", api_key)
        if resolved is None:
            return LLMResult(ok=False, text="", backend="none",
                             error="no claude CLI and no API key")
        backend = resolved
    if backend == "claude-cli":
        return run_claude_cli(system_prompt, user_text, model=model, timeout=timeout, runner=runner)
    return run_api(system_prompt, user_text, model=model, api_key=api_key, timeout=timeout)
