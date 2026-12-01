# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""``ContextPulseCLI.exe --transcribe FILE``: transcribe a WAV with the local model.

Lets a user (or the install smoke test) check that the Whisper model downloads,
loads and transcribes, without a microphone or the dictation hotkey. Runs from
the installed build, where there is no Python: daemon.main() hands it the argv.
Uses the same model and language as dictation; ``--model`` overrides the model.

Exit codes: 0 text printed, 1 no speech found, 2 usage or input error,
3 the model could not be downloaded or loaded.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from contextpulse_voice.config import get_voice_config

FLAG = "--transcribe"


def handles(argv: list[str]) -> bool:
    """True if ``argv`` asks for a transcription."""
    return any(a.split("=", 1)[0] == FLAG for a in argv)


def _transcriber_class():
    from contextpulse_voice.transcriber import LocalTranscriber

    return LocalTranscriber


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ContextPulseCLI", description="Transcribe a WAV file with ContextPulse's local Whisper model."
    )
    parser.add_argument(FLAG, metavar="FILE", required=True, help="WAV file to transcribe")
    parser.add_argument("--model", default=None, help="Whisper model size (default: the dictation setting)")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse exits 2 on usage errors; return it instead
        return int(exc.code or 2)

    path = Path(args.transcribe)
    if not path.is_file():
        print(f"File not found: {path}", file=sys.stderr)
        return 2
    data = path.read_bytes()
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        print(f"Not a WAV file: {path}", file=sys.stderr)
        return 2

    # The model download (first use, several hundred MB) logs its progress.
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    cfg = get_voice_config()
    model = args.model or cfg.get("whisper_model") or "small"
    print(f"Loading Whisper '{model}' (downloaded on first use)...", file=sys.stderr)
    try:
        transcriber = _transcriber_class()(model_size=model, language=cfg.get("language", ""))
    except Exception as exc:  # noqa: BLE001 - report any load failure as one line and a code
        print(f"Could not load the voice model: {exc}", file=sys.stderr)
        return 3

    text = transcriber.transcribe(data).strip()
    if not text:
        print("No speech found in the file.", file=sys.stderr)
        return 1
    print(text)
    return 0
