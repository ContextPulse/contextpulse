# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""Streaming transcription: transcribe a dictation in pieces while the key is held.

Without it, nothing is transcribed until the hotkey is released, so the wait
after release grows with the length of the dictation. With it, every pause the
speaker makes closes a chunk, and that chunk is transcribed in the background
while he goes on talking. At release only the audio after the last pause is
left, and often that is silence.

Nothing reaches the target app before release: the text is still pasted once,
whole. Optional extras, both fed from here:

- per-sentence cleanup: each finished sentence goes to a pluggable cleaner
  while recording continues. A sentence whose cleanup is not back by release
  pastes as the rule-cleaned text; the paste never waits for it.
- a live preview: interim text for the unfinished tail, shown on the overlay.

Pauses are found with the Silero VAD model that ships inside faster-whisper,
so no new dependency is involved.
"""

from __future__ import annotations

import io
import logging
import queue
import re
import threading
import time
import wave
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Protocol

import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000
WINDOW = 512                      # Silero scores 32 ms windows at 16 kHz
WINDOW_S = WINDOW / SAMPLE_RATE

SPEECH_PROB = 0.5                 # a window at or above this is speech
TAIL_SPEECH_PROB = 0.3            # the tail stays open for anything near speech
# Chunks are committed only at sentence-length pauses: a chunk cut at a
# comma-length pause loses the words after it as context, and the 2026-11-28
# benchmark measured that as errors at the seams ("thread" -> "threat"). A
# shorter pause starts a SPECULATIVE transcription of the open chunk instead;
# if the speaker then stops, that text is used at release, so the paste does
# not wait for it.
CUT_SILENCE_WINDOWS = 20          # 640 ms of non-speech commits a chunk
SPEC_SILENCE_WINDOWS = 12         # 384 ms starts a speculative transcription
CUT_PAD_WINDOWS = 6               # a cut sits 192 ms after the last speech
LEAD_PAD_WINDOWS = 6              # chunk audio starts 192 ms before its first speech
MIN_CHUNK_SPEECH_WINDOWS = 8      # ~0.25 s of speech before a pause closes a chunk
MIN_FINAL_SPEECH_WINDOWS = 2      # the part after the last cut is transcribed if it has this
MAX_CHUNK_WINDOWS = 625           # 20 s: a chunk this long is cut at a quiet window
FORCED_CUT_SEARCH_WINDOWS = 125   # ... found in its last 4 s, if one is below SPEECH_PROB
HARD_CHUNK_WINDOWS = 875          # 28 s: cut anyway, before Whisper's 30 s window

TAIL_MIN_S = 0.45                 # the tail after release is never shorter than this
TAIL_FALLBACK_S = 1.2             # with no VAD reading, the old 0.7 s + 0.5 s tail
TAIL_SILENCE_WINDOWS = 16         # and ends after 512 ms with no speech

INTERIM_MIN_NEW_S = 0.7           # preview: re-transcribe the tail after this much new audio
# After release the paste waits at most this long for sentence cleanups still
# in flight; a cleanup not back by then pastes as the rule-cleaned sentence.
CLEANER_WAIT_S = 0.2
POLL_S = 0.05


class SentenceCleaner(Protocol):
    """Cleans one finished sentence. Returns the cleaned text, or None to keep it.

    The slot the cleanup study's winner drops into. It runs on a worker
    thread while the speaker is still talking and may be slow; a result that
    is not back at release is not waited for.
    """

    def __call__(self, sentence: str) -> str | None: ...


# ── Pure logic (unit-tested without audio or models) ──────────────────


def plan_cut(probs: np.ndarray, start: int, silence: int = CUT_SILENCE_WINDOWS) -> int | None:
    """Where to close the chunk that begins at window *start*, or None to wait.

    *probs* holds one speech probability per window from the start of the
    recording. A chunk closes at a pause: CUT_SILENCE_WINDOWS of non-speech
    after at least MIN_CHUNK_SPEECH_WINDOWS of speech, the cut placed
    CUT_PAD_WINDOWS after the last speech so no word is split. A chunk that
    runs past MAX_CHUNK_WINDOWS without a pause is cut at its quietest window.
    """
    n = len(probs)
    pending = probs[start:n]
    if len(pending) == 0:
        return None
    speech = np.flatnonzero(pending >= SPEECH_PROB)
    # The FIRST qualifying pause, not the last: when the reader falls behind
    # (a slow poll) several pauses can arrive at once, and each must close
    # its own chunk or the chunks grow back towards the whole clip.
    nxt = np.append(speech[1:], len(pending))
    for k in range(MIN_CHUNK_SPEECH_WINDOWS - 1, len(speech)):
        if nxt[k] - speech[k] - 1 >= silence:
            return min(start + int(speech[k]) + 1 + CUT_PAD_WINDOWS, n)
    if len(pending) >= MAX_CHUNK_WINDOWS:
        # No pause in 20 s. Cut at the quietest recent window, but only if it
        # is not speech: a cut inside a word splits it between two decodes.
        lo = max(start + 1, n - FORCED_CUT_SEARCH_WINDOWS)
        quiet = lo + int(np.argmin(probs[lo:n]))
        if probs[quiet] < SPEECH_PROB or len(pending) >= HARD_CHUNK_WINDOWS:
            return quiet + 1
    return None


def speech_windows(probs: np.ndarray, start: int, end: int, threshold: float = SPEECH_PROB) -> int:
    return int(np.count_nonzero(probs[start:end] >= threshold))


def chunk_bounds(probs: np.ndarray, start: int, end: int) -> tuple[int, int]:
    """Window span to transcribe for chunk [start, end): leading silence trimmed."""
    speech = np.flatnonzero(probs[start:end] >= SPEECH_PROB)
    if len(speech) == 0:
        return start, end
    return max(start, start + int(speech[0]) - LEAD_PAD_WINDOWS), end


def trailing_silence_windows(probs: np.ndarray, threshold: float = TAIL_SPEECH_PROB) -> int:
    """How many windows at the end of the recording are clear of speech."""
    near = np.flatnonzero(probs >= threshold)
    return len(probs) if len(near) == 0 else len(probs) - 1 - int(near[-1])


def join_chunks(texts: list[str]) -> str:
    """Join chunk transcripts into one dictation.

    Whisper ends most chunks with a full stop, including ones the speaker
    paused inside of. When the next chunk starts in lower case the sentence
    went on, so that stop is dropped.
    """
    out = ""
    for t in texts:
        t = " ".join(t.split())
        if not t:
            continue
        # The whole first word lower case ("and"), not a name like "iPhone";
        # one full stop, never an ellipsis.
        if (out and t.split()[0].islower() and out.endswith(".")
                and not out.endswith("..")):
            out = out[:-1]
        out = f"{out} {t}" if out else t
    return out


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def split_sentences(text: str) -> list[str]:
    """Sentences of *text*. " ".join(result) equals the whitespace-normalised text."""
    norm = " ".join(text.split())
    return [s for s in _SENTENCE_END.split(norm) if s] if norm else []


def assemble(sentences: list[str], cleaned: dict[str, str], fallback: Callable[[str], str]) -> tuple[str, int]:
    """The paste text: each sentence's cleaned version if it is back, else fallback(sentence).

    Returns (text, number of sentences that used the cleaned version).
    """
    parts: list[str] = []
    used = 0
    for s in sentences:
        c = cleaned.get(s)
        if c:
            parts.append(c)
            used += 1
        else:
            parts.append(fallback(s))
    return " ".join(p for p in parts if p), used


def wav_to_samples(wav_bytes: bytes) -> np.ndarray:
    """int16 mono samples from the recorder's WAV bytes."""
    if not wav_bytes:
        return np.zeros(0, dtype=np.int16)
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        return np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).copy()


