# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""Whisper language: no per-clip auto-detect by default.

Latency benchmark 2026-11-27 (journal cp-voice-cleanup-latency): auto-detect on
every clip cost ~0.75 s (p50 1.87 s -> 1.13 s with the language given).
voice_language: "" (default) = detect once, then reuse the language detected
with confidence; "auto" = detect every clip; a code such as "en" = always that.
"""

from unittest.mock import MagicMock, patch

import pytest
from contextpulse_core.testing import isolated_config  # noqa: F401
from contextpulse_voice.transcriber import LocalTranscriber


def _seg(text="hello there"):
    return MagicMock(
        text=text, start=0.0, end=1.0, avg_logprob=-0.2, no_speech_prob=0.01, compression_ratio=1.1
    )


@pytest.fixture
def model():
    with (
        patch("contextpulse_voice.transcriber.sys") as mock_sys,
        patch("contextpulse_voice.model_manager.get_model_path", return_value="fake"),
        patch("faster_whisper.WhisperModel") as MockModel,
    ):
        mock_sys.platform = "linux"
        inst = MagicMock()
        inst.transcribe.side_effect = lambda *a, **k: (
            [_seg()],
            MagicMock(duration=1.0, language="en", language_probability=0.98),
        )
        MockModel.return_value = inst
        yield inst


def _languages(inst):
    return [c.kwargs.get("language") for c in inst.transcribe.call_args_list]


def test_default_detects_once_then_reuses_the_detected_language(model):
    t = LocalTranscriber(model_size="small")
    t.transcribe(b"a")
    t.transcribe(b"b")
    t.transcribe(b"c")
    assert _languages(model) == [None, "en", "en"]


def test_low_confidence_detection_is_not_latched(model):
    model.transcribe.side_effect = lambda *a, **k: (
        [_seg()],
        MagicMock(duration=1.0, language="nn", language_probability=0.65),
    )
    t = LocalTranscriber(model_size="small")
    t.transcribe(b"a")
    t.transcribe(b"b")
    assert _languages(model) == [None, None]


def test_auto_detects_every_clip(model):
    t = LocalTranscriber(model_size="small", language="auto")
    t.transcribe(b"a")
    t.transcribe(b"b")
    assert _languages(model) == [None, None]


def test_configured_language_is_always_passed(model):
    t = LocalTranscriber(model_size="small", language="EN")
    t.transcribe(b"a")
    assert _languages(model) == ["en"]


def test_unknown_language_code_falls_back_to_detect_once(model):
    t = LocalTranscriber(model_size="small", language="klingon")
    t.transcribe(b"a")
    t.transcribe(b"b")
    assert _languages(model) == [None, "en"]


def test_voice_config_carries_the_language_with_an_empty_default(isolated_config):  # noqa: F811
    from contextpulse_voice.config import get_voice_config

    assert get_voice_config()["language"] == ""


def test_voice_module_hands_the_setting_to_the_transcriber():
    cfg = {
        "hotkey": "ctrl+space",
        "fix_hotkey": "ctrl+shift+space",
        "whisper_model": "small",
        "always_use_llm": False,
        "anthropic_api_key": "",
        "brief_hotkey": "",
        "brief_template": "brief",
        "llm_backend": "auto",
        "edit_hotkey": "",
        "language": "en",
    }
    with (
        patch("contextpulse_voice.voice_module.get_voice_config", return_value=cfg),
        patch("contextpulse_voice.voice_module.Recorder"),
        patch("contextpulse_voice.voice_module.set_drop_notifier"),
        patch("contextpulse_voice.voice_module.kb.Listener"),
        patch("contextpulse_voice.transcriber.LocalTranscriber") as lt,
    ):
        from contextpulse_voice.voice_module import VoiceModule

        VoiceModule(model_size="small")._start_inner()
    assert lt.call_args.kwargs.get("language") == "en"
