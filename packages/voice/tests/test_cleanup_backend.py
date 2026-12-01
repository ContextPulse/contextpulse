# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""AI cleanup through llm_backend: on by default, no key needed, says what ran.

Every value below is SYNTHETIC.
"""

from __future__ import annotations

import pytest
from contextpulse_core.config import _DEFAULTS as DEFAULT_CONFIG
from contextpulse_voice import cleanup
from contextpulse_voice.cleanup import CLEANUP_TIMEOUT_S, clean_dictation, clean_with_backend
from contextpulse_voice.llm_backend import LLMResult, resolve_backend

SECRET_DICTATIONS = [
    ("password_phrase", "zqcontrol the password: zqegressneedle42 ok"),
    ("ssn", "zqcontrol social 987-65-4321 ok"),
    ("aws_key", "zqcontrol AKIAZQEGRESSNEEDLE01 ok"),
]


class Recorder:
    def __init__(self, result: LLMResult | None = None) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.result = result or LLMResult(ok=True, text="Cleaned text.", backend="claude-cli")

    def __call__(self, system: str, user: str, **kw) -> LLMResult:
        self.calls.append((system, user, kw))
        return self.result


def test_ai_cleanup_is_on_by_default():
    assert DEFAULT_CONFIG["voice_always_use_llm"] is True
    assert DEFAULT_CONFIG["voice_llm_backend"] == "auto"


@pytest.mark.parametrize("backend", ["auto", "claude-cli", "api"])
@pytest.mark.parametrize("family,text", SECRET_DICTATIONS, ids=[s[0] for s in SECRET_DICTATIONS])
def test_secret_dictation_is_never_sent_on_any_route(backend, family, text):
    rec = Recorder()
    out = clean_with_backend(text, backend=backend, api_key="zqfake", complete_fn=rec)
    assert rec.calls == [], f"{family}: sent over {backend}"
    assert out.llm_ok is False
    assert "[REDACTED" not in out.text
    assert "zqcontrol" in out.text.lower()


def test_ordinary_dictation_is_sent_and_marked_applied():
    rec = Recorder()
    out = clean_with_backend("zqcontrol please fix this sentence", backend="auto",
                             api_key="", complete_fn=rec)
    assert len(rec.calls) == 1
    system, user, kw = rec.calls[0]
    assert "zqcontrol please fix this sentence" in user
    assert kw["backend"] == "auto" and kw["api_key"] == "" and kw["model"] == "haiku"
    assert kw["timeout"] == CLEANUP_TIMEOUT_S
    assert "never a request" in system
    assert out == cleanup.CleanupOutcome(text="Cleaned text.", llm_ok=True, backend="claude-cli")


def test_profile_context_secret_is_redacted_but_still_sent():
    rec = Recorder()
    clean_with_backend("zqcontrol hello", "window AKIAZQEGRESSNEEDLE01 zqctx",
                       complete_fn=rec)
    user = rec.calls[0][1]
    assert "AKIAZQEGRESSNEEDLE01" not in user
    assert "zqctx" in user


@pytest.mark.parametrize("result,reason_part", [
    (LLMResult(ok=False, text="", backend="claude-cli", error="claude-cli timeout after 15s"),
     "timeout"),
    (LLMResult(ok=True, text="I'd be happy to help with that.", backend="api"), "conversational"),
    (LLMResult(ok=True, text="   ", backend="api"), "empty"),
    (LLMResult(ok=True, text="word " * 200, backend="api"), "long"),
])
def test_rejected_or_failed_model_output_keeps_input_and_says_why(result, reason_part):
    text = "zqcontrol keep me exactly"
    out = clean_with_backend(text, complete_fn=Recorder(result))
    assert out.text == text
    assert out.llm_ok is False
    assert reason_part in out.reason


def test_clean_dictation_off_never_calls_the_model():
    rec = Recorder()
    out = clean_dictation("um hello there", use_llm=False, complete_fn=rec)
    assert rec.calls == []
    assert out.text == "Hello there."
    assert out.llm_ok is False


def test_clean_dictation_sends_the_rule_cleaned_text():
    rec = Recorder()
    clean_dictation("um hello there", use_llm=True, complete_fn=rec)
    assert rec.calls[0][1].endswith("Dictation: Hello there.")


def test_patching_module_complete_reaches_the_call():
    """A default bound at definition time ran the real CLI in a unit test."""
    seen = []

    def fake(system, user, **kw):
        seen.append(user)
        return LLMResult(ok=True, text="x.", backend="api")

    original = cleanup.complete
    cleanup.complete = fake
    try:
        clean_dictation("hello there", use_llm=True)
    finally:
        cleanup.complete = original
    assert len(seen) == 1


@pytest.mark.parametrize("backend,cli,key,expected", [
    ("auto", "claude.exe", "", "claude-cli"),
    ("auto", None, "k", "api"),
    ("auto", None, "", None),
    ("claude-cli", None, "k", None),
    ("api", "claude.exe", "", None),
    ("bogus", "claude.exe", "k", None),
])
def test_resolve_backend(monkeypatch, backend, cli, key, expected):
    from contextpulse_voice import llm_backend

    monkeypatch.setattr(llm_backend, "find_claude", lambda: cli)
    assert resolve_backend(backend, key) == expected
