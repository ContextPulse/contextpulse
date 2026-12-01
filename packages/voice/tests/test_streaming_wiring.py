# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""Streaming wired into the transcriber, recorder, VoiceModule and overlay."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from contextpulse_core.testing import isolated_config  # noqa: F401
from contextpulse_voice import streaming as st
from contextpulse_voice.streaming import StreamingFailed, StreamResult, plan_cut
from contextpulse_voice.transcriber import (
    LocalTranscriber,
    _prompt_with_previous,
    _repeats_previous,
)


def test_two_pauses_seen_at_once_close_two_chunks_not_one():
    p = np.concatenate([np.full(10, 0.9), np.full(20, 0.05), np.full(10, 0.9), np.full(20, 0.05)])
    first = plan_cut(p.astype(np.float32), 0)
    assert first == 10 + st.CUT_PAD_WINDOWS
    assert plan_cut(p.astype(np.float32), first) == 40 + st.CUT_PAD_WINDOWS


# ── transcriber ────────────────────────────────────────────────────────


def test_previous_text_goes_after_the_vocabulary_and_is_cut_at_a_word():
    prev = "word " * 200
    out = _prompt_with_previous("Vocab, Terms", prev)
    assert out.startswith("Vocab, Terms ")
    assert out.endswith("word")
    assert len(out) <= len("Vocab, Terms ") + 400


def test_a_chunk_that_only_repeats_the_earlier_text_is_flagged():
    assert _repeats_previous("And that is all.", "We shipped it. And that is all.")
    assert not _repeats_previous("Something new here.", "We shipped it. And that is all.")
    assert not _repeats_previous("ok", "ok ok ok")      # too short to judge


@pytest.fixture
def model():
    seg = MagicMock(text="And that is all.", start=0.0, end=1.0, avg_logprob=-0.2,
                    no_speech_prob=0.01, compression_ratio=1.1)
    with (
        patch("contextpulse_voice.transcriber.sys") as mock_sys,
        patch("contextpulse_voice.model_manager.get_model_path", return_value="fake"),
        patch("faster_whisper.WhisperModel") as MockModel,
    ):
        mock_sys.platform = "linux"
        inst = MagicMock()
        inst.transcribe.side_effect = lambda *a, **k: (
            [seg], MagicMock(duration=1.0, language="en", language_probability=0.98))
        MockModel.return_value = inst
        yield inst


def test_transcribe_samples_retries_without_the_prompt_on_a_repeat(model):
    t = LocalTranscriber(model_size="base")
    out = t.transcribe_samples(np.zeros(16000, np.float32), initial_prompt="Vocab",
                               previous_text="We shipped it. And that is all.")
    prompts = [c.kwargs.get("initial_prompt") for c in model.transcribe.call_args_list]
    assert prompts[0] == "Vocab We shipped it. And that is all."
    assert prompts[1] is None            # the retry has no prompt
    assert out == "And that is all."     # the retry heard the same words: kept


def test_transcribe_samples_hands_the_array_to_whisper(model):
    t = LocalTranscriber(model_size="base")
    audio = np.zeros(16000, np.float32)
    t.transcribe_samples(audio, previous_text="")
    assert model.transcribe.call_args.args[0] is audio
    assert t.supports_streaming is True


# ── recorder ───────────────────────────────────────────────────────────


def test_frames_since_returns_only_new_frames():
    from contextpulse_voice.recorder import Recorder
    r = Recorder()
    r._frames = [np.zeros((3, 1), np.int16), np.ones((3, 1), np.int16)]
    frames, idx = r.frames_since(0)
    assert (len(frames), idx) == (2, 2)
    r._frames.append(np.ones((3, 1), np.int16))
    frames, idx = r.frames_since(idx)
    assert (len(frames), idx) == (1, 3)


def test_stop_when_stops_on_the_predicate_or_on_its_failure():
    from contextpulse_voice.recorder import Recorder
    for pred in (lambda e: e >= 0.05, lambda e: 1 / 0):
        r = Recorder()
        r._stream = MagicMock()
        r._frames = [np.zeros((160, 1), np.int16)]
        wav = r.stop_when(pred, max_tail_s=2.0)
        assert wav.startswith(b"RIFF")
        assert r._stream is None and r._frames == []


