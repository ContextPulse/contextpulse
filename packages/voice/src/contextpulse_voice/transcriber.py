# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""Transcription module — converts audio to text via local Whisper or cloud APIs.

Whisper transcription backend (local and cloud).
Supports two local backends:
  - ctranslate2 (faster-whisper) — Windows/Linux, CUDA or CPU
  - mlx-whisper — macOS Apple Silicon (Metal acceleration)
"""

import difflib
import io
import logging
import re
import sys
from abc import ABC, abstractmethod

logger = logging.getLogger(__name__)


class Transcriber(ABC):
    """Base transcriber interface."""

    @abstractmethod
    def transcribe(self, wav_bytes: bytes, **kwargs) -> str:
        """Transcribe WAV audio bytes to text."""
        ...



# Quality filters are DISABLED for dictation — they silently drop segments
# and cause sentence truncation.  Only no_speech_threshold is kept at 0.95
# to filter out pure silence.  log_prob_threshold is retained for logging
# only (see below for why it is not a usable signal).  compression_ratio_
# threshold IS enforced, but post-transcription and per-segment rather than
# inside Whisper (see _segment_is_degenerate and its call sites).
#
# Each profile is: (log_prob_threshold, no_speech_threshold, compression_ratio_threshold)
_MODEL_THRESHOLDS: dict[str, tuple[float, float, float]] = {
    "tiny":      (-1.5, 0.8, 3.0),
    "base":      (-2.0, 0.85, 3.5),
    "small":     (-3.0, 0.95, 5.0),
    "medium":    (-3.0, 0.95, 5.0),
    "large-v3":  (-3.5, 0.98, 6.0),
}
_DEFAULT_THRESHOLDS = (-3.0, 0.95, 5.0)


_WHISPER_RATE = 16000


def _pcm_wav_samples(data: bytes):
    """16-bit PCM WAV bytes as float32 mono samples at 16 kHz, else None.

    Decoded here rather than by faster-whisper's decode_audio(), which goes
    through PyAV: faster-whisper 1.2.1 passes av.open() a keyword PyAV 19
    removed (TypeError on every clip of a fresh install). The recorder only
    writes 16-bit PCM WAV; any other input returns None and still goes to PyAV.
    """
    import wave

    import numpy as np

    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            if w.getsampwidth() != 2 or w.getcomptype() != "NONE":
                return None
            channels, rate = w.getnchannels(), w.getframerate()
            frames = w.readframes(w.getnframes())
    except (wave.Error, EOFError):
        return None
    pcm = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        pcm = pcm[: len(pcm) - len(pcm) % channels].reshape(-1, channels).mean(axis=1)
    if rate != _WHISPER_RATE and len(pcm):
        n = int(round(len(pcm) * _WHISPER_RATE / rate))
        pcm = np.interp(np.linspace(0, len(pcm) - 1, n), np.arange(len(pcm)), pcm)
    return pcm.astype(np.float32)


def _segment_is_degenerate(compression_ratio: float, compression_ratio_threshold: float) -> bool:
    """True if a single segment's compression_ratio marks it as a
    repetition-runaway (Whisper hallucinating a repeated token/phrase)
    rather than real speech.

    Filtering is per-segment, not whole-transcript: real dictation can
    contain one degenerate segment alongside entirely legitimate ones in
    the same clip (evidence below), so an all-or-nothing reject would
    discard real speech -- exactly the truncation failure the disabled
    Whisper-internal filters exist to avoid.

    log_prob is NOT used as a signal here: a 2026-08-21 incident segment
    logged avg_logprob=-0.06 (the HIGHEST confidence of the whole session)
    while genuinely repeating "Shading, Shading, Shading, ...".  Whisper is
    highly confident in its own repetition loops. compression_ratio is the
    only discriminator with a clean separation in observed data:
      - Degenerate segments: cr=18.6, cr=19.5 ("GIF, GIF, GIF...",
        "Shading, Shading, Shading...")
      - Legitimate dictation, full sessions: cr in ~0.6-1.5
    The existing per-model profile threshold (5.0 for 'small') sits
    comfortably in that gap, so no separate constant is needed.
    """
    return compression_ratio > compression_ratio_threshold


# On the retry pass a segment this likely to be non-speech is discarded.
# 0.6 is Whisper's own default. Measured 2026-11-25 on the 'small' model with
# no prompt: silence, hiss, hum and noise clips gave 0.83-0.92. The first pass
# cannot use it: with the vocabulary prompt attached the same clips score
# 0.43-0.85.
_RETRY_NO_SPEECH_THRESHOLD = 0.6

# Letters-and-digits similarity at which two passes are the same dictation.
# "PDF, OneDrive." against "PDF OneDrive" is 1.0; an echo against unrelated
# speech is well under half.
_SAME_WORDS_RATIO = 0.6


def _letters(text: str) -> str:
    return "".join(c for c in text.lower() if c.isalnum())


def _is_prompt_echo(text: str, initial_prompt: str) -> bool:
    """True if *text* is the vocabulary prompt handed back, not speech.

    Over a clip with no speech Whisper returns the prompt's own comma-separated
    list ("API, API, CSV, SDK, ACE, PDF"). Nothing else about it is abnormal:
    reproduced at compression_ratio 0.5-3.1 and avg_logprob -0.23, so
    _segment_is_degenerate passes it and it was pasted.

    Compares whole comma-separated terms, so a sentence that merely names
    prompt terms does not match. Half is enough because echoes garble some
    terms. A match is not proof: a user can dictate "PDF, OneDrive". The retry
    decides, and keeps this text when it hears roughly the same words.
    """
    prompt_terms = {t.strip(" .").lower() for t in initial_prompt.split(",")} - {""}
    terms = [t for t in (p.strip(" .").lower() for p in text.split(",")) if t]
    if not prompt_terms or not terms:
        return False
    return sum(t in prompt_terms for t in terms) * 2 >= len(terms)


# How much of the earlier chunks' text goes into a streamed chunk's prompt.
# faster-whisper keeps the END of an over-long prompt, so the vocabulary goes
# first and this text last.
_PREVIOUS_TEXT_CHARS = 400


def _prompt_with_previous(initial_prompt: str, previous_text: str) -> str:
    """The vocabulary prompt followed by the tail of what was already said."""
    prev = " ".join(previous_text.split())
    if len(prev) > _PREVIOUS_TEXT_CHARS:
        prev = prev[-_PREVIOUS_TEXT_CHARS:]
        prev = prev[prev.find(" ") + 1:] if " " in prev else prev
    return " ".join(p for p in (initial_prompt.strip(), prev) if p)


def _repeats_previous(text: str, previous_text: str) -> bool:
    """True if a streamed chunk is the earlier text handed back, not new speech.

    With the earlier chunks in the prompt, Whisper can return the end of that
    prompt over a chunk with little speech in it. As with the vocabulary echo,
    a match is only a reason to retry without the prompt: a speaker can repeat
    himself, and the retry keeps the text when it hears the same words.
    """
    new = _letters(text)
    if len(new) < 8 or not previous_text:
        return False
    return new in _letters(previous_text[-(len(text) * 2 + 80):])


# voice_language: "" = detect on the first clip, then reuse the language detected
# with at least this confidence (per-clip detection cost ~0.75 s, benchmark
# 2026-11-27); "auto" = detect every clip; a Whisper code ("en") = always that.
_LATCH_MIN_PROB = 0.8
# A streamed chunk shorter than this never sets the latched language.
_LATCH_MIN_SAMPLES = 2 * 16000
_LANGUAGE_CODE = re.compile(r"^[a-z]{2,3}$")


def _normalize_language(value: str | None) -> str:
    """'', 'auto' or a lower-case Whisper language code; anything else becomes ''."""
    v = (value or "").strip().lower()
    if v in ("", "auto") or _LANGUAGE_CODE.match(v):
        return v
    logger.warning("voice_language %r is not a language code; detecting once instead", value)
    return ""


class LocalTranscriber(Transcriber):
    """Transcribes audio using a local Whisper model (no API cost).

    Backend is chosen automatically:
      - macOS Apple Silicon → mlx-whisper (Metal acceleration)
      - Everything else → faster-whisper / ctranslate2

    First call downloads the model (~1.5GB for medium). Subsequent calls are instant.
    """

    def __init__(
        self, model_size: str = "base", device: str = "cpu", language: str = ""
    ) -> None:
        self._model_size = model_size
        self._language_setting = _normalize_language(language)
        self._latched_language: str | None = None
        self._thresholds = _MODEL_THRESHOLDS.get(model_size, _DEFAULT_THRESHOLDS)
        _, no_speech_threshold, compression_ratio_threshold = self._thresholds
        logger.info(
            "Whisper '%s' profile: no_speech_threshold=%.2f enforced by Whisper; "
            "log_prob filtering disabled (would truncate real speech); "
            "compression_ratio_threshold=%.1f enforced per-segment AFTER "
            "transcription (drops individual degenerate segments, not the "
            "whole transcript) rather than inside Whisper",
            model_size, no_speech_threshold, compression_ratio_threshold,
        )
        import platform

        if sys.platform == "darwin" and platform.machine() == "arm64":
            self._backend = "mlx"
            try:
                import mlx_whisper
            except ImportError as e:
                raise RuntimeError(
                    "mlx-whisper is required for voice transcription on Apple Silicon "
                    "but is not installed. Install it with: "
                    'pip install -e "packages/voice[macos]"'
                ) from e
            self._mlx_whisper = mlx_whisper
            # Map model sizes to HuggingFace repos
            model_map = {
                "base": "mlx-community/whisper-base",
                "small": "mlx-community/whisper-small",
                "medium": "mlx-community/whisper-medium",
                "large-v3": "mlx-community/whisper-large-v3-turbo",
            }
            self._mlx_model = model_map.get(model_size, f"mlx-community/whisper-{model_size}")
            logger.info("Using mlx-whisper with model %s", self._mlx_model)
        else:
            self._backend = "ctranslate2"
            from contextpulse_core._thread_caps import get_whisper_cap
            from faster_whisper import WhisperModel

            from contextpulse_voice.model_manager import get_model_path

            model_path = get_model_path(model_size)
            cpu_threads = get_whisper_cap()
            logger.info(
                "Loading Whisper '%s' model (path: %s, cpu_threads=%d)...",
                model_size, model_path, cpu_threads,
            )
            # cpu_threads sizes ctranslate2's intra-op pool; num_workers=1
            # keeps the inter-op (batch parallelism) pool at a single worker
            # since ContextPulse only ever transcribes one clip at a time.
            # Without these, ctranslate2 allocates ~cpu_count() workers per
            # pool which was the dominant contributor to a 163-thread daemon
            # baseline (incident: 2026-04-29).
            #
            # This reads get_whisper_cap() (default 6), NOT get_cap()
            # (default 2). Transcription is the only user-visible latency
            # path in the daemon and it was sharing the number chosen to
            # bound four libraries' IDLE pools: measured 2026-09-20 on a real
            # 75s clip, that cost 8.74s vs 6.32s median-of-3, a 28% tax paid
            # on every dictation to save 8 threads. The idle pools are
            # unchanged at 2 -- get_whisper_cap() is never written into
            # OMP_NUM_THREADS et al.
            self.model = WhisperModel(
                model_path,
                device=device,
                compute_type="int8",
                cpu_threads=cpu_threads,
                num_workers=1,
            )
            logger.info("Whisper model loaded")

    @property
    def supports_streaming(self) -> bool:
        """Whether transcribe_samples() works: the faster-whisper backend only."""
        return self._backend == "ctranslate2"

    def transcribe_samples(
        self, samples, *, initial_prompt: str = "", previous_text: str = "", beam_size: int = 1,
    ) -> str:
        """Transcribe one streamed chunk: float32 mono samples at 16 kHz.

        *previous_text* is what the earlier chunks of the same dictation said.
        It goes into the prompt after the vocabulary so the chunks join up
        (capitalisation, punctuation, spelling of names). The retry rules are
        those of transcribe(), plus a retry when the chunk only repeats the
        earlier text.
        """
        if not self.supports_streaming:
            raise RuntimeError("streamed chunks need the faster-whisper backend")
        if samples is None or len(samples) == 0:
            return ""
        prompt = _prompt_with_previous(initial_prompt, previous_text)
        # A short chunk is a weak language sample; it must not set the
        # language every later dictation uses (see _remember_language).
        text, dropped = self._run_ctranslate2(
            samples, beam_size=beam_size, initial_prompt=prompt,
            latch=len(samples) >= _LATCH_MIN_SAMPLES,
        )
        echoed = _is_prompt_echo(text, initial_prompt) or _repeats_previous(text, previous_text)
        if not dropped and not echoed:
            return text
        return self._retry_without_prompt(
            samples, beam_size=beam_size, first_text=text, echoed=echoed,
        )

    def transcribe(
        self, wav_bytes: bytes, beam_size: int = 1, initial_prompt: str = "",
    ) -> str:
        if not wav_bytes:
            return ""

        if self._backend == "mlx":
            # mlx-whisper needs a file path, write temp file
            import os
            import tempfile
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
                f.write(wav_bytes)
                tmp_path = f.name
            try:
                result = self._mlx_whisper.transcribe(
                    tmp_path,
                    path_or_hf_repo=self._mlx_model,
                    language="en",
                    initial_prompt=initial_prompt or None,
                )
                raw_segments = result.get("segments") or []
                if not raw_segments:
                    # No per-segment data to filter with -- fall back to the
                    # whole-clip text rather than rejecting on nothing.
                    return result.get("text", "").strip()

                compression_ratio_threshold = self._thresholds[2]
                parts = []
                for seg in raw_segments:
                    t = str(seg.get("text", "")).strip()
                    cr = float(seg.get("compression_ratio", 0.0))
                    if _segment_is_degenerate(cr, compression_ratio_threshold):
                        # The length only: the text is dictation and the
                        # log is a file on disk.
                        logger.warning(
                            "Dropped degenerate segment (mlx) compression_ratio=%.1f "
                            "exceeds '%s' profile threshold %.1f -- discarded %d chars",
                            cr, self._model_size, compression_ratio_threshold, len(t),
                        )
                        continue
                    if t and (not parts or t != parts[-1]):
                        parts.append(t)
                text = " ".join(parts)
                return " ".join(text.split())
            finally:
                os.unlink(tmp_path)
        else:
            # ctranslate2 / faster-whisper path
            text, dropped = self._run_ctranslate2(
                wav_bytes, beam_size=beam_size, initial_prompt=initial_prompt,
            )
            echoed = _is_prompt_echo(text, initial_prompt)
            if not dropped and not echoed:
                return text
            return self._retry_without_prompt(
                wav_bytes, beam_size=beam_size, first_text=text, echoed=echoed,
            )

    def _retry_without_prompt(
        self, wav_bytes, *, beam_size: int, first_text: str, echoed: bool,
    ) -> str:
        """Transcribe a looped or echoed clip once more, and choose between the two.

        The prompt is what gets looped and echoed, so the retry has none. It
        runs on voiced audio only, so a clip with no speech returns "" here
        rather than a phrase Whisper makes up for silence.

        Loop: the longer text wins. Echo: the retry wins, unless it heard the
        same words, in which case the first pass was real and has the better
        spelling of the prompt's terms.
        """
        reason = "vocabulary-prompt echo" if echoed else "repetition loop"
        try:
            retry_text, _ = self._run_ctranslate2(
                wav_bytes, beam_size=beam_size, initial_prompt="", retry=True,
            )
        except Exception:
            # What survived a loop is still good. An unconfirmed echo may be
            # real dictation too, so it is kept: pasting it is what happened
            # before there was a retry.
            logger.exception("Retry after %s failed; keeping the first pass", reason)
            return first_text
        if echoed:
            same = difflib.SequenceMatcher(
                None, _letters(first_text), _letters(retry_text), autojunk=False,
            ).ratio()
            text = first_text if retry_text and same >= _SAME_WORDS_RATIO else retry_text
        else:
            text = retry_text if len(retry_text) > len(first_text) else first_text
        logger.warning(
            "Retried without the vocabulary prompt after a %s: "
            "first pass %d chars, retry %d chars, returning %d",
            reason, len(first_text), len(retry_text), len(text),
        )
        return text

    def _language_for_clip(self) -> str | None:
        """The language to hand Whisper, or None to let it detect this clip."""
        if self._language_setting == "auto":
            return None
        return self._language_setting or self._latched_language

    def _remember_language(self, info) -> None:
        """Default setting only: keep the first language detected with confidence."""
        if self._language_setting or self._latched_language:
            return
        lang = getattr(info, "language", None)
        prob = getattr(info, "language_probability", 0.0)
        if isinstance(lang, str) and isinstance(prob, (int, float)) and prob >= _LATCH_MIN_PROB:
            self._latched_language = lang
            logger.info("Whisper language set to '%s' (detected, p=%.2f); "
                        "later clips skip detection", lang, prob)

    def _run_ctranslate2(
        self, wav_bytes, *, beam_size: int, initial_prompt: str, retry: bool = False,
        latch: bool = True,
    ) -> tuple[str, int]:
        """One faster-whisper pass over WAV bytes or float32 samples.

        Returns (text, degenerate segments dropped).
        """
        if isinstance(wav_bytes, (bytes, bytearray)):
            samples = _pcm_wav_samples(bytes(wav_bytes))
            audio = samples if samples is not None else io.BytesIO(wav_bytes)
        else:
            audio = wav_bytes
        segments, info = self.model.transcribe(
            audio,
            language=self._language_for_clip(),
            beam_size=beam_size,
            condition_on_previous_text=not retry,
            initial_prompt=initial_prompt or None,
            vad_filter=retry,
            # Disable all quality filters — they silently drop segments
            # and cause mid-sentence/end-of-sentence truncation.
            # For dictation, we NEVER want to discard user speech.
            log_prob_threshold=None,
            no_speech_threshold=0.95,
            compression_ratio_threshold=None,
        )
        # Collect segments, skip duplicates, and drop individual
        # degenerate (repetition-runaway) segments while keeping
        # legitimate ones from the SAME clip -- see
        # _segment_is_degenerate for why this is per-segment rather
        # than an all-or-nothing reject of the whole transcript.
        # Log per-segment scores at INFO level for production
        # diagnostics regardless of the filtering decision.
        compression_ratio_threshold = self._thresholds[2]
        parts: list[str] = []
        dropped_segments = 0
        for seg in segments:
            t = seg.text.strip()
            logger.info(
                "Segment [%.1f-%.1fs] logprob=%.2f no_speech=%.2f cr=%.1f %d chars",
                seg.start, seg.end, seg.avg_logprob,
                seg.no_speech_prob, seg.compression_ratio, len(t),
            )
            if _segment_is_degenerate(seg.compression_ratio, compression_ratio_threshold):
                dropped_segments += 1
                # The length only: the text is dictation and the log is a
                # file on disk (redaction catches secrets, not the words).
                logger.warning(
                    "Dropped degenerate segment [%.1f-%.1fs] compression_ratio=%.1f "
                    "exceeds '%s' profile threshold %.1f -- discarded %d chars",
                    seg.start, seg.end, seg.compression_ratio,
                    self._model_size, compression_ratio_threshold, len(t),
                )
                continue
            if retry and seg.no_speech_prob >= _RETRY_NO_SPEECH_THRESHOLD:
                logger.warning(
                    "Retry dropped a %d-char segment at no_speech=%.2f",
                    len(t), seg.no_speech_prob,
                )
                continue
            if t and (not parts or t != parts[-1]):
                parts.append(t)
        text = " ".join(parts)
        text = " ".join(text.split())
        if text and latch:
            self._remember_language(info)
        logger.info(
            "Local transcription (%.1fs audio, lang=%s): %d chars",
            info.duration,
            info.language,
            len(text),
        )
        if dropped_segments:
            logger.warning(
                "Transcription dropped %d degenerate segment(s); "
                "%d chars of legitimate speech survived",
                dropped_segments, len(text),
            )
        return text, dropped_segments
