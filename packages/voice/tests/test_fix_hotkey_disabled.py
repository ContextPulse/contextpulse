"""An empty Fix-last hotkey turns Fix-last off, the way an empty brief or edit hotkey does.

Fix-last always asks Claude for the polish (force_llm=True), so a user who wants
no dictation sent must be able to switch it off. Vera 2026-11-30 (journal 42745)
found the Settings dialog refilled an empty field with the default; these tests
pin both halves: the dialog keeps the field empty, and the listener treats
empty as off without disturbing dictation.
"""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pynput import keyboard as kb

CFG = {
    "hotkey": "ctrl+space",
    "fix_hotkey": "",
    "whisper_model": "base",
    "always_use_llm": False,
    "anthropic_api_key": "",
    "brief_hotkey": "ctrl+alt+space",
    "brief_template": "brief",
    "llm_backend": "auto",
}


@pytest.fixture
def vm():
    with patch("contextpulse_voice.voice_module.get_voice_config", return_value=dict(CFG)):
        from contextpulse_voice.voice_module import VoiceModule

        m = VoiceModule(model_size="base")
        m._recorder = MagicMock()
        m._transcriber = MagicMock()
        m._callback = MagicMock()
        m._running = True
        m._last_wav_bytes = b"\x01" * 3200
        yield m


def press(m, *keys):
    for k in keys:
        m._on_press_inner(k)


def test_empty_fix_hotkey_parses_to_no_keys(vm):
    assert vm._fix_hotkey_keys == set()


def test_ctrl_shift_space_does_not_fix_last_when_disabled(vm):
    with patch("threading.Thread") as thread:
        press(vm, kb.Key.ctrl_l, kb.Key.shift_l, kb.Key.space)
    assert vm._fixing is False
    targets = [c.kwargs.get("target") for c in thread.call_args_list]
    assert vm._fix_last not in targets


def test_dictation_still_starts_when_fix_is_disabled(vm):
    press(vm, kb.Key.ctrl_l, kb.Key.space)
    assert vm._recording is True
    assert vm._record_mode == "dictation"


def test_settings_dialog_keeps_an_empty_fix_hotkey_empty():
    from contextpulse_core import settings

    src = Path(settings.__file__).read_text(encoding="utf-8")
    line = next(ln for ln in src.splitlines() if 'voice_fix_var.get()' in ln and '"voice_fix_hotkey":' in ln)
    assert "_DEFAULTS" not in line, f"Settings refills an empty Fix-last hotkey: {line.strip()}"