# ── VoiceModule ────────────────────────────────────────────────────────


def test_a_real_config_carries_the_streaming_keys(isolated_config):  # noqa: F811
    from contextpulse_voice.config import get_voice_config
    cfg = get_voice_config()
    assert cfg["streaming"] is True and cfg["live_preview"] is False


def _module(cfg):
    from contextpulse_voice.voice_module import VoiceModule
    with patch("contextpulse_voice.voice_module.get_voice_config", return_value=cfg):
        m = VoiceModule(model_size="base")
    m._transcriber = MagicMock()
    m._overlay = None
    m._emit = MagicMock()
    return m


CFG = {"hotkey": "ctrl+space", "fix_hotkey": "ctrl+shift+space", "whisper_model": "base",
       "always_use_llm": False, "anthropic_api_key": "", "llm_backend": "auto",
       "streaming": True, "live_preview": False}


def test_streaming_is_not_opened_for_a_transcriber_that_cannot_stream():
    m = _module(CFG)
    m._transcriber.supports_streaming = MagicMock()   # truthy but not True
    with patch("contextpulse_voice.voice_module.get_voice_config", return_value=CFG):
        assert m._open_stream("app", "title") is None


def test_streaming_off_opens_nothing():
    m = _module(CFG)
    m._transcriber.supports_streaming = True
    with patch("contextpulse_voice.voice_module.get_voice_config", return_value={**CFG, "streaming": False}):
        assert m._open_stream("app", "title") is None


def _run_paste(m, stream, cfg=CFG):
    with (
        patch("contextpulse_voice.voice_module.get_voice_config", return_value=cfg),
        patch("contextpulse_voice.voice_module.paste_text", return_value=(1.0, "x")) as paste,
        patch.object(threading, "Thread"),
    ):
        m._transcribe_and_paste(b"RIFFwav", "app", "title", stream=stream)
    return paste


def test_a_streamed_dictation_pastes_the_streamed_text_without_a_whole_clip_pass():
    m = _module(CFG)
    stream = MagicMock()
    stream.finish.return_value = StreamResult(raw_text="hello there friend", chunks=2,
                                              final_transcribed=False)
    paste = _run_paste(m, stream)
    m._transcriber.transcribe.assert_not_called()
    assert paste.call_args.args[0] == "Hello there friend."


def test_a_failed_stream_falls_back_to_the_whole_clip():
    m = _module(CFG)
    m._build_whisper_prompt = MagicMock(return_value="")
    m._transcriber.transcribe.return_value = "whole clip text"
    stream = MagicMock()
    stream.finish.side_effect = StreamingFailed("boom")
    paste = _run_paste(m, stream)
    m._transcriber.transcribe.assert_called_once()
    assert paste.call_args.args[0] == "Whole clip text."


def test_model_cleanup_on_uses_ready_sentences_and_never_calls_the_model_at_release():
    cfg = {**CFG, "always_use_llm": True}
    m = _module(cfg)
    m._cleanup = MagicMock(side_effect=AssertionError("release must not wait on the model"))
    stream = MagicMock()
    stream.finish.return_value = StreamResult(
        raw_text="first one. second one.", chunks=2, final_transcribed=True,
        cleaned={"first one.": "First one, cleaned."})
    paste = _run_paste(m, stream, cfg)
    assert paste.call_args.args[0] == "First one, cleaned. Second one."
    payload = m._emit.call_args.args[0].payload
    assert payload["cleanup_applied"] is False
    assert payload["streamed_chunks"] == 2


def test_no_audio_aborts_the_stream():
    m = _module(CFG)
    stream = MagicMock(failed=False)
    m._stream = stream
    m._recorder = MagicMock()
    m._recorder.stop_when.return_value = b""
    m._stop_and_transcribe_inner("app", "title", "dictation")
    stream.abort.assert_called_once()
    m._recorder.stop_after_silence.assert_not_called()


