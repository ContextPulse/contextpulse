# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""Voice-edit hotkey: ctrl+alt+shift+space contains every other voice hotkey, is
gated on Pro, and pastes over the selection only when the model's rewrite came back.
"""

import time
from unittest.mock import MagicMock, patch

import pytest
from contextpulse_core.spine import EventType
from contextpulse_voice.edit import EditOutcome
from pynput import keyboard as kb

CFG = {
    "hotkey": "ctrl+space",
    "fix_hotkey": "ctrl+shift+space",
    "whisper_model": "base",
    "always_use_llm": False,
    "anthropic_api_key": "",
    "brief_hotkey": "ctrl+alt+space",
    "brief_template": "brief",
    "llm_backend": "auto",
    "edit_hotkey": "ctrl+alt+shift+space",
}
EDIT_KEYS = (kb.Key.ctrl_l, kb.Key.alt_l, kb.Key.shift_l, kb.Key.space)


@pytest.fixture(autouse=True)
def not_in_a_terminal(monkeypatch):
    """Pin the focused window to a non-terminal app.

    The real check reads the foreground window. On a CI runner that window is
    the console running the tests, so every edit took the terminal branch and
    nothing was copied (11 failures on GitHub Actions, 2026-11-30).
    """
    import contextpulse_voice.voice_module as vmod

    monkeypatch.setattr(vmod, "focused_is_terminal", lambda: False)


@pytest.fixture
def vm():
    with patch("contextpulse_voice.voice_module.get_voice_config", return_value=dict(CFG)), \
         patch("contextpulse_voice.voice_module.has_pro_access", return_value=True):
        from contextpulse_voice.voice_module import VoiceModule

        m = VoiceModule(model_size="base")
        m._recorder = MagicMock()
        m._recorder.stop_after_silence.return_value = b"\x01" * 3200
        m._transcriber = MagicMock()
        m._transcriber.transcribe.return_value = "make this shorter"
        m._overlay = MagicMock()
        events = []
        m._callback = events.append
        m._running = True
        m._TAIL_BUFFER_MS = 0
        m.events = events
        yield m


@pytest.fixture
def pro_gate_on(monkeypatch):
    """Put voice edit back behind Pro, as it was before the beta launch terms."""
    import contextpulse_voice.voice_module as vmod

    monkeypatch.setattr(vmod, "VOICE_EDIT_NEEDS_PRO", True)


def press(m, *keys):
    for k in keys:
        m._on_press_inner(k)


def release(m, *keys):
    for k in keys:
        m._on_release_inner(k)


class TestEditHotkeyStarts:
    def test_full_combo_starts_edit_not_brief_fix_or_dictation(self, vm):
        vm._last_wav_bytes = b"old"
        with patch.object(vm, "_fix_last") as fix:
            press(vm, *EDIT_KEYS)
        assert vm._record_mode == "edit" and vm._editing is True
        assert vm._recorder.start.call_count == 1
        fix.assert_not_called()

    def test_edit_is_checked_before_fix_last(self, vm):
        """Fix-last replaces the whole field; an edit press (space last) must not trigger it.
        Mutation-checked: moving the edit check below Fix-last turns this red."""
        vm._last_wav_bytes = b"old"
        with patch("contextpulse_voice.voice_module.threading.Thread") as thread:
            press(vm, kb.Key.ctrl_l, kb.Key.alt_l, kb.Key.shift_l, kb.Key.space)
        assert not any(c.kwargs.get("target") == vm._fix_last for c in thread.call_args_list)

    def test_fix_last_still_fires_on_its_own_hotkey(self, vm):
        vm._last_wav_bytes = b"old"
        with patch("contextpulse_voice.voice_module.threading.Thread") as thread:
            press(vm, kb.Key.ctrl_l, kb.Key.shift_l, kb.Key.space)
        assert any(c.kwargs.get("target") == vm._fix_last for c in thread.call_args_list)

    def test_dictation_upgrades_to_edit_when_the_extra_keys_arrive(self, vm):
        press(vm, kb.Key.ctrl_l, kb.Key.space)
        assert vm._record_mode == "dictation"
        press(vm, kb.Key.alt_l, kb.Key.shift_l)
        assert vm._record_mode == "edit" and vm._editing is True
        assert vm._recorder.start.call_count == 1

    def test_brief_upgraded_to_edit_releases_briefing(self, vm):
        """ctrl, alt, space starts a BRIEF (_briefing True); shift then makes it an edit.
        Only the edit path's finally runs after that, so the upgrade must clear
        _briefing or every later hotkey is refused. Mutation-checked: deleting
        `self._briefing = False` from the upgrade branch turns this red."""
        press(vm, kb.Key.ctrl_l, kb.Key.alt_l, kb.Key.space)
        assert vm._record_mode == "brief" and vm._briefing is True
        press(vm, kb.Key.shift_l)
        assert vm._record_mode == "edit" and vm._editing is True
        assert vm._briefing is False
        assert vm._recorder.start.call_count == 1

    def test_without_pro_nothing_records_and_the_user_is_told(self, vm, pro_gate_on):
        # A licence check already made (off the listener thread) said no.
        vm._pro_access = False
        vm._pro_checked_at = time.monotonic()
        press(vm, *EDIT_KEYS)
        assert vm._recording is False and vm._editing is False
        vm._recorder.start.assert_not_called()
        vm._overlay.show_notice.assert_called_once_with("Voice edit needs Pro")

    def test_no_edit_hotkey_configured_means_feature_off(self):
        cfg = {k: v for k, v in CFG.items() if k != "edit_hotkey"}
        with patch("contextpulse_voice.voice_module.get_voice_config", return_value=cfg):
            from contextpulse_voice.voice_module import VoiceModule

            m = VoiceModule(model_size="base")
        m._recorder = MagicMock()
        m._running = True
        press(m, *EDIT_KEYS)
        assert m._record_mode != "edit" and m._editing is False

    def test_other_hotkeys_blocked_while_editing(self, vm):
        vm._editing = True
        press(vm, kb.Key.ctrl_l, kb.Key.space)
        assert vm._recording is False


class TestEditPipeline:
    def run_edit(self, vm, *, selection="zqsel long text here", outcome=None,
                 backend="claude-cli", pro=True):
        outcome = outcome or EditOutcome(text="Short.", ok=True, backend="claude-cli")
        with patch("contextpulse_voice.voice_module.get_voice_config", return_value=dict(CFG)), \
             patch("contextpulse_voice.voice_module.has_pro_access", return_value=pro), \
             patch("contextpulse_voice.voice_module.copy_selection", return_value=selection), \
             patch("contextpulse_voice.voice_module.foreground_window_id", return_value=7), \
             patch("contextpulse_voice.voice_module.modifiers_held", return_value=False), \
             patch("contextpulse_voice.voice_module.resolve_backend", return_value=backend), \
             patch("contextpulse_voice.voice_module.make_edit", return_value=outcome) as me, \
             patch("contextpulse_voice.voice_module.paste_text",
                   return_value=(time.time(), "h")) as paste:
            vm._editing = True
            vm._stop_and_transcribe("app.exe", "doc", "edit")
        return me, paste

    def test_ok_rewrite_is_pasted_over_the_selection(self, vm):
        me, paste = self.run_edit(vm)
        args, kwargs = me.call_args
        assert args == ("Make this shorter.", "zqsel long text here")
        assert kwargs["backend"] == "auto"
        paste.assert_called_once_with("Short.")
        assert vm._editing is False
        assert vm._last_edit["ok"] is True

    def test_event_stores_instruction_and_lengths_never_the_selection(self, vm):
        self.run_edit(vm)
        ev = [e for e in vm.events if e.event_type == EventType.TRANSCRIPTION][0]
        assert ev.payload["voice_edit"] is True and ev.payload["edit_ok"] is True
        assert ev.payload["selection_chars"] == len("zqsel long text here")
        assert "zqsel" not in repr(ev.payload)
        assert "paste_text_hash" not in ev.payload

    @pytest.mark.parametrize("kwargs,notice", [
        ({"selection": ""}, "Select text first"),
        ({"backend": None}, "Edit needs Claude Code or a key"),
        ({"outcome": EditOutcome(text="", ok=False, reason="claude-cli timeout")},
         "Edit failed - text unchanged"),
        ({"pro": False, "gate": True}, "Voice edit needs Pro"),
    ])
    def test_every_failure_pastes_nothing_and_releases_the_flag(self, vm, kwargs, notice,
                                                                 monkeypatch):
        if kwargs.pop("gate", False):
            import contextpulse_voice.voice_module as vmod

            monkeypatch.setattr(vmod, "VOICE_EDIT_NEEDS_PRO", True)
        _, paste = self.run_edit(vm, **kwargs)
        paste.assert_not_called()
        vm._overlay.show_notice.assert_called_with(notice)
        assert vm._editing is False
        assert vm._last_edit["ok"] is False

    def test_empty_instruction_pastes_nothing(self, vm):
        vm._transcriber.transcribe.return_value = ""
        _, paste = self.run_edit(vm)
        paste.assert_not_called()
        assert vm._editing is False

    def test_transcriber_crash_still_releases_the_flag(self, vm):
        vm._transcriber.transcribe.side_effect = RuntimeError("boom")
        _, paste = self.run_edit(vm)
        paste.assert_not_called()
        assert vm._editing is False


class TestEditReviewFixes:
    """Defects from the 2026-11-27 independent review of f2361a0. Each test failed first."""

    def run(self, vm, *, copy=("zqsel text",), windows=(7, 7), held=(False,),
            paste_ret=None, outcome=None):
        outcome = outcome or EditOutcome(text="Short.", ok=True, backend="claude-cli")
        paste_ret = paste_ret if paste_ret is not None else (time.time(), "h")
        copies = list(copy) + [copy[-1]] * 5
        order: list[str] = []

        def fake_copy():
            order.append("copy")
            return copies.pop(0)

        with patch("contextpulse_voice.voice_module.get_voice_config", return_value=dict(CFG)), \
             patch("contextpulse_voice.voice_module.has_pro_access", return_value=True), \
             patch("contextpulse_voice.voice_module.copy_selection", side_effect=fake_copy) as cp, \
             patch("contextpulse_voice.voice_module.foreground_window_id", create=True,
                   side_effect=list(windows) + [windows[-1]] * 5), \
             patch("contextpulse_voice.voice_module.modifiers_held", create=True,
                   side_effect=lambda: (order.append("held?"), held[min(order.count("held?"),
                                                                        len(held)) - 1])[1]), \
             patch("contextpulse_voice.voice_module.resolve_backend", return_value="claude-cli"), \
             patch("contextpulse_voice.voice_module.make_edit", return_value=outcome), \
             patch("contextpulse_voice.voice_module.paste_text", return_value=paste_ret) as paste:
            vm._editing = True
            vm._MODIFIER_RELEASE_TIMEOUT_S = 0.3
            vm._stop_and_transcribe("app.exe", "doc", "edit")
        return cp, paste, order

    # 1. A skipped paste is not a success.
    def test_skipped_paste_is_reported_as_not_applied(self, vm):
        _, paste, _ = self.run(vm, paste_ret=(0.0, ""))
        paste.assert_called_once()
        assert vm._last_edit["ok"] is False
        assert "paste" in vm._last_edit["reason"]
        vm._overlay.show_ready.assert_not_called()
        vm._overlay.show_notice.assert_called_with("Edit not pasted - text unchanged")

    # 2. The same window and the same selection must still be there.
    def test_focus_moved_to_another_window_pastes_nothing(self, vm):
        _, paste, _ = self.run(vm, windows=(7, 9))
        paste.assert_not_called()
        assert vm._last_edit["ok"] is False and "window" in vm._last_edit["reason"]

    def test_selection_changed_during_the_model_call_pastes_nothing(self, vm):
        _, paste, _ = self.run(vm, copy=("zqsel text", "something else"))
        paste.assert_not_called()
        assert vm._last_edit["ok"] is False and "selection" in vm._last_edit["reason"]

    def test_unchanged_window_and_selection_still_paste(self, vm):
        cp, paste, _ = self.run(vm)
        paste.assert_called_once_with("Short.")
        assert cp.call_count == 2, "the selection is re-read once before replacing it"
        assert vm._last_edit["ok"] is True

    # 5. Ctrl+C must not be sent while the hotkey's alt/shift are still held.
    def test_copy_waits_for_the_hotkey_modifiers_to_be_released(self, vm):
        _, paste, order = self.run(vm, held=(True, True, False))
        first_copy = order.index("copy")
        assert order[:first_copy].count("held?") == 3, order
        paste.assert_called_once_with("Short.")

    def test_modifiers_never_released_copies_and_pastes_nothing(self, vm):
        cp, paste, _ = self.run(vm, held=(True,))
        cp.assert_not_called()
        paste.assert_not_called()
        assert vm._last_edit["ok"] is False and "held" in vm._last_edit["reason"]


class TestFreeDuringBeta:
    """Launch terms 2026-11-29: voice edit is free for everyone while dictation is beta.

    Break-it check: setting VOICE_EDIT_NEEDS_PRO = True in voice_module turns
    both tests red (no recording at the press; "Voice edit needs Pro" at release).
    """

    def test_shipped_default_is_free(self):
        import contextpulse_voice.voice_module as vmod

        assert vmod.VOICE_EDIT_NEEDS_PRO is False

    def test_no_licence_and_expired_trial_still_records_and_pastes(self, vm):
        vm._pro_access = False  # the cached licence answer says no
        vm._pro_checked_at = time.monotonic()
        press(vm, *EDIT_KEYS)
        assert vm._record_mode == "edit" and vm._editing is True
        assert vm._recorder.start.call_count == 1
        outcome = EditOutcome(text="Short.", ok=True, backend="claude-cli")
        with patch("contextpulse_voice.voice_module.get_voice_config", return_value=dict(CFG)), \
             patch("contextpulse_voice.voice_module.has_pro_access", return_value=False), \
             patch("contextpulse_voice.voice_module.copy_selection", return_value="zqsel long text"), \
             patch("contextpulse_voice.voice_module.foreground_window_id", return_value=7), \
             patch("contextpulse_voice.voice_module.modifiers_held", return_value=False), \
             patch("contextpulse_voice.voice_module.resolve_backend", return_value="claude-cli"), \
             patch("contextpulse_voice.voice_module.make_edit", return_value=outcome), \
             patch("contextpulse_voice.voice_module.paste_text",
                   return_value=(time.time(), "h")) as paste:
            vm._stop_and_transcribe("app.exe", "doc", "edit")
        paste.assert_called_once_with("Short.")
        notices = [c.args[0] for c in vm._overlay.show_notice.call_args_list]
        assert "Voice edit needs Pro" not in notices


class TestLicenceCheckOffTheListenerThread:
    """3. has_pro_access reads files; pynput's listener thread must never wait on it."""

    def test_press_never_reads_the_licence_on_the_listener_thread(self, vm, pro_gate_on):
        import threading as _t

        callers: list[int] = []

        def fake_pro():
            callers.append(_t.get_ident())
            return True

        with patch("contextpulse_voice.voice_module.has_pro_access", side_effect=fake_pro):
            press(vm, *EDIT_KEYS)
            deadline = time.time() + 2
            while not callers and time.time() < deadline:
                time.sleep(0.01)
        assert vm._recorder.start.call_count == 1
        assert _t.get_ident() not in callers, "licence read on the listener thread"

    def test_refresh_failure_fails_closed(self, vm):
        with patch("contextpulse_voice.voice_module.has_pro_access",
                   side_effect=OSError("disk")):
            assert vm._refresh_pro_access() is False
        assert vm._pro_access is False