# ── VAD ───────────────────────────────────────────────────────────────


class _Vad:
    """Speech probability per window, scored incrementally as audio arrives."""

    def __init__(self, model: Callable[[np.ndarray], np.ndarray] | None = None) -> None:
        if model is None:
            from faster_whisper.vad import get_vad_model
            model = get_vad_model()
        self._model = model
        self._probs = np.zeros(0, dtype=np.float32)

    @property
    def probs(self) -> np.ndarray:
        return self._probs

    def score(self, samples: np.ndarray, *, final: bool = False) -> np.ndarray:
        """Score every complete window of *samples* not yet scored; with final, the partial one too."""
        done = len(self._probs) * WINDOW
        avail = len(samples) - done
        if avail <= 0:
            return self._probs
        n_full = avail // WINDOW
        take = n_full * WINDOW
        if final and avail > take:
            take = (n_full + 1) * WINDOW
        if take == 0:
            return self._probs
        block = samples[done:done + take].astype(np.float32) / 32768.0
        if len(block) < take:
            block = np.pad(block, (0, take - len(block)))
        # The Silero wrapper writes into its input, so it gets its own copy.
        out = np.asarray(self._model(block.copy()), dtype=np.float32).reshape(-1)
        self._probs = np.concatenate([self._probs, out])
        return self._probs


