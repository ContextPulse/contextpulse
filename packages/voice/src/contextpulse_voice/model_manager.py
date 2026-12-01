# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""Whisper model manager — downloads model on first run with progress.

Whisper model download and management.
"""

import logging
import os
import sys
from pathlib import Path

from contextpulse_voice.config import MODEL_DIR

logger = logging.getLogger(__name__)


def get_model_path(model_size: str = "base") -> str:
    """Return the model path, downloading if necessary.

    For development (unfrozen), uses the default HuggingFace cache.
    For frozen EXE, downloads to %APPDATA%/ContextPulse/voice/models/.
    """
    if not getattr(sys, "frozen", False):
        # Development mode: use the HuggingFace cache. Hand faster-whisper the cached
        # folder when there is one, because given a bare size name it asks huggingface.co
        # for the model revision on every start (95 requests in the daemon logs, model on
        # disk every time, counted 2026-11-26). The README promises no network traffic
        # until an opt-in feature is switched on.
        cached = _cached_dev_model(model_size)
        return cached if cached is not None else model_size

    # Frozen EXE mode — manage our own model directory
    model_dir = MODEL_DIR / f"faster-whisper-{model_size}"
    model_file = model_dir / "model.bin"

    if model_file.exists():
        logger.info("Model found at %s", model_dir)
        return str(model_dir)

    # Need to download
    logger.info("Downloading Whisper '%s' model to %s ...", model_size, model_dir)
    _download_model(model_size, model_dir)
    return str(model_dir)


def model_needs_download(model_size: str) -> bool:
    """Whether get_model_path(model_size) would have to download, answered without a network call.

    The daemon asks this before voice starts so the user is told about a download
    that can take minutes, instead of a first dictation that silently does nothing.
    """
    if not getattr(sys, "frozen", False):
        return _cached_dev_model(model_size) is None
    return not (MODEL_DIR / f"faster-whisper-{model_size}" / "model.bin").exists()


def _cached_dev_model(model_size: str) -> str | None:
    """Return the cached faster-whisper snapshot folder for model_size, without any network call.

    Returns None when the model is not cached (or the snapshot lacks model.bin), so the
    caller falls back to the size name and faster-whisper downloads it on first run.
    """
    from huggingface_hub import snapshot_download
    from huggingface_hub.errors import LocalEntryNotFoundError

    try:
        folder = snapshot_download(
            repo_id=f"Systran/faster-whisper-{model_size}",
            local_files_only=True,
        )
    except LocalEntryNotFoundError:
        return None
    # snapshot_download returns a snapshot folder without checking its files.
    if not (Path(folder) / "model.bin").is_file():
        logger.info("Cached snapshot %s has no model.bin; letting faster-whisper fetch it", folder)
        return None
    logger.info("Model found in HuggingFace cache at %s", folder)
    return folder


def _download_model(model_size: str, target_dir: Path) -> None:
    """Download the faster-whisper model from HuggingFace."""
    try:
        # Suppress tqdm progress bars in frozen EXE (no console to write to)
        if getattr(sys, "frozen", False):
            os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"

        from huggingface_hub import snapshot_download

        repo_id = f"Systran/faster-whisper-{model_size}"
        target_dir.mkdir(parents=True, exist_ok=True)

        logger.info("Downloading %s (this may take a few minutes on first run)...", repo_id)
        snapshot_download(
            repo_id=repo_id,
            local_dir=str(target_dir),
            local_dir_use_symlinks=False,
        )
        logger.info("Model download complete: %s", target_dir)
    except Exception:
        logger.exception("Failed to download model")
        raise RuntimeError(
            f"Could not download Whisper '{model_size}' model. "
            "Check your internet connection and try again."
        )
