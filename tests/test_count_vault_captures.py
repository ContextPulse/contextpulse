# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""scripts/count_vault_captures.py finds stored password-manager captures, and only those."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("count_vault_captures",
                                                  ROOT / "scripts" / "count_vault_captures.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["count_vault_captures"] = mod
    spec.loader.exec_module(mod)
    return mod


def _db(tmp_path: Path) -> Path:
    db = tmp_path / "activity.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE activity (timestamp REAL, window_title TEXT, app_name TEXT, ocr_text TEXT)")
    conn.execute("CREATE TABLE events (timestamp REAL, app_name TEXT, payload TEXT)")
    rows = [
        (50.0, "old", "1Password.exe", "my.1password.com"),     # before `since`: ignored
        (150.0, "PERSONAL", "chrome.exe", "https://MY.1Password.com/vault"),
        (160.0, "PERSONAL", "1Password.exe", ""),
        (170.0, "Notes", "notepad.exe", "nothing secret here"),
    ]
    conn.executemany("INSERT INTO activity VALUES (?,?,?,?)", rows)
    conn.executemany("INSERT INTO events VALUES (?,?,?)",
                     [(150.0, "1password.exe", "{}"), (155.0, "chrome.exe", '{"text":"vault.bitwarden.com"}'),
                      (160.0, "Code.exe", '{"text":"ok"}')])
    conn.commit()
    conn.close()
    return db


def test_counts_leaks_since_the_moment_with_denominators(tmp_path):
    mod = _load()
    got = mod.count(_db(tmp_path), 100.0, ["1password.com", "vault.bitwarden.com"])
    assert got == {"activity_total": 3, "activity_vault_text": 1, "activity_pm_app": 1,
                   "events_total": 3, "events_vault_payload": 1, "events_pm_app": 1}


def test_clean_store_counts_zero_leaks_but_nonzero_totals(tmp_path):
    mod = _load()
    got = mod.count(_db(tmp_path), 165.0, ["1password.com"])
    assert got["activity_total"] == 1 and got["activity_vault_text"] == 0 and got["activity_pm_app"] == 0
