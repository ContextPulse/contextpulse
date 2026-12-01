# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""Voice edit in a terminal (David, 2026-11-27: "Type it at the cursor").

The selection is read with UI Automation the moment the edit hotkey fires, the
rewrite is typed at the cursor with Ctrl+Shift+V, Enter is never sent, trailing
line endings are stripped, and the user's clipboard text is put back.
"""

import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from contextpulse_voice import paster
from contextpulse_voice.edit import EditOutcome
from pynput import keyboard as kb

from .test_voice_edit_hotkey import CFG, EDIT_KEYS, press, vm  # noqa: F401

VM = "contextpulse_voice.voice_module"
WAV = b"\x01" * 3200


def edit_patches(*, terminal, outcome=None, window=7, selection="zqsel words",
                 clipboard="zquser clip", backend="claude-cli"):
    outcome = outcome or EditOutcome(text="Short.", ok=True, backend="claude-cli")
    return {
        "get_voice_config": patch(f"{VM}.get_voice_config", return_value=dict(CFG)),
        "has_pro_access": patch(f"{VM}.has_pro_access", return_value=True),
        "focused_is_terminal": patch(f"{VM}.focused_is_terminal", return_value=terminal),
        "foreground_window_id": patch(f"{VM}.foreground_window_id", return_value=window),
        "modifiers_held": patch(f"{VM}.modifiers_held", return_value=False),
        "resolve_backend": patch(f"{VM}.resolve_backend", return_value=backend),
        "make_edit": patch(f"{VM}.make_edit", return_value=outcome),
        "paste_text": patch(f"{VM}.paste_text", return_value=(time.time(), "h")),
        "copy_selection": patch(f"{VM}.copy_selection", return_value=selection),
        "read_clipboard_text": patch(f"{VM}.read_clipboard_text", return_value=clipboard),
        "restore_clipboard_text": patch(f"{VM}.restore_clipboard_text", return_value=True),
    }


class Run:
    """Enter every patch, expose the mocks by name."""

    def __init__(self, patches):
        self.patches = patches

    def __enter__(self):
        self.m = {k: p.__enter__() for k, p in self.patches.items()}
        return self.m

    def __exit__(self, *exc):
        for p in reversed(list(self.patches.values())):
            p.__exit__(*exc)


def captured(vm, text, window=7):  # noqa: F811
    """What the press leaves behind once the UIA read has finished."""
    from contextpulse_voice.voice_module import _TerminalCapture

    c = _TerminalCapture(window)
    c.text = text
    c.done.set()
    vm._terminal_capture = c
    vm._editing = True
    return c


class TestCaptureAtThePress:
    def test_the_selection_is_read_at_the_press_on_another_thread(self, vm):  # noqa: F811
        """WT clears its selection on the next key; reading it after the instruction
        would read nothing. Mutation-checked: removing _begin_terminal_capture()
        from the press branch turns this red."""
        seen = {}
        listener = threading.current_thread()

        def read():
            seen["thread"] = threading.current_thread()
            return "zqsel at press"

        def recorder_start():
            seen["capture_at_start"] = vm._terminal_capture is not None

        vm._recorder.start.side_effect = recorder_start
        with (
            patch(f"{VM}.focused_is_terminal", return_value=True),
            patch(f"{VM}.terminal_selection_readable", return_value=True),
            patch(f"{VM}.read_terminal_selection", side_effect=read),
            patch(f"{VM}.foreground_window_id", return_value=42),
        ):
            press(vm, *EDIT_KEYS)
        cap = vm._terminal_capture
        assert cap is not None and cap.result() == "zqsel at press"
        assert cap.window == 42
        assert seen["capture_at_start"] is True  # read was started before the recorder
        assert seen["thread"] is not listener  # never on the pynput listener thread

    def test_selection_cleared_after_the_press_still_edits_what_was_captured(self, vm):  # noqa: F811
        """The terminal drops the selection after the press; the edit uses the press copy."""
        reads = iter(["zqsel original", ""])
        with (
            patch(f"{VM}.focused_is_terminal", return_value=True),
            patch(f"{VM}.terminal_selection_readable", return_value=True),
            patch(f"{VM}.read_terminal_selection", side_effect=lambda: next(reads)),
            patch(f"{VM}.foreground_window_id", return_value=7),
        ):
            press(vm, *EDIT_KEYS)
        vm._terminal_capture.done.wait(2)
        with Run(edit_patches(terminal=True)) as m:
            vm._transcribe_and_edit(WAV, "WindowsTerminal.exe", "pwsh")
        assert m["make_edit"].call_args.args[1] == "zqsel original"
        m["copy_selection"].assert_not_called()  # no copy keys into a terminal
        m["paste_text"].assert_called_once_with("Short.")

    def test_dictation_upgraded_to_edit_in_a_terminal_captures_too(self, vm):  # noqa: F811
        with (
            patch(f"{VM}.focused_is_terminal", return_value=True),
            patch(f"{VM}.terminal_selection_readable", return_value=True),
            patch(f"{VM}.read_terminal_selection", return_value="zqsel"),
            patch(f"{VM}.foreground_window_id", return_value=7),
        ):
            press(vm, kb.Key.ctrl_l, kb.Key.space)
            assert vm._terminal_capture is None
            press(vm, kb.Key.alt_l, kb.Key.shift_l)
        assert vm._record_mode == "edit" and vm._terminal_capture is not None

    def test_pro_is_still_checked_first(self, vm, monkeypatch):  # noqa: F811
        # Voice edit is free during the beta; this pins the order of checks for
        # when the Pro gate is switched back on.
        import contextpulse_voice.voice_module as vmod

        monkeypatch.setattr(vmod, "VOICE_EDIT_NEEDS_PRO", True)
        vm._pro_access = False
        vm._pro_checked_at = time.monotonic()
        with (
            patch(f"{VM}.focused_is_terminal", return_value=True),
            patch(f"{VM}.terminal_selection_readable", return_value=True),
            patch(f"{VM}.read_terminal_selection") as read,
        ):
            press(vm, *EDIT_KEYS)
        read.assert_not_called()
        vm._recorder.start.assert_not_called()

    def test_a_failed_recorder_start_drops_the_capture(self, vm):  # noqa: F811
        vm._recorder.start.side_effect = OSError("device gone")
        with (
            patch(f"{VM}.focused_is_terminal", return_value=True),
            patch(f"{VM}.terminal_selection_readable", return_value=True),
            patch(f"{VM}.read_terminal_selection", return_value="zqsel"),
            patch(f"{VM}.foreground_window_id", return_value=7),
        ):
            press(vm, *EDIT_KEYS)
        assert vm._terminal_capture is None and vm._editing is False

    def test_the_capture_is_cleared_when_the_edit_ends(self, vm):  # noqa: F811
        captured(vm, "zqsel")
        vm._recorder.stop_after_silence.return_value = b""  # no audio
        vm._stop_and_transcribe("", "", "edit")
        assert vm._terminal_capture is None


class TestTypedAtTheCursor:
    def test_rewrite_is_typed_and_the_pill_says_so(self, vm):  # noqa: F811
        captured(vm, "zqsel words")
        with Run(edit_patches(terminal=True)) as m:
            vm._transcribe_and_edit(WAV, "WindowsTerminal.exe", "pwsh")
        m["paste_text"].assert_called_once_with("Short.")
        vm._overlay.show_notice.assert_called_with("Edited text typed at cursor")
        assert vm._last_edit["ok"] is True and vm._last_edit["terminal"] is True
        event = vm.events[-1]
        assert event.payload["terminal"] is True
        assert "zqsel" not in str(event.payload)  # selection never stored

    @pytest.mark.parametrize("result", ["ls -la\n", "ls -la\r\n", "ls -la\n\n", "ls -la\r\n\r\n"])
    def test_trailing_line_endings_are_stripped(self, vm, result):  # noqa: F811
        """Mutation-checked: removing strip_trailing_newlines() in _edit_in_terminal
        (and relying on paste_text) turns the direct-arg assertion red."""
        captured(vm, "ls")
        outcome = EditOutcome(text=result, ok=True, backend="claude-cli")
        with Run(edit_patches(terminal=True, outcome=outcome)) as m:
            vm._transcribe_and_edit(WAV, "WindowsTerminal.exe", "pwsh")
        m["paste_text"].assert_called_once_with("ls -la")

    def test_a_result_of_only_newlines_is_not_pasted(self, vm):  # noqa: F811
        captured(vm, "ls")
        outcome = EditOutcome(text="\r\n", ok=True, backend="claude-cli")
        with Run(edit_patches(terminal=True, outcome=outcome)) as m:
            vm._transcribe_and_edit(WAV, "WindowsTerminal.exe", "pwsh")
        m["paste_text"].assert_not_called()

    @pytest.mark.parametrize("selection", ["", "   ", "\r\n"])
    def test_empty_capture_is_a_no_op_with_a_notice(self, vm, selection):  # noqa: F811
        captured(vm, selection)
        with Run(edit_patches(terminal=True)) as m:
            vm._transcribe_and_edit(WAV, "WindowsTerminal.exe", "pwsh")
        m["make_edit"].assert_not_called()
        m["paste_text"].assert_not_called()
        m["copy_selection"].assert_not_called()
        vm._overlay.show_notice.assert_called_with("Select terminal text first")
        assert vm._last_edit["ok"] is False

    def test_an_unfinished_read_counts_as_empty(self, vm):  # noqa: F811
        from contextpulse_voice.voice_module import _TerminalCapture

        cap = _TerminalCapture(7)
        cap.text = "zqsel late"  # never marked done
        vm._terminal_capture, vm._editing = cap, True
        with patch.object(_TerminalCapture, "WAIT_S", 0.01), Run(edit_patches(terminal=True)) as m:
            vm._transcribe_and_edit(WAV, "WindowsTerminal.exe", "pwsh")
        m["make_edit"].assert_not_called()
        m["paste_text"].assert_not_called()

    def test_window_changed_means_not_typed(self, vm):  # noqa: F811
        captured(vm, "zqsel", window=7)
        with Run(edit_patches(terminal=True, window=8)) as m:
            vm._transcribe_and_edit(WAV, "WindowsTerminal.exe", "pwsh")
        m["paste_text"].assert_not_called()
        assert "window changed" in vm._last_edit["reason"]

    def test_focus_left_the_terminal_means_not_typed(self, vm):  # noqa: F811
        captured(vm, "zqsel", window=7)
        with Run(edit_patches(terminal=False, window=7)) as m:
            vm._transcribe_and_edit(WAV, "WindowsTerminal.exe", "pwsh")
        m["paste_text"].assert_not_called()

    def test_model_failure_types_nothing(self, vm):  # noqa: F811
        captured(vm, "zqsel")
        outcome = EditOutcome(text="", ok=False, reason="timeout")
        with Run(edit_patches(terminal=True, outcome=outcome)) as m:
            vm._transcribe_and_edit(WAV, "WindowsTerminal.exe", "pwsh")
        m["paste_text"].assert_not_called()
        vm._overlay.show_notice.assert_called_with("Edit failed - text unchanged")


class TestClipboardRestored:
    @pytest.mark.parametrize("terminal", [True, False])
    def test_success_restores_the_user_clipboard(self, vm, terminal):  # noqa: F811
        """Mutation-checked: deleting restore_clipboard_text() from the finally turns this red."""
        if terminal:
            captured(vm, "zqsel")
        else:
            vm._editing = True
        with Run(edit_patches(terminal=terminal)) as m:
            vm._transcribe_and_edit(WAV, "app.exe", "t")
        assert m["restore_clipboard_text"].call_args.args[0] == "zquser clip"
        m["paste_text"].assert_called_once()

    @pytest.mark.parametrize("terminal", [True, False])
    def test_give_up_after_the_snapshot_still_restores(self, vm, terminal):  # noqa: F811
        if terminal:
            captured(vm, "zqsel")
        else:
            vm._editing = True
        outcome = EditOutcome(text="", ok=False, reason="timeout")
        with Run(edit_patches(terminal=terminal, outcome=outcome)) as m:
            vm._transcribe_and_edit(WAV, "app.exe", "t")
        assert m["restore_clipboard_text"].call_args.args[0] == "zquser clip"

    def test_a_crash_in_the_edit_still_restores(self, vm):  # noqa: F811
        captured(vm, "zqsel")
        with Run(edit_patches(terminal=True)) as m:
            m["paste_text"].side_effect = RuntimeError("boom")
            with pytest.raises(RuntimeError):
                vm._transcribe_and_edit(WAV, "app.exe", "t")
        assert m["restore_clipboard_text"].call_args.args[0] == "zquser clip"

    def test_snapshot_is_taken_before_the_selection_is_copied(self, vm):  # noqa: F811
        order = []
        vm._editing = True
        with Run(edit_patches(terminal=False)) as m:
            m["read_clipboard_text"].side_effect = lambda: order.append("snapshot") or "c"
            m["copy_selection"].side_effect = lambda: order.append("copy") or "zqsel words"
            vm._transcribe_and_edit(WAV, "app.exe", "t")
        assert order[0] == "snapshot" and "copy" in order


class TestNonTerminalUnchanged:
    def test_non_terminal_press_reads_no_terminal_selection(self, vm):  # noqa: F811
        with (
            patch(f"{VM}.focused_is_terminal", return_value=False),
            patch(f"{VM}.read_terminal_selection") as read,
        ):
            press(vm, *EDIT_KEYS)
        read.assert_not_called()
        assert vm._terminal_capture is None and vm._record_mode == "edit"

    def test_non_terminal_edit_copies_checks_and_pastes_over_the_selection(self, vm):  # noqa: F811
        vm._editing = True
        outcome = EditOutcome(text="Short.\n", ok=True, backend="claude-cli")
        with Run(edit_patches(terminal=False, outcome=outcome)) as m:
            vm._transcribe_and_edit(WAV, "notepad.exe", "t")
        assert m["copy_selection"].call_count == 2  # copy, then re-check before paste
        m["paste_text"].assert_called_once_with("Short.\n")  # not stripped here
        vm._overlay.show_ready.assert_called_once()
        assert "terminal" not in vm.events[-1].payload

    def test_focus_moved_into_a_terminal_still_refuses(self, vm):  # noqa: F811
        vm._editing = True  # pressed elsewhere: no capture
        with Run(edit_patches(terminal=True)) as m:
            vm._transcribe_and_edit(WAV, "notepad.exe", "t")
        m["copy_selection"].assert_not_called()
        m["paste_text"].assert_not_called()
        vm._overlay.show_notice.assert_called_with("Voice edit can't replace terminal text")


class TestPasterPieces:
    def test_terminal_paste_sends_ctrl_shift_v_and_never_enter(self, monkeypatch):
        """The real paste_text, terminal focus: one Ctrl+Shift+V, no Enter, no typing."""
        gui = MagicMock()
        clip = MagicMock()
        monkeypatch.setattr(paster, "pyautogui", gui)
        monkeypatch.setattr(paster, "pyperclip", clip)
        monkeypatch.setattr(paster, "_focused_is_terminal", lambda: True)
        monkeypatch.setattr(paster, "_last_paste_time", 0.0)
        monkeypatch.setattr(paster, "_last_paste_key", "")
        monkeypatch.setattr(paster.time, "sleep", lambda s: None)
        monkeypatch.setattr(paster, "sys", MagicMock(platform="win32"))
        ts, _ = paster.paste_text("git status\n")
        assert ts > 0
        assert gui.hotkey.call_args_list == [(("ctrl", "shift", "v"),)]
        for name in ("press", "typewrite", "write", "keyDown", "keyUp"):
            getattr(gui, name).assert_not_called()
        copied = [c.args[0] for c in clip.copy.call_args_list]
        assert "git status" in copied and not any(s.endswith(("\n", "\r")) for s in copied)

    @pytest.mark.parametrize("text,want", [
        ("a\n", "a"), ("a\r\n", "a"), ("a\n\r\n\n", "a"), ("a\nb", "a\nb"),
        ("a  ", "a  "), ("", ""), ("\n", ""),
    ])
    def test_strip_trailing_newlines(self, text, want):
        assert paster.strip_trailing_newlines(text) == want

    def test_restore_writes_when_the_clipboard_is_empty(self, monkeypatch):
        clip = MagicMock()
        clip.paste.return_value = ""
        monkeypatch.setattr(paster, "pyperclip", clip)
        assert paster.restore_clipboard_text("zquser clip") is True
        clip.copy.assert_called_once_with("zquser clip")

    def test_restore_leaves_a_newer_user_copy_alone(self, monkeypatch):
        clip = MagicMock()
        clip.paste.return_value = "copied while the model worked"
        monkeypatch.setattr(paster, "pyperclip", clip)
        assert paster.restore_clipboard_text("zquser clip") is False
        clip.copy.assert_not_called()

    @pytest.mark.parametrize("saved", [None, ""])
    def test_restore_of_nothing_writes_nothing(self, monkeypatch, saved):
        clip = MagicMock()
        monkeypatch.setattr(paster, "pyperclip", clip)
        assert paster.restore_clipboard_text(saved) is False
        clip.copy.assert_not_called()
        clip.paste.assert_not_called()

    def test_read_clipboard_text(self, monkeypatch):
        clip = MagicMock()
        clip.paste.return_value = "zquser clip"
        monkeypatch.setattr(paster, "pyperclip", clip)
        assert paster.read_clipboard_text() == "zquser clip"
        clip.paste.side_effect = RuntimeError("locked")
        assert paster.read_clipboard_text() is None

    def test_clipboard_helpers_release_the_lock(self, monkeypatch):
        """Checked from ANOTHER thread: the lock is an RLock, so the owner could
        re-take a leaked lock and a same-thread check would pass anyway."""
        clip = MagicMock()
        clip.paste.return_value = ""
        monkeypatch.setattr(paster, "pyperclip", clip)
        paster.read_clipboard_text()
        paster.restore_clipboard_text("x")
        clip.paste.side_effect = RuntimeError("locked")
        paster.read_clipboard_text()
        paster.restore_clipboard_text("x")
        got = []

        def other():
            ok = paster.clipboard_lock.acquire(timeout=0.5)
            got.append(ok)
            if ok:
                paster.clipboard_lock.release()

        t = threading.Thread(target=other)
        t.start()
        t.join(2)
        assert got == [True]

    def test_restore_overwrites_our_own_leftover_rewrite(self, monkeypatch):
        """A paste that raised before its final clear leaves the rewrite behind."""
        clip = MagicMock()
        clip.paste.return_value = "the rewrite"
        monkeypatch.setattr(paster, "pyperclip", clip)
        assert paster.restore_clipboard_text("zquser clip", ours=("the rewrite",)) is True
        clip.copy.assert_called_once_with("zquser clip")

    @pytest.mark.parametrize("text,want", [
        ("echo a\necho b", "echo a echo b"),
        ("echo a\r\n  echo b\n", "echo a echo b"),
        ("rm -rf x\rls", "rm -rf x ls"),
        ("a\tb", "a b"),
        ("ok\x1b[201~; rm -rf /", "ok[201~; rm -rf /"),
        ("bell\x07 null\x00 del\x7f", "bell null del"),
        ("csi\x9b2J nel\x85x", "csi2J nel x"),
        ("a b c", "a b c"),
        ("plain words", "plain words"),
    ])
    def test_terminal_safe_text_leaves_no_line_break_or_control(self, text, want):
        got = paster.terminal_safe_text(text)
        assert got == want
        assert not any(ord(c) < 32 or 127 <= ord(c) <= 159 or c in "  " for c in got)

    @pytest.mark.parametrize("cls,want", [
        ("CASCADIA_HOSTING_WINDOW_CLASS", True), ("ConsoleWindowClass", True),
        ("PseudoConsoleWindow", True), ("org.wezfurlong.wezterm", False),
        ("mintty", False), ("Alacritty", False), (None, False),
    ])
    def test_which_terminals_have_a_readable_selection(self, monkeypatch, cls, want):
        monkeypatch.setattr(paster, "_foreground_window_class", lambda: cls)
        assert paster.terminal_selection_readable() is want


class FakeClipboard:
    """A stateful stand-in for pyperclip: what was copied is what paste() returns."""

    def __init__(self, value=""):
        self.value = value

    def copy(self, v):
        self.value = v

    def paste(self):
        return self.value


class TestClipboardEndToEnd:
    """Real paste_text and real restore over one fake clipboard (finding F16)."""

    def setup(self, vm, monkeypatch, user_clip="zquser clip"):  # noqa: F811
        board = FakeClipboard(user_clip)
        monkeypatch.setattr(paster, "pyperclip", board)
        monkeypatch.setattr(paster, "pyautogui", MagicMock())
        monkeypatch.setattr(paster, "_focused_is_terminal", lambda: True)
        monkeypatch.setattr(paster, "_last_paste_time", 0.0)
        monkeypatch.setattr(paster, "_last_paste_key", "")
        monkeypatch.setattr(paster.time, "sleep", lambda s: None)
        captured(vm, "zqsel")
        return board

    def run(self, vm, outcome=None):  # noqa: F811
        p = edit_patches(terminal=True, outcome=outcome)
        for k in ("paste_text", "read_clipboard_text", "restore_clipboard_text"):
            del p[k]  # the real ones
        with Run(p):
            vm._transcribe_and_edit(WAV, "WindowsTerminal.exe", "pwsh")

    def test_the_user_clipboard_survives_a_typed_edit(self, vm, monkeypatch):  # noqa: F811
        board = self.setup(vm, monkeypatch)
        self.run(vm)
        assert board.value == "zquser clip"
        assert vm._last_edit["ok"] is True

    def test_a_copy_made_during_the_model_call_is_kept(self, vm, monkeypatch):  # noqa: F811
        """Finding F10: the paste empties the clipboard first, so an "is it empty?"
        check alone would put the old snapshot over the newer copy."""
        board = self.setup(vm, monkeypatch)

        def model(*a, **k):
            board.value = "zqcopied meanwhile"
            return EditOutcome(text="Short.", ok=True, backend="claude-cli")

        with patch(f"{VM}.make_edit", side_effect=model):
            p = edit_patches(terminal=True)
            for k in ("paste_text", "read_clipboard_text", "restore_clipboard_text", "make_edit"):
                del p[k]
            with Run(p):
                vm._transcribe_and_edit(WAV, "WindowsTerminal.exe", "pwsh")
        assert board.value == "zqcopied meanwhile"

    def test_a_paste_that_raises_still_gives_the_clipboard_back(self, vm, monkeypatch):  # noqa: F811
        """Finding F11: the rewrite is on the clipboard when the hotkey raises."""
        board = self.setup(vm, monkeypatch)
        paster.pyautogui.hotkey.side_effect = OSError("SendInput failed")
        with pytest.raises(OSError):
            self.run(vm)
        assert board.value == "zquser clip"

    def test_a_multi_line_rewrite_is_typed_as_one_line(self, vm, monkeypatch):  # noqa: F811
        """Finding F2: an inner newline is an Enter to a shell without bracketed paste."""
        board = self.setup(vm, monkeypatch)
        typed = []
        orig_copy = board.copy

        def copy(v):
            if v:
                typed.append(v)
            orig_copy(v)

        board.copy = copy
        outcome = EditOutcome(text="git add .\ngit commit\n", ok=True, backend="claude-cli")
        self.run(vm, outcome)
        assert typed[0] == "git add . git commit"
        assert not any("\n" in v or "\r" in v for v in typed)


def test_an_unreadable_terminal_refuses_at_the_press(vm):  # noqa: F811
    """WezTerm/mintty/Alacritty: say so at once, not after a recording (finding F17)."""
    with (
        patch(f"{VM}.focused_is_terminal", return_value=True),
        patch(f"{VM}.terminal_selection_readable", return_value=False),
        patch(f"{VM}.read_terminal_selection") as read,
    ):
        press(vm, *EDIT_KEYS)
    vm._recorder.start.assert_not_called()
    read.assert_not_called()
    vm._overlay.show_notice.assert_called_with("Voice edit can't replace terminal text")

    def test_read_terminal_selection_never_raises(self, monkeypatch):
        monkeypatch.setattr(paster, "sys", MagicMock(platform="win32"))

        def boom():
            raise OSError("no UIA")

        monkeypatch.setattr(paster, "_uia_focused_selection", boom)
        assert paster.read_terminal_selection() == ""

    def test_read_terminal_selection_off_windows_is_empty(self, monkeypatch):
        monkeypatch.setattr(paster, "sys", MagicMock(platform="linux"))
        monkeypatch.setattr(paster, "_uia_focused_selection", MagicMock())
        assert paster.read_terminal_selection() == ""
        paster._uia_focused_selection.assert_not_called()


@pytest.mark.skipif(not hasattr(__import__("ctypes"), "WinDLL"), reason="needs Windows UIA")
def test_real_uia_read_returns_a_string_without_raising():
    """Runs the real ctypes vtable path. With no focused terminal it reads "";
    the contents are never printed. A wrong vtable slot crashes or raises here."""
    import sys

    if sys.platform != "win32":
        pytest.skip("Windows only")
    assert isinstance(paster._uia_focused_selection(), str)
