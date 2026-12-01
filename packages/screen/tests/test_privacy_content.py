"""The blocklist is decided on what is CAPTURED, not only on the window title.

cp-capture-blocklist-title-only-ocr (2026-11-27): capture checked only the
foreground window TITLE against the blocklist. A 1Password web vault open in a
Chrome window whose title was a fixed name with no blocklist word in it was
captured, OCR'd and stored, and so were frames from the 1Password desktop app
(process ``1Password.exe``), because the process name was never checked. A
password manager on a second monitor was never checked at all: only the
foreground window is ever looked at.

These tests drive the real paths with the list set the way a user sets it
(``save_config``), and patch only the OCR engine and the platform provider.
"""

import time
from unittest.mock import MagicMock, patch

from contextpulse_core.config import save_config
from contextpulse_sight import privacy
from contextpulse_sight.activity import ActivityDB
from contextpulse_sight.buffer import RollingBuffer
from contextpulse_sight.ocr_worker import OCRWorker
from PIL import Image

VAULT_TEXT = (
    "my.1password.com/app#/everything/AllItems  PERSONAL  All Items  "
    "Amazon  david@example.com  Copy password  Edit"
)
BITWARDEN_TEXT = "vault.bitwarden.com/#/vault  My Vault  Logins  Copy password"
ORDINARY_TEXT = "def main():\n    return run_capture_loop()\n# ContextPulse settings"


def _ocr(text: str) -> dict:
    return {"type": "text", "text": text, "chars": len(text), "confidence": 0.9,
            "lines": 1, "ocr_time": 0.1}


class TestProcessNameIsChecked:
    def test_a_password_manager_process_is_blocked_whatever_its_title(self, isolated_config):
        with patch.object(privacy, "get_foreground_window_title", return_value="PERSONAL"), \
             patch.object(privacy, "get_foreground_process_name", return_value="1Password.exe"):
            assert privacy.is_blocked() is True

    def test_an_ordinary_process_with_an_ordinary_title_is_not_blocked(self, isolated_config):
        with patch.object(privacy, "get_foreground_window_title", return_value="PERSONAL"), \
             patch.object(privacy, "get_foreground_process_name", return_value="chrome.exe"):
            assert privacy.is_blocked() is False

    def test_is_app_blocked_uses_the_saved_list(self, isolated_config):
        save_config({"blocklist_patterns": ["Keeper"]})
        assert privacy.is_app_blocked("KeeperPasswordManager.exe") is True
        assert privacy.is_app_blocked("1Password.exe") is False
        assert privacy.is_app_blocked("") is False


class TestContentMarkers:
    def test_a_web_vault_host_in_the_text_blocks(self, isolated_config):
        assert privacy.content_block_reason(VAULT_TEXT)
        assert privacy.content_block_reason(BITWARDEN_TEXT)

    def test_matching_is_case_insensitive(self, isolated_config):
        assert privacy.content_block_reason("MY.1PASSWORD.COM")

    def test_ordinary_text_is_not_blocked(self, isolated_config):
        assert privacy.content_block_reason(ORDINARY_TEXT) is None
        assert privacy.content_block_reason("") is None
        assert privacy.content_block_reason(None) is None

    def test_the_markers_are_read_live_from_the_saved_config(self, isolated_config):
        save_config({"ocr_block_markers": ["vault.example.org"]})
        assert privacy.content_block_reason("open vault.example.org now")
        assert privacy.content_block_reason(VAULT_TEXT) is None

    def test_a_non_list_marker_setting_falls_back_to_the_defaults(self, isolated_config):
        save_config({"ocr_block_markers": "oops"})
        assert privacy.content_block_reason(VAULT_TEXT)

    def test_is_record_blocked_checks_title_app_and_text(self, isolated_config):
        assert privacy.is_record_blocked({"window_title": "x", "app_name": "1Password.exe"})
        assert privacy.is_record_blocked({"window_title": "x", "app_name": "chrome.exe",
                                          "ocr_text": VAULT_TEXT})
        assert privacy.is_record_blocked({"window_title": "Sign in to GitHub"})
        assert not privacy.is_record_blocked({"window_title": "x", "app_name": "Code.exe",
                                              "ocr_text": ORDINARY_TEXT})
        assert not privacy.is_record_blocked({})


