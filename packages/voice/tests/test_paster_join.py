# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""Consecutive dictations into one field are joined with one space ("working.But")."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from contextpulse_voice import paster
from contextpulse_voice.paster import JOIN_WINDOW_S, _PasteEnd, needs_leading_space

FIELD = (100, 200)


def _prev(last_char: str = ".", at: float = 1000.0, focus: tuple[int, int] = FIELD) -> _PasteEnd:
    return _PasteEnd(focus, at, last_char)


class TestNeedsLeadingSpace:
    def test_same_field_soon_after_gets_a_space(self):
        assert needs_leading_space(_prev("."), FIELD, 1005.0, "But it works") is True

    def test_after_a_digit_or_word_too(self):
        assert needs_leading_space(_prev("d"), FIELD, 1005.0, "2, then") is True

    def test_no_previous_paste(self):
        assert needs_leading_space(None, FIELD, 1005.0, "Hello") is False

    def test_other_window_or_control(self):
        assert needs_leading_space(_prev(), (100, 201), 1005.0, "Hello") is False
        assert needs_leading_space(_prev(), (101, 200), 1005.0, "Hello") is False

    def test_unknown_focus_never_joins(self):
        assert needs_leading_space(_prev(), None, 1005.0, "Hello") is False

    def test_window_boundary(self):
        assert needs_leading_space(_prev(), FIELD, 1000.0 + JOIN_WINDOW_S, "Hello") is True
        assert needs_leading_space(_prev(), FIELD, 1000.0 + JOIN_WINDOW_S + 0.01, "Hello") is False

    def test_clock_going_backwards_does_not_join(self):
        assert needs_leading_space(_prev(), FIELD, 999.0, "Hello") is False

    @pytest.mark.parametrize("first", [",", ".", "?", ")", "%", "'"])
    def test_no_space_before_closing_punctuation(self, first):
        assert needs_leading_space(_prev("d"), FIELD, 1005.0, f"{first} and more") is False

    def test_previous_ended_with_whitespace(self):
        assert needs_leading_space(_prev("\n"), FIELD, 1005.0, "Next line") is False

    def test_empty_text(self):
        assert needs_leading_space(_prev(), FIELD, 1005.0, "") is False


class _Clock:
    def __init__(self) -> None:
        self.t = 5000.0

    def time(self) -> float:
        return self.t

    def sleep(self, _s: float) -> None:
        pass


@pytest.fixture
def pasting(monkeypatch):
    """paste_text with the clipboard, keystrokes, focus and clock faked."""
    clock = _Clock()
    copied: list[str] = []
    focus = {"key": FIELD}
    monkeypatch.setattr(paster, "time", clock)
    monkeypatch.setattr(paster.pyperclip, "copy", copied.append)
    monkeypatch.setattr(paster.pyautogui, "hotkey", lambda *a: None)
    monkeypatch.setattr(paster, "_focused_is_terminal", lambda: False)
    monkeypatch.setattr(paster, "focus_key", lambda: focus["key"])
    monkeypatch.setattr(paster, "_last_paste_time", 0.0)
    monkeypatch.setattr(paster, "_last_paste_key", "")
    monkeypatch.setattr(paster, "_last_end", None)
    return clock, copied, focus


def _pasted(copied: list[str]) -> list[str]:
    return [c for c in copied if c]


class TestPasteTextJoins:
    def test_second_dictation_gets_one_space(self, pasting):
        clock, copied, _ = pasting
        paster.paste_text("It is working.", join_previous=True)
        clock.t += 5
        paster.paste_text("But slowly.", join_previous=True)
        assert _pasted(copied) == ["It is working.", " But slowly."]

    def test_first_dictation_into_a_field_gets_none(self, pasting):
        _, copied, _ = pasting
        paster.paste_text("Hello there.", join_previous=True)
        assert _pasted(copied) == ["Hello there."]

    def test_enter_between_dictations_starts_fresh(self, pasting):
        clock, copied, _ = pasting
        paster.paste_text("First message.", join_previous=True)
        paster.note_caret_moved()
        clock.t += 5
        paster.paste_text("Second message.", join_previous=True)
        assert _pasted(copied) == ["First message.", "Second message."]

    def test_other_field_starts_fresh(self, pasting):
        clock, copied, focus = pasting
        paster.paste_text("In the editor.", join_previous=True)
        focus["key"] = (100, 999)
        clock.t += 5
        paster.paste_text("In the search box.", join_previous=True)
        assert _pasted(copied) == ["In the editor.", "In the search box."]

    def test_edits_never_get_a_space(self, pasting):
        clock, copied, _ = pasting
        paster.paste_text("It is working.", join_previous=True)
        clock.t += 5
        paster.paste_text("Rewritten selection.")
        assert _pasted(copied) == ["It is working.", "Rewritten selection."]

    def test_hash_is_of_the_dictation_not_the_spaced_text(self, pasting):
        clock, _, _ = pasting
        paster.paste_text("One.", join_previous=True)
        clock.t += 5
        _, h = paster.paste_text("Two.", join_previous=True)
        assert h == paster.redacted_text_digest("Two.")


def test_focus_key_never_raises_off_windows():
    with patch.object(paster.sys, "platform", "linux"):
        assert paster.focus_key() is None


@pytest.mark.skipif(paster.sys.platform != "win32", reason="Win32 focus lookup")
def test_focus_key_on_windows_returns_handles_or_none():
    key = paster.focus_key()
    assert key is None or (isinstance(key[0], int) and isinstance(key[1], int))


def test_caret_keys_reset_the_join():
    """Enter, Tab and the arrows end the run of joined dictations; letters do not."""
    from contextpulse_voice.voice_module import _CARET_KEYS
    from pynput import keyboard as kb

    assert {kb.Key.enter, kb.Key.tab, kb.Key.up, kb.Key.home} <= _CARET_KEYS
    assert kb.Key.space not in _CARET_KEYS and kb.Key.ctrl_l not in _CARET_KEYS
