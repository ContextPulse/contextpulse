# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""The installer's info page and the welcome dialog name everything that leaves this PC.

Vera's 0.1.4 claims check (2026-11-30) found the docs listing three network
features when five send text to Claude (voice brief and voice edit were
missing) and the embedding download described as one file. These tests pin
both install-time surfaces to the full list, and pin the hotkeys they name to
the shipped defaults so a changed default fails here instead of shipping a
wrong key.
"""

from pathlib import Path

import pytest
from contextpulse_core import config, first_run

REPO = Path(__file__).resolve().parents[3]
INFO_PAGE = REPO / "assets" / "installer-info-before.txt"

# Every path off the machine, as each surface must name it.
REQUIRED = [
    "voice AI cleanup",
    "fix-last",
    "voice brief",
    "voice edit",
    "vocabulary learner",
    "fact consolidator",
    "auto-context",
    "speech model",
    "embedding model",
]


def _display(hotkey: str) -> str:
    return "+".join(part.capitalize() for part in hotkey.split("+"))


def _surfaces() -> dict[str, str]:
    return {
        "installer info page": INFO_PAGE.read_text(encoding="utf-8"),
        "welcome dialog": first_run.network_notice(),
    }


@pytest.mark.parametrize("surface", ["installer info page", "welcome dialog"])
def test_surface_names_every_path_off_the_pc(surface: str) -> None:
    text = " ".join(_surfaces()[surface].split()).lower()
    missing = [phrase for phrase in REQUIRED if phrase.lower() not in text]
    assert not missing, f"{surface} does not name: {missing}"


@pytest.mark.parametrize("surface", ["installer info page", "welcome dialog"])
def test_surface_names_the_shipped_brief_and_edit_hotkeys(surface: str) -> None:
    text = _surfaces()[surface]
    brief = config._DEFAULTS["voice_brief_hotkey"]
    edit = config._DEFAULTS["voice_edit_hotkey"]
    assert brief and edit, "brief and edit hotkeys are on by default; update the surfaces if that changes"
    assert _display(brief) in text, f"{surface} does not name the brief hotkey {_display(brief)}"
    assert _display(edit) in text, f"{surface} does not name the edit hotkey {_display(edit)}"


@pytest.mark.parametrize("surface", ["installer info page", "welcome dialog"])
def test_surface_does_not_claim_one_embedding_file(surface: str) -> None:
    text = " ".join(_surfaces()[surface].split()).lower()
    assert "one file" not in text
    assert "two files" in text


def test_welcome_dialog_shows_the_notice() -> None:
    src = Path(first_run.__file__).read_text(encoding="utf-8")
    assert "network_notice()" in src.split("def show_welcome_dialog", 1)[1]


@pytest.mark.parametrize("surface", ["installer info page", "welcome dialog"])
def test_surface_names_the_shipped_fix_last_hotkey(surface: str) -> None:
    fix = config._DEFAULTS["voice_fix_hotkey"]
    assert fix, "Fix-last is on by default; update the surfaces if that changes"
    assert _display(fix) in _surfaces()[surface], f"{surface} does not name the Fix-last hotkey {_display(fix)}"


def test_info_page_records_list_names_voice_dictation() -> None:
    text = INFO_PAGE.read_text(encoding="utf-8")
    records = text.split("What ContextPulse records", 1)[1].split("All of it is stored", 1)[0]
    assert "voice dictation" in " ".join(records.split()).lower()


def test_info_page_cleanup_bullet_names_known_terms() -> None:
    text = " ".join(INFO_PAGE.read_text(encoding="utf-8").split())
    bullet = text.split("Voice AI cleanup", 1)[1].split("- Fix-last", 1)[0]
    assert "known terms" in bullet


# Vera 2026-11-30 (F1): "installed and signed in, otherwise an API key" was false.
# auto routes to any claude on PATH and never falls back to the key when it fails.
ROUTING_SURFACES = [REPO / "README.md", REPO / "SECURITY.md", INFO_PAGE]


@pytest.mark.parametrize("path", ROUTING_SURFACES, ids=lambda p: p.name)
def test_routing_sentence_says_no_fallback_to_the_api_key(path: Path) -> None:
    text = " ".join(path.read_text(encoding="utf-8").split()).lower()
    assert "installed and signed in" not in text
    assert "do not fall back to an api key" in text