def test_a_failed_stream_uses_the_old_energy_tail():
    m = _module(CFG)
    m._TAIL_BUFFER_MS = 0
    m._stream = MagicMock(failed=True)
    m._recorder = MagicMock()
    m._recorder.stop_after_silence.return_value = b""
    m._stop_and_transcribe_inner("app", "title", "dictation")
    m._recorder.stop_when.assert_not_called()


# ── overlay ────────────────────────────────────────────────────────────


def test_preview_clip_keeps_the_end_and_cuts_at_a_word():
    from contextpulse_voice.overlay import PREVIEW_MAX_CHARS, RecordingOverlay
    committed, tail = RecordingOverlay._clip("word " * 100, "tail words")
    assert tail == "tail words"
    assert committed.startswith("…word")
    assert len(committed) + 1 + len(tail) <= PREVIEW_MAX_CHARS + 1


def test_preview_tail_change_rewrites_the_tail_only():
    from contextpulse_voice.overlay import RecordingOverlay
    ov = RecordingOverlay.__new__(RecordingOverlay)
    ov._root = MagicMock()
    ov._preview_win = MagicMock()
    ov._preview_text = MagicMock()
    ov._preview_shown = ("", "")
    ov._show_preview_ui("Done sentence.", "unfinished")
    ov._preview_text.delete.assert_called_with("1.0", "end")
    ov._preview_text.reset_mock()
    ov._show_preview_ui("Done sentence.", "unfinished words")
    ov._preview_text.delete.assert_called_once_with("tail_start", "end")
    ov._preview_text.insert.assert_called_once_with("end", "unfinished words", ("tail",))


# ── review fixes ───────────────────────────────────────────────────────


def test_join_keeps_a_stop_before_a_name_and_never_eats_an_ellipsis():
    from contextpulse_voice.streaming import join_chunks
    assert join_chunks(["I bought it.", "iPhone is great."]) == "I bought it. iPhone is great."
    assert join_chunks(["Well...", "maybe."]) == "Well... maybe."


def test_a_forced_cut_never_lands_inside_speech_until_the_hard_limit():
    probs = np.full(st.MAX_CHUNK_WINDOWS, 0.9, dtype=np.float32)
    assert plan_cut(probs, 0) is None
    hard = np.full(st.HARD_CHUNK_WINDOWS, 0.9, dtype=np.float32)
    assert plan_cut(hard, 0) is not None


def test_tail_falls_back_to_the_old_length_without_a_vad_reading():
    s = st.StreamingSession(lambda i: ([], i), MagicMock(), vad=st._Vad(lambda b: b))
    assert s.speech_ended(st.TAIL_FALLBACK_S - 0.05) is False
    assert s.speech_ended(st.TAIL_FALLBACK_S) is True


def test_a_failed_finish_stops_the_worker_thread():
    s = st.StreamingSession(lambda i: ([], i), MagicMock(), vad=st._Vad(lambda b: b))
    s.start()
    s._error = RuntimeError("reader died")
    with pytest.raises(StreamingFailed):
        s.finish(b"")
    s._worker.join(timeout=2)
    assert not s._worker.is_alive()


def test_a_short_streamed_chunk_does_not_latch_the_language(model):
    t = LocalTranscriber(model_size="base")
    t.transcribe_samples(np.zeros(16000, np.float32))          # 1 s
    assert t._latched_language is None
    t.transcribe_samples(np.zeros(3 * 16000, np.float32))      # 3 s
    assert t._latched_language == "en"


def test_a_dictation_turned_into_a_brief_releases_its_streaming_session():
    # Review finding 2026-11-28: the kept session went on starting model calls.
    m = _module(CFG)
    m._TAIL_BUFFER_MS = 0
    stream = MagicMock(failed=False)
    m._stream = stream
    m._recorder = MagicMock()
    m._recorder.stop_after_silence.return_value = b""
    m._stop_and_transcribe_inner("app", "title", "brief")
    stream.release.assert_called_once()
