"""Auto-context privacy false positives from David's live test, 2026-11-27.

At 17:06-17:08 every OCR frame (Notepad, SearchHost.exe, Windows Terminal) held
the phrases "Enter your password" and "1Password" around character 2,600-5,200
of a whole-screen read: a locked password-manager prompt elsewhere on screen,
not the window being shown. The hook matched the TITLE blocklist against the
whole OCR text and withheld the excerpt of a plain Notepad test sentence.

Rule now: the full OCR is checked against the vault-host content markers (as
capture does); the title blocklist is checked only against the text the hook
would actually show. Which rule fired is logged by name, never the text.
"""

from __future__ import annotations

import pytest
from contextpulse_core import auto_context as ac
from contextpulse_core.testing import isolated_config  # noqa: F401

from .test_auto_context import NOW, Store, collect, settings


@pytest.fixture(autouse=True)
def _young_process(monkeypatch):
    monkeypatch.setattr(ac, "process_age_s", lambda: 0.1)


@pytest.fixture
def store(tmp_path, isolated_config) -> Store:  # noqa: F811
    return Store(tmp_path / "activity.db")


FILLER = "ordinary words on another monitor " * 120  # ~4,000 chars, past the excerpt


def test_notepad_sentence_shows_when_a_password_prompt_sits_far_off_screen(store):
    ocr = (
        "This is a test sentence in the Notepad. "
        + FILLER
        + "Enter your password to unlock 1Password"
    )
    store.window(10, "*This is a test sentence in the Note - Notepad", "Notepad.exe", ocr)
    screen, _ = collect(store)
    assert "withheld" not in screen.text
    assert "This is a test sentence" in screen.text


def test_windows_search_is_not_withheld_for_the_same_far_prompt(store):
    store.window(
        10,
        "Search",
        "SearchHost.exe",
        "Apps Documents Web " + FILLER + "Enter your password 1Password",
    )
    screen, _ = collect(store)
    assert "withheld" not in screen.text


def test_vault_host_anywhere_in_the_frame_still_withholds(store):
    store.window(
        10, "PERSONAL", "chrome.exe", "Inbox " + FILLER + " my.1password.com  bank pin 4321"
    )
    screen, _ = collect(store)
    assert "withheld" in screen.text and "4321" not in screen.text
    assert screen.withheld == "marker:1password.com"


def test_password_phrase_inside_the_shown_excerpt_still_withholds(store):
    store.window(
        10, "Acme portal - Chrome", "chrome.exe", "Welcome back. Enter your password below"
    )
    screen, _ = collect(store)
    assert "withheld" in screen.text
    assert screen.withheld == "pattern:Enter your password"


def test_withheld_rule_is_logged_by_name_without_the_text(store, tmp_path):
    store.window(10, "PERSONAL", "chrome.exe", "my.1password.com secret-words-here")
    _block, fields = ac.evaluate(
        {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "hi",
            "session_id": "s",
            "cwd": str(tmp_path),
        },
        {},
        now=NOW,
        settings=settings(),
        db=store.path,
        base=tmp_path / "state",
    )
    assert fields["screen_withheld"] == "marker:1password.com"
    assert "secret-words-here" not in repr(fields)
