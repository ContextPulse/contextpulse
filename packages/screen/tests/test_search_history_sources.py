"""search_history across screen, clipboard, voice and typing corrections.

Every source matches on REDACTED text (no count or match against raw stored
text), is filtered by the privacy blocklist, and ``sources`` narrows it.
The store uses the real schemas: ActivityDB plus the spine's events schema.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid

import pytest
from contextpulse_core.spine.bus import _SCHEMA_SQL

SECRET = "sk-ant-api03-" + "Q" * 24 + "x7" * 20


@pytest.fixture
def db(tmp_path, monkeypatch):
    from contextpulse_sight import mcp_server
    from contextpulse_sight.activity import ActivityDB

    path = tmp_path / "activity.db"
    adb = ActivityDB(db_path=path)
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA_SQL)
    conn.commit()
    conn.close()
    monkeypatch.setattr(mcp_server, "_activity_db", adb)
    yield adb, path
    adb.close()


def _event(path, modality, etype, payload, app="Code.exe", ago=30.0):
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO events (event_id, timestamp, modality, event_type, app_name, window_title, payload) "
        "VALUES (?,?,?,?,?,?,?)",
        (uuid.uuid4().hex, time.time() - ago, modality, etype, app, "", json.dumps(payload)),
    )
    conn.commit()
    conn.close()


def _seed(adb, path):
    adb.record_clipboard(time.time() - 20, "copied the Quillfeather invoice id")
    _event(path, "voice", "transcription", {"transcript": "remind me Quillfeather won"})
    _event(
        path,
        "keys",
        "correction_detected",
        {"original_text": "Quilfeather", "corrected_text": "Quillfeather"},
    )


def test_all_sources_by_default(db):
    from contextpulse_sight.mcp_server import search_history

    adb, path = db
    _seed(adb, path)
    out = search_history("Quillfeather")
    assert "copied: copied the Quillfeather invoice id" in out
    assert "dictation in Code.exe: remind me Quillfeather won" in out
    assert "correction in Code.exe: Quilfeather -> Quillfeather" in out


def test_sources_narrows_the_search(db):
    from contextpulse_sight.mcp_server import search_history

    adb, path = db
    _seed(adb, path)
    out = search_history("Quillfeather", sources="voice")
    assert "dictation in" in out and "copied:" not in out and "correction in" not in out
    out = search_history("Quillfeather", sources="clipboard, touch")
    assert "copied:" in out and "correction in" in out and "dictation in" not in out


def test_unknown_source_is_refused(db):
    from contextpulse_sight.mcp_server import search_history

    assert "Unknown source(s): mail" in search_history("x", sources="voice,mail")


def test_no_results_message_is_unchanged(db):
    from contextpulse_sight.mcp_server import search_history

    assert search_history("zqabsent", minutes_ago=60) == (
        "No results for 'zqabsent' in the last 60 minutes."
    )


def test_empty_query_is_refused(db):
    from contextpulse_sight.mcp_server import search_history

    assert search_history("  ") == "Search query cannot be empty."


def test_secret_never_echoed_and_prefix_is_not_an_oracle(db):
    from contextpulse_sight.mcp_server import search_history

    adb, path = db
    _event(path, "voice", "transcription", {"transcript": f"the key is {SECRET} ok"})
    _event(path, "keys", "correction_detected", {"original_text": SECRET, "corrected_text": "x"})
    out = search_history("the key is")
    assert "the key is" in out and SECRET not in out
    # A prefix of the stored secret must match nothing: matching runs on redacted text.
    assert search_history("sk-ant-api03-QQQQ").startswith("No results")


def test_blocklisted_dictation_is_hidden(db):
    from contextpulse_sight.mcp_server import search_history

    adb, path = db
    _event(path, "voice", "transcription", {"transcript": "Quillfeather open 1Password now"})
    out = search_history("Quillfeather", sources="voice")
    assert "1Password" not in out


def test_old_events_are_outside_the_window(db):
    from contextpulse_sight.mcp_server import search_history

    adb, path = db
    _event(path, "voice", "transcription", {"transcript": "Quillfeather old"}, ago=3 * 3600)
    assert search_history("Quillfeather", minutes_ago=60).startswith("No results")
    assert "Quillfeather old" in search_history("Quillfeather", minutes_ago=240)


def test_event_scan_is_bounded(db, monkeypatch):
    from contextpulse_sight.activity import ActivityDB

    adb, path = db
    monkeypatch.setattr(ActivityDB, "_SEARCH_SCAN_LIMIT", 2)
    for i in range(5):
        _event(path, "voice", "transcription", {"transcript": f"note {i}"}, ago=10 + i)
    _event(path, "voice", "transcription", {"transcript": "needle"}, ago=100)
    assert adb.search_event_text("needle", 60) == []
    assert len(adb.search_event_text("note", 60)) == 2


def test_store_without_events_table(tmp_path, monkeypatch):
    from contextpulse_sight import mcp_server
    from contextpulse_sight.activity import ActivityDB

    adb = ActivityDB(db_path=tmp_path / "bare.db")
    monkeypatch.setattr(mcp_server, "_activity_db", adb)
    try:
        assert adb.search_event_text("x", 60) == []
        assert mcp_server.search_history("x").startswith("No results")
    finally:
        adb.close()
