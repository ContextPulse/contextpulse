# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""Count password-manager captures stored since a moment, read-only.

Checks that the capture privacy fix (3b19bfa) holds on a real day: after a
password manager has been on screen, activity.db must hold no row whose text
names a vault host and no row or event from a password-manager app.

Prints the denominators beside the counts, so a zero means "examined and
clean", not "examined nothing".

    python scripts/count_vault_captures.py 2026-11-28T06:11:31   # UTC
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

PM_APPS = ("1password.exe", "bitwarden.exe", "keepass.exe", "keepassxc.exe")


def count(db: Path, since: float, markers: list[str]) -> dict[str, int]:
    """Return totals and leak counts for rows at or after ``since`` (epoch seconds)."""
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=5.0)
    try:
        apps = ",".join("?" * len(PM_APPS))
        text_like = " OR ".join(["lower(coalesce(ocr_text,'')) LIKE ?"] * len(markers)) or "0"
        pay_like = " OR ".join(["lower(coalesce(payload,'')) LIKE ?"] * len(markers)) or "0"
        pats = [f"%{m.lower()}%" for m in markers]

        def one(sql: str, args: list) -> int:
            return int(conn.execute(sql, args).fetchone()[0])

        return {
            "activity_total": one("SELECT count(*) FROM activity WHERE timestamp>=?", [since]),
            "activity_vault_text": one(
                f"SELECT count(*) FROM activity WHERE timestamp>=? AND ({text_like})", [since, *pats]),
            "activity_pm_app": one(
                f"SELECT count(*) FROM activity WHERE timestamp>=? AND lower(app_name) IN ({apps})",
                [since, *PM_APPS]),
            "events_total": one("SELECT count(*) FROM events WHERE timestamp>=?", [since]),
            "events_vault_payload": one(
                f"SELECT count(*) FROM events WHERE timestamp>=? AND ({pay_like})", [since, *pats]),
            "events_pm_app": one(
                f"SELECT count(*) FROM events WHERE timestamp>=? AND lower(app_name) IN ({apps})",
                [since, *PM_APPS]),
        }
    finally:
        conn.close()


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__)
        return 2
    from contextpulse_core.config import ACTIVITY_DB_PATH, load_config

    since = datetime.fromisoformat(argv[0]).replace(tzinfo=timezone.utc).timestamp()
    result = count(Path(ACTIVITY_DB_PATH), since, list(load_config().get("ocr_block_markers", [])))
    for k, v in result.items():
        print(f"{k}={v}")
    leaks = sum(v for k, v in result.items() if not k.endswith("_total"))
    return 1 if leaks else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
