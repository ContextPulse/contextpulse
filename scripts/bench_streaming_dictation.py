# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""Benchmark streaming dictation against whole-clip transcription.

Plays each clip into the real Recorder in real time through a fake
microphone, "releases the hotkey" when the speech ends, and times release to
the text that would be pasted. Three paths:

  whole       today's path: 0.7 s sleep, energy tail, whole-clip Whisper
  stream      streaming + the VAD tail (the shipped default)
  stream_old  streaming with today's tail, to separate the two effects

Accuracy is word error rate against the script for synthetic clips, and
streamed-vs-whole for real recordings (whose words are never printed).

  python scripts/bench_streaming_dictation.py --tts DIR --corpus FILE
  python scripts/bench_streaming_dictation.py --real DIR
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import threading
import time
from pathlib import Path

import numpy as np

SR = 16000
BLOCK = 480                  # 30 ms per fake microphone callback
NOISE_RMS = 60.0             # room noise under the clip (int16 units)
HOLD_AFTER_S = 0.25          # key released this long after the speech ends
TAIL_FEED_S = 3.5            # microphone keeps running after release


def _load(path: Path) -> np.ndarray:
    import wave
    if path.read_bytes()[:4] != b"RIFF":
        return np.zeros(0, dtype=np.int16)
    with wave.open(str(path), "rb") as wf:
        if wf.getframerate() != SR or wf.getnchannels() != 1 or wf.getsampwidth() != 2:
            raise SystemExit(f"{path.name}: need 16 kHz mono 16-bit")
        return np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)


class _FakeStream:
    """Stands in for sounddevice.InputStream; feeds a prepared signal in real time."""

    signal: np.ndarray = np.zeros(0, dtype=np.int16)

    def __init__(self, samplerate, channels, dtype, callback):
        self._cb = callback
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._t.start()

    def _run(self):
        sig = _FakeStream.signal
        t0 = time.perf_counter()
        for i in range(0, len(sig), BLOCK):
            if self._stop.is_set():
                return
            due = t0 + i / SR
            wait = due - time.perf_counter()
            if wait > 0:
                time.sleep(wait)
            self._cb(sig[i:i + BLOCK].reshape(-1, 1).copy(), BLOCK, None, 0)

    def stop(self):
        self._stop.set()

    def close(self):
        self._stop.set()


def _norm_words(text: str) -> list[str]:
    t = text.lower().replace("'", "")
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    return t.split()


def wer(ref: str, hyp: str) -> tuple[int, int]:
    """(word edits, reference words)."""
    r, h = _norm_words(ref), _norm_words(hyp)
    d = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(h) + 1):
            cur = d[j]
            d[j] = min(d[j] + 1, d[j - 1] + 1, prev + (r[i - 1] != h[j - 1]))
            prev = cur
    return d[len(h)], max(len(r), 1)


def _post(text: str) -> str:
    from contextpulse_voice.cleanup import clean_dictation
    from contextpulse_voice.vocabulary import apply_punctuation, apply_vocabulary
    return apply_vocabulary(clean_dictation(apply_punctuation(text), use_llm=False).text)


def run_one(path_name: str, clip: np.ndarray, transcriber, rec_mod, hold: float) -> dict:
    from contextpulse_voice.streaming import StreamingSession
    from contextpulse_voice.vocabulary import apply_punctuation

    rng = np.random.default_rng(0)
    pre = int(0.3 * SR)
    speech_end = pre + len(clip)
    total = speech_end + int((hold + TAIL_FEED_S) * SR)
    sig = rng.normal(0, NOISE_RMS, total)
    sig[pre:speech_end] += clip
    _FakeStream.signal = np.clip(sig, -32768, 32767).astype(np.int16)

    rec = rec_mod.Recorder()
    rec.start()
    t_start = time.perf_counter()
    session = None
    if path_name != "whole":
        session = StreamingSession(rec.frames_since, transcriber.transcribe_samples,
                                   prompt_fn=lambda: "", prepare=apply_punctuation)
        session.start()
    release_at = t_start + (speech_end / SR) + hold
    time.sleep(max(0.0, release_at - time.perf_counter()))
    t_rel = time.perf_counter()
    if path_name == "stream":
        wav = rec.stop_when(session.speech_ended, max_tail_s=2.7)
    else:
        time.sleep(0.7)
        wav = rec.stop_after_silence()
    t_stop = time.perf_counter()
    chunks = 0
    if session is None:
        raw = transcriber.transcribe(wav, initial_prompt="")
    else:
        res = session.finish(wav)
        raw, chunks = res.raw_text, res.chunks
    text = _post(raw)
    t_paste = time.perf_counter()
    return {"release_to_paste": t_paste - t_rel, "tail": t_stop - t_rel,
            "after_tail": t_paste - t_stop, "chunks": chunks, "text": text}


def pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tts", type=Path)
    ap.add_argument("--corpus", type=Path)
    ap.add_argument("--real", type=Path)
    ap.add_argument("--model", default="base.en")
    ap.add_argument("--paths", default="whole,stream,stream_old")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--json", type=Path)
    ap.add_argument("--clips", default="", help="comma list of clip names to run")
    ap.add_argument("--show-text", action="store_true",
                    help="print transcripts of SYNTHETIC clips (never real recordings)")
    ap.add_argument("--hold", type=float, default=HOLD_AFTER_S,
                    help="seconds between the end of speech and the key release")
    args = ap.parse_args()

    import contextpulse_voice.recorder as rec_mod
    from contextpulse_voice.transcriber import LocalTranscriber
    rec_mod.sd.InputStream = _FakeStream

    tr = LocalTranscriber(model_size=args.model, language="")
    tr.transcribe_samples(np.zeros(SR, dtype=np.float32))  # warm the model

    clips: list[tuple[str, np.ndarray, str | None]] = []
    if args.tts:
        refs = [re.sub(r"\[p:\d+\]", " ", line.split("|", 2)[2]).strip()
                for line in args.corpus.read_text(encoding="utf-8").splitlines() if line.strip()]
        for i, ref in enumerate(refs):
            clips.append((f"tts{i:02d}", _load(args.tts / f"clip_{i:02d}.wav"), ref))
    if args.real:
        for p in sorted(args.real.glob("*.wav")):
            a = _load(p)
            if len(a) >= SR // 2:
                clips.append((p.stem[-8:], a, None))
    if args.clips:
        keep = set(args.clips.split(","))
        clips = [c for c in clips if c[0] in keep]
    if args.limit:
        clips = clips[: args.limit]

    paths = args.paths.split(",")
    rows = []
    for name, clip, ref in clips:
        out = {p: run_one(p, clip, tr, rec_mod, args.hold) for p in paths}
        row = {"clip": name, "seconds": round(len(clip) / SR, 1)}
        for p, r in out.items():
            row[p] = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in r.items() if k != "text"}
            if ref is not None:
                row[p]["edits"], row[p]["ref_words"] = wer(ref, r["text"])
        if "whole" in out:
            for p in paths:
                if p != "whole":
                    row[p]["vs_whole_edits"], row[p]["vs_whole_words"] = wer(out["whole"]["text"], out[p]["text"])
        if args.show_text and ref is not None:
            row["texts"] = {"ref": ref, **{p: r["text"] for p, r in out.items()}}
        rows.append(row)
        print(json.dumps(row), flush=True)

    print("\nSUMMARY")
    for p in paths:
        lat = [r[p]["release_to_paste"] for r in rows]
        tail = [r[p]["tail"] for r in rows]
        after = [r[p]["after_tail"] for r in rows]
        line = (f"{p:11s} n={len(lat)} release->paste p50={pct(lat, .5):.2f}s p95={pct(lat, .95):.2f}s"
                f" | tail p50={pct(tail, .5):.2f}s | after-tail p50={pct(after, .5):.2f}s p95={pct(after, .95):.2f}s")
        e = sum(r[p].get("edits", 0) for r in rows)
        w = sum(r[p].get("ref_words", 0) for r in rows)
        if w:
            line += f" | WER vs script {e}/{w} = {e / w:.1%}"
        ve = sum(r[p].get("vs_whole_edits", 0) for r in rows)
        vw = sum(r[p].get("vs_whole_words", 0) for r in rows)
        if vw:
            line += f" | diff vs whole {ve}/{vw} = {ve / vw:.1%}"
        if p != "whole":
            line += f" | chunks mean={statistics.mean(r[p]['chunks'] for r in rows):.1f}"
        print(line)
    if args.json:
        args.json.write_text(json.dumps(rows, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
