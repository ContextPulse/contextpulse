# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""make_edit: rewrite a selection by a spoken instruction, or refuse and send nothing.

Every value below is SYNTHETIC.
"""

from __future__ import annotations

import pytest
from contextpulse_voice import edit
from contextpulse_voice.edit import EDIT_SYSTEM_PROMPT, MAX_SELECTION_CHARS, make_edit
from contextpulse_voice.llm_backend import LLMResult


class Fake:
    def __init__(self, text: str = "Short version.", ok: bool = True, error: str = "") -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.result = LLMResult(ok=ok, text=text, backend="claude-cli", error=error)

    def __call__(self, system: str, user: str, **kw) -> LLMResult:
        self.calls.append((system, user, kw))
        return self.result


SELECTION = "zqsel This is a long rambling paragraph that says one thing twice over."


def test_ok_rewrite_returns_model_text_and_sends_both_parts():
    fake = Fake()
    out = make_edit("make this shorter", SELECTION, complete_fn=fake, backend="auto", api_key="")
    assert out.ok is True and out.text == "Short version." and out.backend == "claude-cli"
    system, user, kw = fake.calls[0]
    assert system == EDIT_SYSTEM_PROMPT
    assert "make this shorter" in user and SELECTION in user
    assert kw["backend"] == "auto" and kw["api_key"] == "" and kw["model"] == "haiku"


@pytest.mark.parametrize("instruction,selection,reason", [
    ("", SELECTION, "empty instruction"),
    ("   ", SELECTION, "empty instruction"),
    ("make it formal", "", "no text selected"),
    ("make it formal", "  \n ", "no text selected"),
    ("make it formal", "x" * (MAX_SELECTION_CHARS + 1), "too long"),
    ("make it formal", "zqsel my AWS key AKIAZQEGRESSNEEDLE01 here", "secret"),
    ("change the password: zqegressneedle42 to formal", SELECTION, "secret"),
])
def test_refusals_send_nothing_and_return_no_text(instruction, selection, reason):
    fake = Fake()
    out = make_edit(instruction, selection, complete_fn=fake)
    assert fake.calls == []
    assert out.ok is False and out.text == ""
    assert reason in out.reason


def test_selection_at_the_limit_is_sent():
    fake = Fake()
    assert make_edit("shorter", "x" * MAX_SELECTION_CHARS, complete_fn=fake).ok
    assert len(fake.calls) == 1


@pytest.mark.parametrize("fake,reason", [
    (Fake(ok=False, text="", error="claude-cli timeout after 30s"), "timeout"),
    (Fake(text="I'd be happy to help you shorten this."), "conversational"),
    (Fake(text="   "), "empty"),
    (Fake(text="y" * 10_000), "long"),
])
def test_bad_model_output_never_becomes_paste_text(fake, reason):
    out = make_edit("shorter", SELECTION, complete_fn=fake)
    assert out.ok is False and out.text == ""
    assert reason in out.reason


def test_markdown_fence_is_stripped_when_the_selection_had_none():
    out = make_edit("shorter", SELECTION, complete_fn=Fake(text="```\nShort.\n```"))
    assert out.ok and out.text == "Short."


def test_fence_kept_when_the_selection_was_fenced():
    sel = "```\nprint('hi')\n```"
    out = make_edit("add a comment", sel, complete_fn=Fake(text="```\n# hi\nprint('hi')\n```"))
    assert out.ok and out.text.startswith("```")


def test_default_route_is_looked_up_at_call_time(monkeypatch):
    fake = Fake()
    monkeypatch.setattr(edit.llm_backend, "complete", fake)
    assert make_edit("shorter", SELECTION).ok
    assert len(fake.calls) == 1