def _process(tmp_path, text, app_name="chrome.exe", window_title="PERSONAL"):
    buf_dir = tmp_path / "buffer"
    buf_dir.mkdir(exist_ok=True)
    with patch("contextpulse_sight.buffer.BUFFER_DIR", buf_dir):
        db = ActivityDB(db_path=tmp_path / "test.db")
        buf = RollingBuffer()
        frame = buf_dir / f"{int(time.time() * 1000)}_m0.jpg"
        Image.new("RGB", (64, 64), (200, 200, 200)).save(frame, format="JPEG")
        row_id = db.record(time.time(), window_title, app_name, frame_path=str(frame))
        sight = MagicMock()
        with patch("contextpulse_sight.ocr_worker.classify_and_extract", return_value=_ocr(text)):
            worker = OCRWorker(db, buf)
            worker.set_sight_module(sight)
            worker._process(frame, row_id, app_name, window_title)
        row = db._conn.execute(
            "SELECT window_title, ocr_text, frame_path FROM activity WHERE id = ?", (row_id,)
        ).fetchone()
        fts = db._conn.execute(
            "SELECT count(*) FROM activity_fts WHERE activity_fts MATCH ?", ('"1password"',)
        ).fetchone()[0]
        db.close()
    return frame, row, sight, fts


class TestOcrWorkerWithholdsBlockedContent:
    def test_vault_text_is_never_written(self, tmp_path, isolated_config):
        frame, row, sight, fts = _process(tmp_path, VAULT_TEXT)
        title, ocr_text, frame_path = row
        assert ocr_text in (None, "")
        assert title == "[BLOCKED]"
        assert frame_path in (None, "")
        assert fts == 0
        assert not frame.with_suffix(".txt").exists()
        sight.emit_ocr.assert_not_called()

    def test_the_frame_image_of_a_blocked_capture_is_deleted(self, tmp_path, isolated_config):
        frame, *_ = _process(tmp_path, VAULT_TEXT)
        assert not frame.exists()

    def test_a_password_manager_process_is_withheld_even_with_bland_text(
        self, tmp_path, isolated_config
    ):
        frame, row, sight, _ = _process(tmp_path, "All Items  Logins  Edit", app_name="1Password.exe")
        assert row[1] in (None, "")
        assert not frame.exists()
        sight.emit_ocr.assert_not_called()

    def test_an_unattributed_second_monitor_frame_is_checked_on_content(
        self, tmp_path, isolated_config
    ):
        frame, row, sight, _ = _process(tmp_path, BITWARDEN_TEXT, app_name="", window_title="")
        assert row[1] in (None, "")
        assert not frame.exists()

    def test_ordinary_text_is_still_stored(self, tmp_path, isolated_config):
        frame, row, sight, _ = _process(tmp_path, ORDINARY_TEXT, app_name="Code.exe",
                                        window_title="app.py - ContextPulse")
        assert "run_capture_loop" in (row[1] or "")
        assert row[0] == "app.py - ContextPulse"
        assert frame.with_suffix(".txt").exists()
        sight.emit_ocr.assert_called_once()


class TestStoredRowsAreFilteredOnContent:
    """Rows stored before the fix must not come back out of the MCP tools."""

    def test_search_history_hides_a_stored_vault_row(self, tmp_path, isolated_config):
        from contextpulse_sight import mcp_server

        original_db = mcp_server._activity_db
        db = ActivityDB(db_path=tmp_path / "test.db")
        now = time.time()
        a = db.record(now, "PERSONAL", "chrome.exe")
        db.update_ocr(a, VAULT_TEXT + " Amazon", 0.9)
        b = db.record(now, "notes", "Code.exe")
        db.update_ocr(b, "Amazon order notes", 0.9)
        try:
            mcp_server._activity_db = db
            result = mcp_server.search_history("Amazon", minutes_ago=60)
            assert "1password" not in result.lower()
            assert "Amazon order notes" in result
            assert "1 result(s) hidden" in result
        finally:
            mcp_server._activity_db = original_db
            db.close()
