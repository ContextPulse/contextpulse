# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""The welcome dialog says whether Claude Code already has the recall tools.

The installer adds the ContextPulse server to ~/.claude.json by default (task
mcpclaude). A first-run user who was told to fetch a token and paste config
would redo a finished step; one who keeps typing into a Claude Code session
opened before the install gets no recall tools, because Claude Code reads its
MCP servers when a session starts. So: configured -> say to start a new
session; not configured or unreadable -> keep the manual setup line.
"""

import json
from pathlib import Path

from contextpulse_core import first_run, mcp_auth

MANUAL = "Your AI agent needs an access token"


def _write(path: Path, servers: dict) -> Path:
    path.write_text(json.dumps({"numStartups": 3, "mcpServers": servers}), encoding="utf-8")
    return path


def test_configured_entry_says_start_a_new_session(tmp_path):
    cfg = _write(
        tmp_path / ".claude.json",
        {
            mcp_auth.SERVER_NAME: {
                "type": "http",
                "url": mcp_auth.endpoint_url(),
                "headers": {"Authorization": "Bearer x"},
            },
        },
    )
    text = " ".join(first_run.claude_code_mcp_notice(cfg).split())
    assert "new Claude Code session" in text
    assert MANUAL not in text


def test_no_entry_keeps_the_manual_setup_line(tmp_path):
    cfg = _write(tmp_path / ".claude.json", {"other": {"type": "http", "url": "http://x/mcp"}})
    text = " ".join(first_run.claude_code_mcp_notice(cfg).split())
    assert MANUAL in text
    assert "new Claude Code session" not in text


def test_entry_pointing_elsewhere_is_not_ours(tmp_path):
    cfg = _write(
        tmp_path / ".claude.json",
        {
            mcp_auth.SERVER_NAME: {"type": "http", "url": "http://127.0.0.1:9999/mcp"},
        },
    )
    assert MANUAL in first_run.claude_code_mcp_notice(cfg)


def test_missing_file_keeps_the_manual_setup_line(tmp_path):
    assert MANUAL in first_run.claude_code_mcp_notice(tmp_path / "absent.json")


def test_unparseable_file_keeps_the_manual_setup_line(tmp_path):
    cfg = tmp_path / ".claude.json"
    cfg.write_text("{not json", encoding="utf-8")
    assert MANUAL in first_run.claude_code_mcp_notice(cfg)


def test_non_object_servers_keeps_the_manual_setup_line(tmp_path):
    cfg = tmp_path / ".claude.json"
    cfg.write_text(json.dumps({"mcpServers": ["contextpulse"]}), encoding="utf-8")
    assert MANUAL in first_run.claude_code_mcp_notice(cfg)
