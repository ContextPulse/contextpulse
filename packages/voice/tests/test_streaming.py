# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""Streaming transcription: cut planning, joining, and the threaded session.

The session tests drive the real StreamingSession with a fake VAD (loud
window = speech) and a fake transcriber that reads words back out of the
audio (each word is a burst at its own amplitude). That lets them assert the
property that matters for accuracy: wherever the cuts fall, every word comes
out exactly once and in order.
"""

from __future__ import annotations

import io
import threading
import time
import wave

import numpy as np
import pytest
from contextpulse_voice import streaming as st
from contextpulse_voice.streaming import (
    WINDOW,
    StreamingFailed,
    StreamingSession,
    _Vad,
    assemble,
    chunk_bounds,
    join_chunks,
    plan_cut,
    split_sentences,
    trailing_silence_windows,
)

SR = 16000

# ── pure logic ─────────────────────────────────────────────────────────


def _probs(*runs: tuple[float, int]) -> np.ndarray:
    return np.concatenate([np.full(n, p, dtype=np.float32) for p, n in runs])


def test_no_cut_while_still_speaking():
    assert plan_cut(_probs((0.9, 40)), 0) is None


def test_no_cut_until_the_pause_is_long_enough():
    assert plan_cut(_probs((0.9, 20), (0.05, st.CUT_SILENCE_WINDOWS - 1)), 0) is None


def test_cut_after_a_pause_sits_pad_windows_after_the_last_speech():
    probs = _probs((0.9, 20), (0.05, st.CUT_SILENCE_WINDOWS))
    assert plan_cut(probs, 0) == 20 + st.CUT_PAD_WINDOWS


def test_cut_never_lands_past_the_audio_scored_so_far():
    probs = _probs((0.9, 20), (0.05, st.CUT_SILENCE_WINDOWS))
    assert plan_cut(probs, 0) <= len(probs)


def test_a_click_too_short_to_be_a_word_does_not_close_a_chunk():
    probs = _probs((0.05, 10), (0.9, st.MIN_CHUNK_SPEECH_WINDOWS - 1), (0.05, 40))
    assert plan_cut(probs, 0) is None


def test_cut_planning_starts_at_the_open_chunk():
    probs = _probs((0.9, 20), (0.05, 20), (0.9, 3))
    # From window 26 on there are only 3 speech windows and no pause after them.
    assert plan_cut(probs, 26) is None


def test_a_chunk_with_no_pause_is_cut_at_its_quietest_window():
    probs = np.full(st.MAX_CHUNK_WINDOWS, 0.9, dtype=np.float32)
    quiet = st.MAX_CHUNK_WINDOWS - 30
    probs[quiet] = 0.2
    assert plan_cut(probs, 0) == quiet + 1


def test_chunk_bounds_trim_leading_silence_but_keep_a_pad():
    probs = _probs((0.05, 50), (0.9, 10), (0.05, 20))
    lo, hi = chunk_bounds(probs, 0, 80)
    assert (lo, hi) == (50 - st.LEAD_PAD_WINDOWS, 80)


def test_trailing_silence_counts_from_the_last_near_speech_window():
    assert trailing_silence_windows(_probs((0.9, 5), (0.05, 7))) == 7
    assert trailing_silence_windows(_probs((0.05, 9))) == 9
    # 0.35 is under SPEECH_PROB but near enough to keep the tail open.
    assert trailing_silence_windows(_probs((0.05, 9), (0.35, 1))) == 0


def test_join_drops_a_stop_the_speaker_talked_through():
    assert join_chunks(["I went to the store.", "and then home."]) == "I went to the store and then home."


def test_join_keeps_a_real_sentence_boundary_and_question_marks():
    assert join_chunks(["Done.", "Next one?", "yes."]) == "Done. Next one? yes."


def test_join_skips_empty_chunks_and_normalises_spaces():
    assert join_chunks(["", "  hello  there ", "", "world."]) == "hello there world."


def test_split_sentences_round_trips_to_the_normalised_text():
    text = "One.  Two? Three!  four"
    assert split_sentences(text) == ["One.", "Two?", "Three!", "four"]
    assert " ".join(split_sentences(text)) == " ".join(text.split())
    assert split_sentences("") == []


def test_assemble_uses_cleaned_sentences_and_falls_back_for_the_rest():
    text, used = assemble(["a b.", "c d."], {"a b.": "A, b."}, lambda s: s.upper())
    assert (text, used) == ("A, b. C D.", 1)


def test_vad_scores_incrementally_and_pads_only_at_the_end():
    calls = []

    def model(block):
        calls.append(len(block))
        block[-1] = 99.0   # the real Silero wrapper writes into its input
        return np.full((len(block) // WINDOW, 1), 0.5, dtype=np.float32)

    vad = _Vad(model)
    audio = np.ones(WINDOW * 3 + 100, dtype=np.int16)
    assert len(vad.score(audio)) == 3
    assert len(vad.score(audio)) == 3          # nothing new: no call
    assert len(vad.score(audio, final=True)) == 4
    assert calls == [WINDOW * 3, WINDOW]
    assert audio[-1] == 1                       # the caller's audio is untouched


# ── session harness ────────────────────────────────────────────────────

WORDS = {3000: "alpha", 4000: "bravo", 5000: "charlie", 6000: "delta", 7000: "echo", 8000: "foxtrot"}


def _fake_vad_model(block: np.ndarray) -> np.ndarray:
    w = block.reshape(-1, WINDOW)
    return (np.abs(w).max(axis=1, keepdims=True) > 0.05).astype(np.float32) * 0.9 + 0.02


def _words_in(samples: np.ndarray) -> list[str]:
    out: list[str] = []
    for w in samples[: len(samples) // WINDOW * WINDOW].reshape(-1, WINDOW):
        level = int(round(np.abs(w).max() * 32768 / 1000)) * 1000
        word = WORDS.get(level)
        if word and (not out or out[-1] != word):
            out.append(word)
    return out


class FakeTranscriber:
    """Reads the words back out of the chunk; records what it was given."""

    def __init__(self, fail: bool = False, delay: float = 0.0) -> None:
        self.calls: list[dict] = []
        self.fail = fail
        self.delay = delay

    def __call__(self, samples, *, initial_prompt="", previous_text=""):
        self.calls.append({"words": _words_in(samples), "prompt": initial_prompt,
                           "previous": previous_text})
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("model crashed")
        words = _words_in(samples)
        return " ".join(w.capitalize() + "." for w in words)


def _signal(plan: list[tuple[str | None, float]]) -> np.ndarray:
    """plan: (word or None for silence, seconds)."""
    level = {v: k for k, v in WORDS.items()}
    parts = []
    for word, secs in plan:
        n = int(secs * SR)
        parts.append(np.full(n, level[word] if word else 0, dtype=np.int16))
    return np.concatenate(parts)


def _wav(samples: np.ndarray) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


class FeedingRecorder:
    """frames_since() over a signal released in steps, faster than real time."""

    def __init__(self, samples: np.ndarray, step: int = 1600) -> None:
        self._frames = [samples[i:i + step].reshape(-1, 1) for i in range(0, len(samples), step)]
        self._released = 0
        self._lock = threading.Lock()

    def release(self, n: int | None = None) -> None:
        with self._lock:
            self._released = len(self._frames) if n is None else min(self._released + n, len(self._frames))

    def frames_since(self, index: int):
        with self._lock:
            new = self._frames[index:self._released]
            return new, index + len(new)


def _session(rec, tr, **kw) -> StreamingSession:
    return StreamingSession(rec.frames_since, tr, vad=_Vad(_fake_vad_model), **kw)


def _feed_all(rec: FeedingRecorder, pace: float = 0.01) -> None:
    for _ in range(len(rec._frames)):
        rec.release(1)
        time.sleep(pace)


def _wait_for(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


PLAN = [(None, 0.3), ("alpha", 0.5), (None, 1.0), ("bravo", 0.5), (None, 1.0),
        ("charlie", 0.5), (None, 1.0), ("delta", 0.5)]


def test_every_word_comes_out_once_and_in_order_wherever_the_cuts_fall():
    sig = _signal(PLAN + [(None, 0.6)])
    rec, tr = FeedingRecorder(sig), FakeTranscriber()
    s = _session(rec, tr)
    s.start()
    _feed_all(rec)
    res = s.finish(_wav(sig))
    assert res.raw_text == "Alpha. Bravo. Charlie. Delta."
    assert res.chunks >= 3          # the pauses closed chunks while "recording"


def test_chunks_are_transcribed_before_release():
    sig = _signal(PLAN + [(None, 0.6)])
    rec, tr = FeedingRecorder(sig), FakeTranscriber()
    s = _session(rec, tr)
    s.start()
    _feed_all(rec)
    assert _wait_for(lambda: len(tr.calls) >= 3)
    calls_before_release = len(tr.calls)
    s.finish(_wav(sig))
    assert calls_before_release >= 3


def test_each_chunk_is_prompted_with_the_text_before_it():
    sig = _signal(PLAN + [(None, 0.6)])
    rec, tr = FeedingRecorder(sig), FakeTranscriber()
    s = _session(rec, tr, prompt_fn=lambda: "Vocab, Terms")
    s.start()
    _feed_all(rec)
    s.finish(_wav(sig))
    assert tr.calls[0]["previous"] == ""
    assert {"words": ["bravo"], "prompt": "Vocab, Terms", "previous": "Alpha."} in tr.calls
    assert all(c["prompt"] == "Vocab, Terms" for c in tr.calls)


def test_silence_after_the_last_cut_is_not_transcribed():
    sig = _signal(PLAN + [(None, 1.2)])
    rec, tr = FeedingRecorder(sig), FakeTranscriber()
    s = _session(rec, tr)
    s.start()
    _feed_all(rec)
    assert _wait_for(lambda: s._cut * WINDOW > len(sig) - SR)
    n_calls = len(tr.calls)
    res = s.finish(_wav(sig))
    assert len(tr.calls) == n_calls       # nothing transcribed after release
    assert res.final_transcribed is False
    assert res.raw_text.endswith("Delta.")


def test_a_word_still_being_said_at_release_is_transcribed_from_the_final_audio():
    # The reader never sees "echo": it arrives only in the recorder's final WAV.
    sig = _signal(PLAN + [(None, 0.6)])
    full = np.concatenate([sig, _signal([("echo", 0.4)])])
    rec, tr = FeedingRecorder(sig), FakeTranscriber()
    s = _session(rec, tr)
    s.start()
    _feed_all(rec)
    res = s.finish(_wav(full))
    assert res.final_transcribed is True
    assert res.raw_text == "Alpha. Bravo. Charlie. Delta. Echo."


def test_a_transcription_failure_surfaces_at_finish():
    sig = _signal(PLAN)
    rec, tr = FeedingRecorder(sig), FakeTranscriber(fail=True)
    s = _session(rec, tr)
    s.start()
    _feed_all(rec)
    with pytest.raises(StreamingFailed):
        s.finish(_wav(sig))


def test_a_vad_failure_surfaces_at_finish():
    def broken(_block):
        raise RuntimeError("onnx")

    sig = _signal(PLAN)
    rec, tr = FeedingRecorder(sig), FakeTranscriber()
    s = StreamingSession(rec.frames_since, tr, vad=_Vad(broken))
    s.start()
    _feed_all(rec)
    assert _wait_for(lambda: s.failed)
    with pytest.raises(StreamingFailed):
        s.finish(_wav(sig))


def test_final_audio_shorter_than_what_was_transcribed_is_refused():
    sig = _signal(PLAN + [(None, 0.6)])
    rec, tr = FeedingRecorder(sig), FakeTranscriber()
    s = _session(rec, tr)
    s.start()
    _feed_all(rec)
    assert _wait_for(lambda: len(tr.calls) >= 3)
    with pytest.raises(StreamingFailed):
        s.finish(_wav(sig[: SR // 2]))


def test_speech_ended_waits_for_the_minimum_tail_and_for_silence():
    rec = FeedingRecorder(_signal([("alpha", 0.5), (None, 0.7)]))
    s = _session(rec, FakeTranscriber())
    s.start()
    _feed_all(rec)
    assert _wait_for(lambda: len(s._vad.probs) >= 37)
    assert s.speech_ended(st.TAIL_MIN_S - 0.01) is False
    assert s.speech_ended(st.TAIL_MIN_S) is True
    s.abort()


def test_speech_ended_is_false_while_speaking():
    rec = FeedingRecorder(_signal([(None, 0.2), ("alpha", 1.0)]))
    s = _session(rec, FakeTranscriber())
    s.start()
    _feed_all(rec)
    assert _wait_for(lambda: len(s._vad.probs) >= 30)
    assert s.speech_ended(1.0) is False
    s.abort()


# ── sentence cleanup ───────────────────────────────────────────────────


def test_finished_sentences_are_cleaned_while_recording_and_used_at_release():
    seen: list[str] = []

    def cleaner(sentence):
        seen.append(sentence)
        return sentence.upper()

    sig = _signal(PLAN + [(None, 0.6)])
    rec, tr = FeedingRecorder(sig), FakeTranscriber()
    s = _session(rec, tr, cleaner=cleaner)
    s.start()
    _feed_all(rec)
    assert _wait_for(lambda: len(seen) >= 2)
    time.sleep(0.1)
    res = s.finish(_wav(sig))
    # Committed so far: Alpha, Bravo, Charlie. Charlie is the last committed
    # sentence and could still have grown, so only the first two were sent.
    assert {"Alpha.": "ALPHA.", "Bravo.": "BRAVO."}.items() <= res.cleaned.items()
    assert "Delta." not in res.cleaned
    # The last sentence could still have grown, so it was never sent.
    assert "Delta." not in seen


def test_a_cleanup_still_running_at_release_is_not_waited_for():
    gate = threading.Event()

    def slow(sentence):
        gate.wait(5)
        return sentence.upper()

    sig = _signal(PLAN + [(None, 0.6)])
    rec, tr = FeedingRecorder(sig), FakeTranscriber()
    s = _session(rec, tr, cleaner=slow)
    s.start()
    _feed_all(rec)
    assert _wait_for(lambda: len(tr.calls) >= 4)
    t0 = time.monotonic()
    res = s.finish(_wav(sig))
    took = time.monotonic() - t0
    gate.set()
    assert res.cleaned == {}
    assert res.cleaner_pending >= 1
    assert took < 1.0


def test_a_cleaner_that_raises_or_declines_leaves_the_sentence_alone():
    calls: list[str] = []

    def cleaner(sentence):
        calls.append(sentence)
        if sentence.startswith("Alpha"):
            raise RuntimeError("model down")
        return None

    sig = _signal(PLAN + [(None, 0.6)])
    rec, tr = FeedingRecorder(sig), FakeTranscriber()
    s = _session(rec, tr, cleaner=cleaner)
    s.start()
    _feed_all(rec)
    assert _wait_for(lambda: len(tr.calls) >= 4)
    assert _wait_for(lambda: len(calls) >= 2)
    time.sleep(0.1)
    assert s.finish(_wav(sig)).cleaned == {}


# ── preview ────────────────────────────────────────────────────────────


def test_preview_shows_committed_text_and_an_interim_tail():
    updates: list[tuple[str, str]] = []
    long_word = [(None, 0.3), ("alpha", 0.5), (None, 1.0), ("bravo", 1.6)]
    rec, tr = FeedingRecorder(_signal(long_word)), FakeTranscriber()
    s = _session(rec, tr, on_preview=lambda c, t: updates.append((c, t)),
                 display=lambda x: x.upper())
    s.start()
    _feed_all(rec, pace=0.03)
    assert _wait_for(lambda: any(t == "Bravo." for _, t in updates))
    assert ("ALPHA.", "Bravo.") in updates
    s.abort()


def test_no_interim_transcription_without_a_preview():
    long_word = [(None, 0.3), ("alpha", 2.0)]
    rec, tr = FeedingRecorder(_signal(long_word)), FakeTranscriber()
    s = _session(rec, tr)
    s.start()
    _feed_all(rec, pace=0.03)
    time.sleep(0.2)
    assert tr.calls == []
    s.abort()


def test_a_short_final_pause_is_speculated_so_release_transcribes_nothing():
    # 0.5 s after the last word: long enough to speculate, too short to commit.
    sig = _signal(PLAN + [(None, 0.5)])
    rec, tr = FeedingRecorder(sig), FakeTranscriber()
    s = _session(rec, tr)
    s.start()
    _feed_all(rec)
    assert _wait_for(lambda: s._spec is not None and s._spec[2].endswith("Delta."))
    n_calls = len(tr.calls)
    res = s.finish(_wav(sig))
    assert len(tr.calls) == n_calls
    assert res.final_transcribed is False
    assert res.raw_text == "Alpha. Bravo. Charlie. Delta."


def test_a_speculation_is_dropped_when_the_speaker_goes_on():
    plan = [(None, 0.3), ("alpha", 0.5), (None, 0.45), ("bravo", 0.5), (None, 0.3)]
    sig = _signal(plan)
    rec, tr = FeedingRecorder(sig), FakeTranscriber()
    s = _session(rec, tr)
    s.start()
    _feed_all(rec)
    res = s.finish(_wav(sig))
    assert res.raw_text == "Alpha. Bravo."
    assert res.chunks == 1                 # one chunk, transcribed with both words
    assert tr.calls[-1]["words"] == ["alpha", "bravo"]


# ── release (2026-11-28) ───────────────────────────────────────────────


_LONG_WORD = [(None, 0.3), ("alpha", 0.5), (None, 1.0), ("bravo", 0.5), (None, 1.0),
              ("charlie", 2.0)]


def _run_recording_kinds(release_first: bool) -> tuple[list[str], list[str]]:
    """Feed a dictation with a long last word; return (job kinds run, sentences cleaned)."""
    seen: list[str] = []
    kinds: list[str] = []
    rec, tr = FeedingRecorder(_signal(_LONG_WORD)), FakeTranscriber()
    s = _session(rec, tr, cleaner=lambda x: seen.append(x) or x, on_preview=lambda c, t: None)
    real = s._run_job

    def recording(job):
        kinds.append(job.kind)
        return real(job)

    s._run_job = recording
    s.start()
    if release_first:
        s.release()
    _feed_all(rec, pace=0.03)
    time.sleep(0.3)
    s.finish(_wav(_signal(_LONG_WORD)))
    return kinds, seen


def test_without_release_the_same_dictation_runs_preview_passes_and_cleanups():
    # The control for the test below: this input does produce both.
    kinds, seen = _run_recording_kinds(release_first=False)
    assert "interim" in kinds
    assert seen


def test_after_release_no_preview_pass_and_no_cleanup_starts():
    kinds, seen = _run_recording_kinds(release_first=True)
    assert "interim" not in kinds           # no preview pass after release
    assert "chunk" in kinds                 # chunks still transcribe
    assert seen == []                       # no model call after release


def test_a_cleanup_back_within_the_budget_is_used_and_a_slow_one_is_capped():
    def cleaner(sentence):
        time.sleep(0.05 if sentence.startswith("Alpha") else 3.0)
        return sentence.upper()

    sig = _signal(PLAN + [(None, 0.6)])
    rec, tr = FeedingRecorder(sig), FakeTranscriber()
    s = _session(rec, tr, cleaner=cleaner)
    s.start()
    _feed_all(rec)
    assert _wait_for(lambda: len(tr.calls) >= 3)
    t0 = time.monotonic()
    res = s.finish(_wav(sig), cleaner_wait=0.2)
    took = time.monotonic() - t0
    assert res.cleaned.get("Alpha.") == "ALPHA."
    assert "Bravo." not in res.cleaned
    assert took < 0.2 + 0.5


def test_a_cleanup_queued_before_release_does_nothing_once_it_gets_a_worker():
    seen: list[str] = []
    rec, tr = FeedingRecorder(_signal(PLAN)), FakeTranscriber()
    s = _session(rec, tr, cleaner=lambda x: seen.append(x) or x)
    assert s._clean_unless_released("Alpha.") == "Alpha."
    s.release()
    assert s._clean_unless_released("Bravo.") is None
    assert seen == ["Alpha."]
