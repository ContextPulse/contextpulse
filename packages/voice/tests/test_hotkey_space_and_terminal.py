# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""David's live test, 2026-11-27, Windows Terminal: holding ctrl+alt+shift+space
sent Space to the terminal (clearing the selection, auto-repeating) and the
rewrite was pasted at the prompt, because terminal output cannot be replaced.

1. A hotkey's Space is eaten by a low-level-hook filter and re-posted to pynput.
2. Voice edit refuses in a terminal window, before recording or copying.
"""

import importlib
import inspect
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from contextpulse_voice import hotkey_suppress as hs
from pynput import keyboard as kb

from .test_voice_edit_hotkey import CFG, EDIT_KEYS, press, vm  # noqa: F401

CTRL, SHIFT, ALT, SPACE = 0x11, 0x10, 0x12, 0x20
HOTKEYS = [
    {kb.Key.ctrl_l, kb.Key.space},
    {kb.Key.ctrl_l, kb.Key.shift_l, kb.Key.space},
    {kb.Key.ctrl_l, kb.Key.alt_l, kb.Key.space},
    {kb.Key.ctrl_l, kb.Key.alt_l, kb.Key.shift_l, kb.Key.space},
]


class TestDecision:
    def setup_method(self):
        self.t = hs.hotkey_triggers(HOTKEYS)
        self.s: set[int] = set()

    def test_space_with_edit_modifiers_is_eaten_down_repeat_and_up(self):
        held = {CTRL, ALT, SHIFT}
        assert hs.should_suppress(hs.WM_SYSKEYDOWN, SPACE, 0, held, self.t, self.s)
        assert hs.should_suppress(hs.WM_SYSKEYDOWN, SPACE, 0, held, self.t, self.s)  # repeat
        # Modifiers may be released before Space; its key-up is still eaten.
        assert hs.should_suppress(hs.WM_KEYUP, SPACE, 0, set(), self.t, self.s)
        assert not self.s

    def test_plain_space_passes(self):
        assert not hs.should_suppress(hs.WM_KEYDOWN, SPACE, 0, set(), self.t, self.s)
        assert not hs.should_suppress(hs.WM_KEYUP, SPACE, 0, set(), self.t, self.s)

    def test_shift_space_alone_passes(self):
        assert not hs.should_suppress(hs.WM_KEYDOWN, SPACE, 0, {SHIFT}, self.t, self.s)

    def test_injected_events_pass(self):
        assert not hs.should_suppress(hs.WM_KEYDOWN, SPACE, 0x10, {CTRL}, self.t, self.s)

    def test_other_keys_pass_with_modifiers_held(self):
        assert not hs.should_suppress(hs.WM_KEYDOWN, 0x43, 0, {CTRL}, self.t, self.s)  # Ctrl+C

    def test_bare_key_hotkey_is_never_suppressed(self):
        assert hs.hotkey_triggers([{kb.Key.space}]) == {}

    def test_letter_trigger_maps_to_its_vk(self):
        class Letter:  # stands in for KeyCode.from_char("d"); pynput is mocked here
            char = "d"

        t = hs.hotkey_triggers([{kb.Key.ctrl_l, Letter()}])
        assert t == {0x44: [frozenset({CTRL})]}


class TestFilter:
    def make(self):
        sup = hs.HotkeyKeySuppressor(HOTKEYS)

        class Eaten(Exception):
            pass

        listener = SimpleNamespace(_message_loop=MagicMock(), _WM_PROCESS=0x410)

        def suppress_event():
            raise Eaten

        listener.suppress_event = suppress_event
        sup.listener = listener
        return sup, listener, Eaten

    def test_eaten_space_is_reposted_to_the_listener_in_order(self):
        sup, listener, eaten = self.make()
        data = SimpleNamespace(vkCode=SPACE, flags=0)
        with patch.object(hs, "_held_modifier_vks", return_value={CTRL, ALT, SHIFT}):
            with pytest.raises(eaten):
                sup(hs.WM_SYSKEYDOWN, data)
        listener._message_loop.post.assert_called_once_with(0x410, hs.WM_SYSKEYDOWN, SPACE)

    def test_unrelated_key_passes_without_reading_modifiers(self):
        sup, listener, _ = self.make()
        with patch.object(hs, "_held_modifier_vks") as held:
            assert sup(hs.WM_KEYDOWN, SimpleNamespace(vkCode=0x41, flags=0)) is True
        held.assert_not_called()
        listener._message_loop.post.assert_not_called()

    def test_missing_pynput_internals_pass_every_key(self):
        sup = hs.HotkeyKeySuppressor(HOTKEYS)
        sup.listener = SimpleNamespace()
        with patch.object(hs, "_held_modifier_vks", return_value={CTRL}):
            assert sup(hs.WM_KEYDOWN, SimpleNamespace(vkCode=SPACE, flags=0)) is True


@pytest.mark.skipif(sys.platform != "win32", reason="pynput win32 listener internals")
def test_pynput_internals_the_filter_relies_on_still_exist(monkeypatch):
    # conftest mocks pynput for this package; load the REAL one for this test only.
    for name in [m for m in sys.modules if m == "pynput" or m.startswith("pynput.")]:
        monkeypatch.delitem(sys.modules, name)
    real_kb = importlib.import_module("pynput.keyboard")
    assert not isinstance(real_kb, MagicMock)
    f = hs.HotkeyKeySuppressor(HOTKEYS)
    listener = real_kb.Listener(on_press=lambda k: None, **hs.listener_kwargs(f))
    assert listener._event_filter is f
    assert isinstance(listener._WM_PROCESS, int) and callable(listener.suppress_event)
    # _message_loop is created in _run (on start), and _handle posts converted
    # events to it; the filter re-posts eaten events the same way.
    win32 = importlib.import_module("pynput._util.win32")
    assert "self._message_loop = MessageLoop()" in inspect.getsource(win32.ListenerMixin._run)
    assert "self._message_loop.post(self._WM_PROCESS" in inspect.getsource(
        win32.ListenerMixin._handler
    )


@pytest.mark.skipif(sys.platform != "win32", reason="the hotkey suppressor is a Windows keyboard hook")
def test_voice_module_listener_gets_the_suppressor(vm):  # noqa: F811
    with (
        patch("contextpulse_voice.voice_module.kb.Listener") as listener_cls,
        patch("contextpulse_voice.voice_module.Recorder"),
        patch("contextpulse_voice.transcriber.LocalTranscriber", create=True),
        patch("contextpulse_voice.voice_module.set_drop_notifier"),
    ):
        vm._start_inner()
    kwargs = listener_cls.call_args.kwargs
    sup = kwargs.get("win32_event_filter")
    assert isinstance(sup, hs.HotkeyKeySuppressor)
    assert sup.listener is listener_cls.return_value
    assert SPACE in sup.triggers


class TestTerminalRefusal:
    def test_edit_hotkey_in_a_terminal_records_and_captures_the_selection(self, vm):  # noqa: F811
        """Superseded 2026-11-27: David approved terminal mode ("Type it at the cursor").
        The press no longer refuses; it records and reads the selection.
        Full coverage in test_voice_edit_terminal.py."""
        with (
            patch("contextpulse_voice.voice_module.focused_is_terminal", return_value=True),
            patch("contextpulse_voice.voice_module.terminal_selection_readable",
                  return_value=True),
            patch("contextpulse_voice.voice_module.read_terminal_selection", return_value="x"),
            patch("contextpulse_voice.voice_module.foreground_window_id", return_value=7),
        ):
            press(vm, *EDIT_KEYS)
        vm._recorder.start.assert_called_once()
        assert vm._editing is True and vm._terminal_capture is not None

    def test_edit_outside_a_terminal_still_records(self, vm):  # noqa: F811
        with patch("contextpulse_voice.voice_module.focused_is_terminal", return_value=False):
            press(vm, *EDIT_KEYS)
        assert vm._record_mode == "edit"

    def test_focus_moved_to_a_terminal_before_copy_sends_no_copy_keys(self, vm):  # noqa: F811
        with (
            patch("contextpulse_voice.voice_module.focused_is_terminal", return_value=True),
            patch("contextpulse_voice.voice_module.copy_selection") as copy,
            patch("contextpulse_voice.voice_module.paste_text") as paste,
            patch("contextpulse_voice.voice_module.modifiers_held", return_value=False),
        ):
            vm._editing = True
            vm._transcribe_and_edit(b"\x01" * 3200, "WindowsTerminal.exe", "PowerShell")
        copy.assert_not_called()
        paste.assert_not_called()
        assert vm._last_edit["ok"] is False and "terminal" in vm._last_edit["reason"]