# ── The session ───────────────────────────────────────────────────────


class StreamingFailed(RuntimeError):
    """The streamed transcript cannot be trusted; transcribe the whole clip instead."""


@dataclass
class StreamResult:
    raw_text: str
    chunks: int
    final_transcribed: bool
    sentences: list[str] = field(default_factory=list)
    cleaned: dict[str, str] = field(default_factory=dict)
    cleaner_pending: int = 0


@dataclass
class _Job:
    start: int          # sample offsets
    end: int
    kind: str = "chunk"  # chunk | spec | interim | final
    # final only: the speculative span whose text may stand in for this job
    reuse: tuple[int, int] | None = None


class StreamingSession:
    """Transcribes one dictation in pieces while it is being recorded.

    Two threads: a light one that reads the recorder, scores VAD and decides
    cuts, and one that runs Whisper on the chunks in order. A third pool runs
    the sentence cleaner when one is given. Every failure is recorded and
    turns into StreamingFailed at finish(), so the caller falls back to the
    whole-clip path instead of pasting a partial transcript.
    """

    def __init__(
        self,
        read_frames: Callable[[int], tuple[list[np.ndarray], int]],
        transcribe: Callable[..., str],
        *,
        prompt_fn: Callable[[], str] | None = None,
        prepare: Callable[[str], str] = lambda t: t,
        cleaner: SentenceCleaner | None = None,
        display: Callable[[str], str] | None = None,
        on_preview: Callable[[str, str], None] | None = None,
        vad: _Vad | None = None,
    ) -> None:
        self._read_frames = read_frames
        self._transcribe = transcribe
        self._prompt_fn = prompt_fn
        self._prepare = prepare
        self._cleaner = cleaner
        self._display = display or (lambda s: s)
        self._on_preview = on_preview
        self._vad = vad
        self._lock = threading.Lock()
        self._buf = np.zeros(SAMPLE_RATE * 30, dtype=np.int16)
        self._n = 0
        self._frame_idx = 0
        self._cut = 0                    # window index where the open chunk starts
        self._texts: list[str] = []
        self._tail_text = ""
        self._last_interim_n = 0
        self._spec: tuple[int, int, str] | None = None   # (start, end, text)
        self._spec_requested: int | None = None          # cut window last speculated
        self._prompt: str | None = None
        self._jobs: queue.Queue[_Job | None] = queue.Queue()
        self._stop = threading.Event()
        self._finishing = threading.Event()
        # Set at key release: no new preview pass and no new cleanup starts
        # after it, so nothing the paste might wait on is begun after release.
        self._released = threading.Event()
        self._error: BaseException | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._futures: dict[str, Future] = {}
        # Preview snapshots come from the worker and the cleaner pool; one at
        # a time, so an older snapshot is never posted after a newer one.
        self._preview_lock = threading.Lock()
        self._final_reused = False
        self._reader = threading.Thread(target=self._read_loop, name="cp-stream-read", daemon=True)
        self._worker = threading.Thread(target=self._work_loop, name="cp-stream-asr", daemon=True)

    # lifecycle ---------------------------------------------------------

    def start(self) -> None:
        self._reader.start()
        self._worker.start()

    def release(self) -> None:
        """The hotkey came up. Start no more preview passes or sentence cleanups.

        Recording may go on for the tail; chunks still transcribe. Called by
        finish() too, so a caller that never calls it loses nothing.
        """
        self._released.set()

    @property
    def failed(self) -> bool:
        return self._error is not None

    def speech_ended(self, tail_elapsed: float) -> bool:
        """Tail predicate for Recorder.stop_when(): no speech for TAIL_SILENCE_WINDOWS.

        Before VAD has its first reading, or after a failure, this answers
        False and the recorder's max tail applies.
        """
        if tail_elapsed < TAIL_MIN_S:
            return False
        with self._lock:
            probs = self._vad.probs if self._vad is not None else None
        if self.failed or probs is None or len(probs) == 0:
            return tail_elapsed >= TAIL_FALLBACK_S
        return trailing_silence_windows(probs) >= TAIL_SILENCE_WINDOWS

    def finish(self, wav_bytes: bytes, timeout: float = 30.0,
               cleaner_wait: float = CLEANER_WAIT_S) -> StreamResult:
        """Stop reading, transcribe what is left, and return the whole dictation.

        *wav_bytes* is the recorder's final audio and is authoritative: the
        part after the last cut is taken from it, not from what the reader
        happened to see. Raises StreamingFailed if anything went wrong.
        Sentence cleanups still running get at most *cleaner_wait* seconds.
        """
        self.release()
        self._stop.set()
        self._reader.join(timeout=2.0)
        if self._error is not None:
            self.abort()
            raise StreamingFailed(f"streaming reader failed: {self._error!r}") from self._error
        samples = wav_to_samples(wav_bytes)
        if len(samples) < self._n_committed_samples():
            self.abort()
            raise StreamingFailed("final audio is shorter than the chunks already transcribed")
        final_job: _Job | None = None
        with self._lock:
            try:
                if self._vad is None:
                    self._vad = _Vad()
                probs = self._vad.score(samples, final=True)
            except Exception as exc:  # noqa: BLE001 -- recorded, raised below
                self._error = exc
                probs = None
            if probs is not None:
                start_w = self._cut
                end_w = len(probs)
                if speech_windows(probs, start_w, end_w) >= MIN_FINAL_SPEECH_WINDOWS:
                    lo, _ = chunk_bounds(probs, start_w, end_w)
                    spec_cut = plan_cut(probs, start_w, SPEC_SILENCE_WINDOWS)
                    reuse = None
                    if spec_cut is not None and speech_windows(
                            probs, spec_cut, end_w) < MIN_FINAL_SPEECH_WINDOWS:
                        reuse = (lo * WINDOW, spec_cut * WINDOW)
                    final_job = _Job(lo * WINDOW, len(samples), kind="final", reuse=reuse)
            self._buf = samples
            self._n = len(samples)
        if self._error is not None:
            self.abort()
            raise StreamingFailed(f"streaming VAD failed: {self._error!r}") from self._error
        self._finishing.set()
        if final_job is not None:
            self._jobs.put(final_job)
        self._jobs.put(None)
        self._worker.join(timeout=timeout)
        if self._worker.is_alive():
            self.abort()
            raise StreamingFailed("streaming transcription did not finish in time")
        if self._error is not None:
            self.abort()
            raise StreamingFailed(f"streaming transcription failed: {self._error!r}") from self._error
        raw = join_chunks(self._texts)
        sentences = split_sentences(self._prepare(raw)) if raw else []
        self._wait_cleanups(sentences, cleaner_wait)
        cleaned, pending = self._ready_cleanups(sentences)
        self._shutdown()
        tail = ("skipped (no speech)" if final_job is None
                else "speculated" if self._final_reused else "transcribed")
        logger.info(
            "Streamed dictation: %d chunk(s), tail %s, %d of %d sentence(s) cleaned in time",
            len(self._texts), tail, len(cleaned), len(sentences),
        )
        return StreamResult(raw_text=raw, chunks=len(self._texts),
                            final_transcribed=final_job is not None and not self._final_reused,
                            sentences=sentences,
                            cleaned=cleaned, cleaner_pending=pending)

    def abort(self) -> None:
        """Stop both threads without producing a result; queued chunks are dropped."""
        self._stop.set()
        self._finishing.set()
        while True:
            try:
                self._jobs.get_nowait()
            except queue.Empty:
                break
        self._jobs.put(None)
        self._shutdown()

    def _shutdown(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)

    # reader ------------------------------------------------------------

    def _n_committed_samples(self) -> int:
        return self._cut * WINDOW

    def _append(self, frames: list[np.ndarray]) -> None:
        add = sum(len(f) for f in frames)
        if add == 0:
            return
        if self._n + add > len(self._buf):
            grown = np.zeros(max(len(self._buf) * 2, self._n + add), dtype=np.int16)
            grown[: self._n] = self._buf[: self._n]
            self._buf = grown
        for f in frames:
            flat = f.reshape(-1)
            self._buf[self._n: self._n + len(flat)] = flat
            self._n += len(flat)

    def _read_loop(self) -> None:
        try:
            if self._vad is None:
                self._vad = _Vad()
            while not self._stop.is_set():
                frames, self._frame_idx = self._read_frames(self._frame_idx)
                with self._lock:
                    self._append(frames)
                    probs = self._vad.score(self._buf[: self._n])
                    while (cut := plan_cut(probs, self._cut)) is not None:
                        lo, hi = chunk_bounds(probs, self._cut, cut)
                        has_speech = speech_windows(probs, self._cut, cut) >= MIN_FINAL_SPEECH_WINDOWS
                        self._cut = cut
                        if has_speech:   # a forced cut over silence: nothing to say
                            self._jobs.put(_Job(lo * WINDOW, hi * WINDOW))
                    spec = plan_cut(probs, self._cut, SPEC_SILENCE_WINDOWS)
                    if spec is not None and spec != self._spec_requested:
                        self._spec_requested = spec
                        lo, hi = chunk_bounds(probs, self._cut, spec)
                        self._jobs.put(_Job(lo * WINDOW, hi * WINDOW, kind="spec"))
                time.sleep(POLL_S)
        except Exception as exc:  # noqa: BLE001 -- surfaced by finish()
            logger.exception("Streaming reader failed; this dictation will be transcribed whole")
            self._error = exc

    # worker ------------------------------------------------------------

    def _work_loop(self) -> None:
        try:
            while True:
                try:
                    job = self._jobs.get(timeout=POLL_S)
                except queue.Empty:
                    if not self._finishing.is_set() and self._on_preview is not None:
                        self._maybe_interim()
                    continue
                if job is None:
                    return
                self._run_job(job)
        except Exception as exc:  # noqa: BLE001 -- surfaced by finish()
            logger.exception("Streaming transcription failed; this dictation will be transcribed whole")
            self._error = exc

    def _prompt_text(self) -> str:
        if self._prompt is None:
            try:
                self._prompt = self._prompt_fn() if self._prompt_fn else ""
            except Exception:
                logger.debug("Streaming prompt build failed (non-fatal)", exc_info=True)
                self._prompt = ""
        return self._prompt

    def _audio(self, start: int, end: int) -> np.ndarray:
        with self._lock:
            return self._buf[start:end].astype(np.float32) / 32768.0

    def _run_job(self, job: _Job) -> None:
        spec = self._spec
        span = (job.start, job.end) if job.kind == "chunk" else job.reuse
        if spec is not None and span is not None and spec[:2] == span:
            # Same audio, same earlier text: the speculation is the answer.
            text = spec[2]
            if job.kind == "final":
                self._final_reused = True
        else:
            text = self._transcribe(
                self._audio(job.start, job.end),
                initial_prompt=self._prompt_text(),
                previous_text=join_chunks(self._texts),
            )
        if job.kind == "spec":
            self._spec = (job.start, job.end, text)
            self._tail_text = text
        elif job.kind == "interim":
            self._tail_text = text
        else:
            self._texts.append(text)
            self._tail_text = ""
            self._last_interim_n = job.end
            self._queue_cleanups()
        self._preview()

    def _maybe_interim(self) -> None:
        if self._released.is_set():
            return
        with self._lock:
            start = self._cut * WINDOW
            n = self._n
            probs = self._vad.probs if self._vad is not None else np.zeros(0)
            has_speech = speech_windows(probs, self._cut, len(probs)) >= MIN_CHUNK_SPEECH_WINDOWS
            # In a pause the speculative pass already covers the open chunk.
            paused = trailing_silence_windows(probs, SPEECH_PROB) >= SPEC_SILENCE_WINDOWS
        if self._released.is_set() or not has_speech or paused or (n - max(self._last_interim_n, start)) < INTERIM_MIN_NEW_S * SAMPLE_RATE:
            return
        self._last_interim_n = n
        self._run_job(_Job(start, n, kind="interim"))

    # cleanup -----------------------------------------------------------

    def _queue_cleanups(self) -> None:
        """Send every finished sentence to the cleaner. The last one may still grow."""
        if self._cleaner is None or self._released.is_set():
            return
        sentences = split_sentences(self._prepare(join_chunks(self._texts)))
        for s in sentences[:-1]:
            if s in self._futures:
                continue
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="cp-stream-clean")
            fut = self._pool.submit(self._clean_unless_released, s)
            fut.add_done_callback(lambda _f: self._preview())
            self._futures[s] = fut

    def _clean_unless_released(self, sentence: str) -> str | None:
        """Run the cleaner, unless the key came up while this waited for a worker."""
        if self._released.is_set() or self._cleaner is None:
            return None
        return self._cleaner(sentence)

    def _wait_cleanups(self, sentences: list[str], budget: float) -> None:
        """Give cleanups in flight for these sentences up to *budget* seconds, together."""
        pending = [f for s in sentences if (f := self._futures.get(s)) is not None and not f.done()]
        if pending and budget > 0:
            wait(pending, timeout=budget)

    def _ready_cleanups(self, sentences: list[str]) -> tuple[dict[str, str], int]:
        ready: dict[str, str] = {}
        pending = 0
        for s in sentences:
            fut = self._futures.get(s)
            if fut is None:
                continue
            if not fut.done():
                pending += 1
                continue
            try:
                out = fut.result()
            except Exception:  # noqa: BLE001 -- a failed cleanup pastes the rule text
                logger.warning("Sentence cleanup failed; using the rule-cleaned sentence", exc_info=True)
                continue
            if out:
                ready[s] = out
        return ready, pending

    # preview -----------------------------------------------------------

    def _preview(self) -> None:
        if self._on_preview is None or self._finishing.is_set():
            return
        with self._preview_lock:
            self._preview_locked()

    def _preview_locked(self) -> None:
        try:
            sentences = split_sentences(self._prepare(join_chunks(self._texts)))
            cleaned, _ = self._ready_cleanups(sentences)
            done, _ = assemble(sentences, cleaned, self._display)
            self._on_preview(done, " ".join(self._tail_text.split()))
        except Exception:
            logger.debug("Preview update failed (non-fatal)", exc_info=True)
