# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""Keep the audio of the next N dictations, on this PC only, for model testing.

Off unless ``voice_keep_audio`` is above 0. The count is a budget, not a
rolling window: once N clips are saved nothing more is written until the user
raises it again, so a test session never turns into standing audio capture.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)


def keep_sample(wav_bytes: bytes, budget: int, folder: Path) -> Path | None:
    """Save *wav_bytes* if fewer than *budget* clips are in *folder*. Never raises."""
    if budget <= 0 or not wav_bytes:
        return None
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if len(list(folder.glob("sample_*.wav"))) >= budget:
            return None
        # Exclusive create: Windows' clock can give two quick calls the same
        # time_ns(), and a plain write would overwrite the earlier clip.
        stamp = time.time_ns()
        for n in range(1000):
            path = folder / (f"sample_{stamp}.wav" if n == 0 else f"sample_{stamp}_{n}.wav")
            try:
                with path.open("xb") as fh:
                    fh.write(wav_bytes)
                break
            except FileExistsError:
                continue
        else:
            logger.error("Could not find a free sample filename in %s", folder)
            return None
        logger.info("Kept dictation audio for testing (%d bytes)", len(wav_bytes))
        return path
    except OSError:
        logger.exception("Could not keep dictation audio (non-fatal)")
        return None
