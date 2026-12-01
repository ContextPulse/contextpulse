# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""Review defects in the dictation cleanup path (2026-11-27 review of b995784).

Each test here failed before its fix. Every value is SYNTHETIC.
"""

from __future__ import annotations

import functools
import json
import logging
import subprocess
import sys
import time
from unittest.mock import MagicMock, patch

import pytest
from contextpulse_core.spine import EventType
from contextpulse_voice import llm_backend
from contextpulse_voice.cleanup import CleanupOutcome, clean_basic, clean_with_backend
from contextpulse_voice.llm_backend import LLMResult, run_claude_cli

CFG = {
    "hotkey": "ctrl+space",
    "fix_hotkey": "ctrl+shift+space",
    "whisper_model": "base",
    "always_use_llm": True,
    "anthropic_api_key": "",
    "brief_hotkey": "ctrl+alt+space",
    "brief_template": "brief",
    "llm_backend": "auto",
    "edit_hotkey": "ctrl+alt+shift+space",
}


def _cli_json(result: str, is_error: bool = False) -> str:
    return json.dumps({"type": "result", "is_error": is_error, "result": result,
                       "modelUsage": {"claude-haiku-4-5": {}}})


class FakeRun:
    def __init__(self, stdout: str, returncode: int = 0) -> None:
        self.stdout, self.returncode = stdout, returncode

    def __call__(self, cmd, **kw):
        return subprocess.CompletedProcess(cmd, self.returncode, self.stdout, "")


# ── Error text from the CLI is a failure, never a cleanup ─────────────────

CLI_ERROR_TEXTS = [
    "Credit balance is too low",
    "Credit balance is too low · Add funds: https://console.anthropic.com/settings/billing",
    "Invalid API key · Please run /login",
    "API Error: 529 {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\"}}",
    "Not logged in · Please run /login",
]


@pytest.mark.parametrize("text", CLI_ERROR_TEXTS)
def test_cli_error_text_with_is_error_false_is_a_failure(text):
    out = run_claude_cli("SYS", "Dictation: hi", exe="claude.exe", runner=FakeRun(_cli_json(text)))
    assert out.ok is False
    assert out.text == ""


def test_credit_balance_cleanup_is_logged_failed_and_rule_based_text_pastes(monkeypatch, caplog):
    monkeypatch.setattr(llm_backend, "find_claude", lambda: "claude.exe")
    complete_fn = functools.partial(
        llm_backend.complete, runner=FakeRun(_cli_json("Credit balance is too low")))
    dictation = "Zqcontrol send the report to the team by friday."
    with caplog.at_level(logging.WARNING, logger="contextpulse_voice.cleanup"):
        out = clean_with_backend(dictation, backend="claude-cli", complete_fn=complete_fn)
    assert out.llm_ok is False
    assert out.text == dictation
    assert "credit" in out.reason.lower()
    assert any("did not run" in r.getMessage() for r in caplog.records)


def test_ordinary_model_text_mentioning_credit_is_still_a_cleanup():
    """The filter matches the CLI's own error shapes, not a dictation about money."""
    out = run_claude_cli("SYS", "Dictation: hi", exe="claude.exe",
                         runner=FakeRun(_cli_json("My credit balance is too low this month.")))
    assert out.ok is True


def test_reply_far_shorter_than_the_dictation_is_rejected():
    dictation = ("Zqcontrol please move the quarterly planning meeting to Thursday afternoon "
                 "and invite the whole design team as well.")
    out = clean_with_backend(dictation, backend="claude-cli",
                             complete_fn=lambda *a, **k: LLMResult(ok=True, text="Sure.",
                                                                   backend="claude-cli"))
    assert out.llm_ok is False
    assert out.text == dictation


# ── A hung claude-cli is bounded by the timeout ───────────────────────────

GRANDCHILD_PARENT = r"""
import subprocess, sys, time
# A grandchild that inherits stdout and outlives its parent: what makes
# subprocess.run(timeout=...) wait on Windows after it kills the parent.
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(25)"])
time.sleep(30)
"""


def test_hung_cli_with_a_grandchild_returns_within_the_timeout(tmp_path, monkeypatch):
    script = tmp_path / "parent.py"
    script.write_text(GRANDCHILD_PARENT, encoding="utf-8")
    monkeypatch.setattr(llm_backend, "build_cli_command",
                        lambda exe, sp, ut, model: [sys.executable, str(script)])
    start = time.monotonic()
    out = run_claude_cli("SYS", "Dictation: hi", exe=sys.executable, timeout=1.0)
    elapsed = time.monotonic() - start
    assert out.ok is False and "timeout" in out.error
    assert elapsed < 10, f"timeout of 1s took {elapsed:.1f}s"


# ── An exception in cleanup must not lose the dictation ───────────────────

@pytest.fixture
def vm():
    with patch("contextpulse_voice.voice_module.get_voice_config", return_value=dict(CFG)):
        from contextpulse_voice.voice_module import VoiceModule

        m = VoiceModule(model_size="base")
    m._recorder = MagicMock()
    m._transcriber = MagicMock()
    m._transcriber.transcribe.return_value = "zqcontrol hello there team"
    m._overlay = MagicMock()
    m.events = []
    m._callback = m.events.append
    m._running = True
    return m


def _run_dictation(vm, paste_ret=None, cleanup_crashes=True):
    paste_ret = paste_ret if paste_ret is not None else (time.time(), "h")
    cleanup = {"side_effect": RuntimeError("boom")} if cleanup_crashes else {
        "return_value": CleanupOutcome(text="Hello there team.", llm_ok=True)}
    with patch("contextpulse_voice.voice_module.get_voice_config", return_value=dict(CFG)), \
         patch("contextpulse_voice.voice_module.resolve_backend", return_value="claude-cli"), \
         patch("contextpulse_voice.voice_module.clean_dictation", **cleanup), \
         patch("contextpulse_voice.voice_module.paste_text", return_value=paste_ret) as paste, \
         patch("contextpulse_voice.voice_module.threading.Thread"):
        vm._transcribe_and_paste(b"\x02" * 3200, "app.exe", "doc")
    return paste


def test_cleanup_exception_still_pastes_the_rule_based_text(vm):
    paste = _run_dictation(vm)
    paste.assert_called_once()
    pasted = paste.call_args[0][0]
    assert "hello there team" in pasted.lower()
    assert pasted == clean_basic(pasted)  # rule-based shape: capitalised, full stop
    ev = [e for e in vm.events if e.event_type == EventType.TRANSCRIPTION][0]
    assert ev.payload["cleanup_applied"] is False


def test_skipped_dictation_paste_does_not_show_ready(vm):
    paste = _run_dictation(vm, paste_ret=(0.0, ""), cleanup_crashes=False)
    paste.assert_called_once_with("Hello there team.", join_previous=True)
    vm._overlay.show_ready.assert_not_called()
    vm._overlay.show_notice.assert_called_with("Not pasted")
