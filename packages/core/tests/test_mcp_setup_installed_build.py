# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""The installed build runs the MCP client setup the installer calls.

installer.iss runs ``ContextPulseCLI.exe -m contextpulse_sight.setup install
claude-code`` and its uninstaller runs ``... uninstall claude-code``. A frozen
build has no ``python -m``, so daemon.main() must dispatch that module, never
fall through to starting a daemon (which would never return to the installer).

conftest.py mocks tkinter / pystray / windll before the daemon import.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from contextpulse_core import daemon as d
from contextpulse_sight import setup as sight_setup

REPO = Path(__file__).resolve().parents[3]


def _no_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    boom = MagicMock(side_effect=AssertionError("daemon path must not run"))
    monkeypatch.setattr(d, "_acquire_single_instance_or_exit", boom)
    monkeypatch.setattr(d, "_refuse_if_session_0", boom)
    monkeypatch.setattr(d, "ContextPulseDaemon", boom)
    monkeypatch.setattr(d, "_setup_logging", boom)


@pytest.mark.parametrize("args", [["install", "claude-code"], ["uninstall", "claude-code"]])
def test_main_dispatches_mcp_setup_without_the_daemon(
    monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    _no_daemon(monkeypatch)
    seen: dict[str, list[str]] = {}

    def fake_main(argv: list[str]) -> int:
        seen["argv"] = argv
        return 0

    monkeypatch.setattr(sight_setup, "main", fake_main)
    monkeypatch.setattr(sys, "argv", ["ContextPulseCLI.exe", "-m", d.MCP_SETUP_MODULE, *args])
    with pytest.raises(SystemExit) as exc:
        d.main()
    assert exc.value.code == 0
    assert seen["argv"] == args


def test_mcp_setup_exit_code_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_daemon(monkeypatch)
    monkeypatch.setattr(sight_setup, "main", lambda argv: 1)
    monkeypatch.setattr(
        sys, "argv", ["ContextPulseCLI.exe", "-m", d.MCP_SETUP_MODULE, "install", "claude-code"]
    )
    with pytest.raises(SystemExit) as exc:
        d.main()
    assert exc.value.code == 1


def test_installer_runs_exactly_what_the_build_dispatches() -> None:
    """installer.iss and daemon.main must name the same module and verbs."""
    iss = (REPO / "installer.iss").read_text(encoding="utf-8")
    assert f"-m {d.MCP_SETUP_MODULE} install claude-code" in iss
    assert f"-m {d.MCP_SETUP_MODULE} uninstall claude-code" in iss
    assert d.MCP_SETUP_MODULE == "contextpulse_sight.setup"
