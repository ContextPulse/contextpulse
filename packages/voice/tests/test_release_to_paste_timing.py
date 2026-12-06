# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""Every dictation records how long the user waited between key release and paste.

cp-voice-cleanup-latency: the only release-to-paste numbers were bench runs with
a fake microphone. The daemon now measures the real wait on every dictation, in
the log line, so the live figure can be read off
the user's machine instead of reasoned about.
"""

from __future__ import annotations

import logging
import threading
from unittest.mock import MagicMock, patch

from contextpulse_voice.streaming import StreamResult

CFG = {"hotkey": "ctrl+space", "fix_hotkey": "ctrl+shift+space", "whisper_model": "base",
       "always_use_llm": False, "anthropic_api_key": "", "llm_backend": "auto",
       "streaming": True, "live_preview": False}


def _module():
    from contextpulse_voice.voice_module import VoiceModule
    with patch("contextpulse_voice.voice_module.get_voice_config", return_value=CFG):
        m = VoiceModule(model_size="base")
    m._transcriber = MagicMock()
    m._overlay = None
    m._emit = MagicMock()
    return m


def _stream():
    stream = MagicMock()
    stream.finish.return_value = StreamResult(raw_text="hello there friend", chunks=1,
                                              final_transcribed=False)
    return stream


def _paste(m, paste_result, **kwargs):
    with (
        patch("contextpulse_voice.voice_module.get_voice_config", return_value=CFG),
        patch("contextpulse_voice.voice_module.paste_text", return_value=paste_result),
        patch.object(threading, "Thread"),
    ):
        m._transcribe_and_paste(b"RIFFwav", "app", "title", stream=_stream(), **kwargs)
    return m._emit.call_args.args[0].payload


def test_release_to_paste_is_logged(caplog):
    m = _module()
    with caplog.at_level(logging.INFO, logger="contextpulse_voice.voice_module"):
        _paste(m, (1000.84, "h"), released_at=1000.0)
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("Dictated"))
    assert "release to paste 0.84 s" in line


def test_no_release_time_records_nothing_and_still_pastes(caplog):
    m = _module()
    with caplog.at_level(logging.INFO, logger="contextpulse_voice.voice_module"):
        _paste(m, (1000.84, "h"))
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("Dictated"))
    assert "release to paste" not in line


def test_a_skipped_paste_records_no_wait(caplog):
    m = _module()
    with caplog.at_level(logging.INFO, logger="contextpulse_voice.voice_module"):
        _paste(m, (0.0, ""), released_at=1000.0)
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("Dictated"))
    assert "release to paste" not in line


def test_stop_and_transcribe_hands_the_release_time_to_the_paste():
    m = _module()
    m._stream = MagicMock(failed=False)
    m._recorder = MagicMock()
    m._recorder.stop_when.return_value = b"RIFFwav"
    m._transcribe_and_paste = MagicMock()
    m._stop_and_transcribe("app", "title", "dictation", released_at=1234.5)
    assert m._transcribe_and_paste.call_args.kwargs["released_at"] == 1234.5


def test_key_release_stamps_the_time_before_the_tail():
    from pynput import keyboard as kb
    m = _module()
    m._recording = True
    m._record_mode = "dictation"
    m._pressed_keys = set(m._hotkey_keys)
    m._get_foreground_info = MagicMock(return_value=("app", "title"))
    with (
        patch("contextpulse_voice.voice_module.time.time", return_value=4321.0),
        patch.object(threading, "Thread") as thread,
    ):
        m._on_release_inner(kb.Key.space)
    kwargs = thread.call_args.kwargs
    assert kwargs["target"] == m._stop_and_transcribe
    assert kwargs["kwargs"]["released_at"] == 4321.0