class TestEmptySelectionLineCopy:
    """VS Code copies the whole line on Ctrl+C with nothing selected: edit nothing."""

    def test_a_line_copy_in_vscode_pastes_nothing_and_says_select_text(self, vm):
        with patch("contextpulse_voice.voice_module.get_voice_config", return_value=dict(CFG)), \
             patch("contextpulse_voice.voice_module.has_pro_access", return_value=True), \
             patch("contextpulse_voice.voice_module.copy_selection", return_value="    return x\r\n"), \
             patch("contextpulse_voice.voice_module.foreground_window_id", return_value=7), \
             patch("contextpulse_voice.voice_module.modifiers_held", return_value=False), \
             patch("contextpulse_voice.voice_module.resolve_backend", return_value="claude-cli"), \
             patch("contextpulse_voice.voice_module.make_edit",
                   return_value=EditOutcome(text="x", ok=True, backend="claude-cli")) as me, \
             patch("contextpulse_voice.voice_module.paste_text",
                   return_value=(time.time(), "h")) as paste:
            vm._editing = True
            vm._stop_and_transcribe("Code.exe", "app.py - Visual Studio Code", "edit")
        me.assert_not_called()
        paste.assert_not_called()
        vm._overlay.show_notice.assert_called_with("Select text first")
        assert vm._last_edit["ok"] is False
