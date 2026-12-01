# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""Voice edit does nothing when nothing is selected, even in editors that copy the line.

VS Code (and Cursor, Visual Studio, JetBrains IDEs, Sublime Text) copy the
WHOLE current line when Ctrl+C is pressed with an empty selection. Voice edit
read that line as "the selection", sent it to the model and pasted the rewrite
over... nothing, which inserted a rewritten copy of the line at the caret.
Every value below is SYNTHETIC.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from contextpulse_voice import paster
from contextpulse_voice.edit import is_empty_selection_line_copy


def _chromium_custom_blob(meta: dict) -> bytes:
    """Bytes shaped like Chromium's custom-MIME clipboard pickle (UTF-16 strings)."""
    mime = "vscode-editor-data".encode("utf-16-le")
    body = json.dumps(meta, separators=(",", ":")).encode("utf-16-le")
    return b"\x40\x00\x00\x00\x01\x00\x00\x00" + len(mime).to_bytes(4, "little") + mime + \
        len(body).to_bytes(4, "little") + body


class TestVSCodeClipboardMetadata:
    def test_empty_selection_marker_is_recognised(self):
        blob = _chromium_custom_blob({"version": 1, "isFromEmptySelection": True,
                                      "multicursorText": None, "mode": "python"})
        assert paster.vscode_metadata_says_empty_selection(blob) is True

    def test_a_real_selection_is_not_flagged(self):
        blob = _chromium_custom_blob({"version": 1, "isFromEmptySelection": False,
                                      "multicursorText": None, "mode": "python"})
        assert paster.vscode_metadata_says_empty_selection(blob) is False

    @pytest.mark.parametrize("blob", [b"", None, b"\x00\x01garbage", "x".encode("utf-16-le")])
    def test_unknown_or_missing_data_is_not_flagged(self, blob):
        assert paster.vscode_metadata_says_empty_selection(blob) is False

    def test_copy_selection_returns_nothing_when_the_editor_says_empty(self):
        with patch.object(paster.pyperclip, "paste", return_value="    return x\r\n"), \
             patch.object(paster.pyperclip, "copy"), \
             patch.object(paster.pyautogui, "hotkey"), \
             patch.object(paster, "_focused_is_terminal", return_value=False), \
             patch.object(paster, "_clipboard_marks_empty_selection", return_value=True):
            assert paster.copy_selection(wait_s=0.2) == ""

    def test_copy_selection_keeps_a_real_selection(self):
        with patch.object(paster.pyperclip, "paste", return_value="zqsel chosen words"), \
             patch.object(paster.pyperclip, "copy"), \
             patch.object(paster.pyautogui, "hotkey"), \
             patch.object(paster, "_focused_is_terminal", return_value=False), \
             patch.object(paster, "_clipboard_marks_empty_selection", return_value=False):
            assert paster.copy_selection(wait_s=0.2) == "zqsel chosen words"

    def test_the_marker_check_never_raises(self):
        with patch.object(paster, "_read_clipboard_custom_formats", side_effect=OSError("x")):
            assert paster._clipboard_marks_empty_selection() is False


class TestLineCopyHeuristic:
    @pytest.mark.parametrize("app", ["Code.exe", "code.exe", "Cursor.exe", "devenv.exe",
                                     "pycharm64.exe", "sublime_text.exe"])
    @pytest.mark.parametrize("text", ["    return x\r\n", "zqsel line\n"])
    def test_one_whole_line_from_a_line_copying_editor_is_not_a_selection(self, app, text):
        assert is_empty_selection_line_copy(text, app) is True

    @pytest.mark.parametrize("text", ["zqsel chosen words", "two\nlines\n", "a\r\nb\r\n", ""])
    def test_other_text_from_those_editors_is_a_selection(self, text):
        assert is_empty_selection_line_copy(text, "Code.exe") is False

    @pytest.mark.parametrize("app", ["WINWORD.EXE", "chrome.exe", "", "notepad.exe"])
    def test_other_apps_are_never_second_guessed(self, app):
        assert is_empty_selection_line_copy("zqsel line\n", app) is False
