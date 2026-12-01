# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""Voice-specific configuration — reads from ContextPulse shared config.

Voice settings are stored in the shared %APPDATA%/ContextPulse/config.json
alongside Sight and other package settings. Env vars override everything.
"""

import os

from contextpulse_core.config import APPDATA_DIR, load_config

# Voice data directory (vocabulary, learned corrections, models, history)
VOICE_DATA_DIR = APPDATA_DIR / "voice"
AUDIO_SAMPLES_DIR = VOICE_DATA_DIR / "audio_samples"

# Model cache directory
MODEL_DIR = VOICE_DATA_DIR / "models"

# Vocabulary files
VOCAB_FILE = VOICE_DATA_DIR / "vocabulary.json"
LEARNED_VOCAB_FILE = VOICE_DATA_DIR / "vocabulary_learned.json"
CONTEXT_VOCAB_FILE = VOICE_DATA_DIR / "vocabulary_context.json"
USER_PROFILE_FILE = VOICE_DATA_DIR / "user_profile.json"


def get_voice_config() -> dict:
    """Load voice-specific settings from shared ContextPulse config.

    A pure rename of the voice keys out of the merged config -- no defaults, no
    env reads. `load_config()` already applies CONTEXTPULSE_VOICE_HOTKEY,
    _FIX_HOTKEY, _MODEL and _ALWAYS_LLM (they are in `_ENV_MAP`) and already
    fills every key, so the fallbacks this used to carry could only ever be
    an unreachable second declaration -- and one of them had already drifted:
    the env fallback here said "small" while the Settings dialog said "base".
    """
    cfg = load_config()
    return {
        "hotkey": cfg["voice_hotkey"],
        "fix_hotkey": cfg["voice_fix_hotkey"],
        "whisper_model": cfg["voice_whisper_model"],
        "language": cfg["voice_language"],
        "always_use_llm": cfg["voice_always_use_llm"],
        "streaming": cfg["voice_streaming"],
        "live_preview": cfg["voice_live_preview"],
        "keep_audio": cfg["voice_keep_audio"],
        "anthropic_api_key": cfg["voice_anthropic_api_key"],
        "brief_hotkey": cfg["voice_brief_hotkey"],
        "brief_template": cfg["voice_brief_template"],
        "llm_backend": cfg["voice_llm_backend"],
        "edit_hotkey": cfg["voice_edit_hotkey"],
    }


def get_api_key() -> str:
    """Return Anthropic API key — config first, env var fallback."""
    cfg = get_voice_config()
    key = cfg.get("anthropic_api_key", "")
    if key:
        return key
    return os.getenv("ANTHROPIC_API_KEY", "")


def has_api_key() -> bool:
    """Check if an API key is available from any source."""
    return bool(get_api_key())


def ensure_voice_dirs() -> None:
    """Create voice data directories if they don't exist."""
    VOICE_DATA_DIR.mkdir(parents=True, exist_ok=True)
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
