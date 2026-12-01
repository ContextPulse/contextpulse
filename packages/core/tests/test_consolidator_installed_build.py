# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""The installed build runs the fact consolidator, and refuses any other -m.

A frozen build has no ``python -m``; daemon.main() dispatches the modules it
supports. Before 2026-12-01 only auto-context was dispatched, so
``ContextPulseCLI.exe -m contextpulse_core.probe_consolidator --help`` fell
through to starting a daemon and never returned (install smoke run 46628314009
hung in its new consolidator check until cancelled).

conftest.py mocks tkinter / pystray / windll before the daemon import.
"""

from __future__ import annotations

import sys
from unittest.mock import MagicMock

import pytest
from contextpulse_core import daemon as d
from contextpulse_core import probe_consolidator as pc


def _no_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    boom = MagicMock(side_effect=AssertionError("daemon path must not run"))
    monkeypatch.setattr(d, "_acquire_single_instance_or_exit", boom)
    monkeypatch.setattr(d, "_refuse_if_session_0", boom)
    monkeypatch.setattr(d, "ContextPulseDaemon", boom)
    monkeypatch.setattr(d, "_setup_logging", boom)


@pytest.mark.parametrize("args", [["--help"], ["--hours", "6"], []])
def test_main_runs_consolidator_without_the_daemon(monkeypatch: pytest.MonkeyPatch, args: list[str]) -> None:
    _no_daemon(monkeypatch)
    seen: dict[str, list[str]] = {}

    def fake_main(argv: list[str]) -> int:
        seen["argv"] = argv
        return 0

    monkeypatch.setattr(pc, "main", fake_main)
    monkeypatch.setattr(sys, "argv", ["ContextPulseCLI.exe", "-m", d.CONSOLIDATOR_MODULE, *args])
    with pytest.raises(SystemExit) as exc:
        d.main()
    assert exc.value.code == 0
    assert seen["argv"] == args


def test_consolidator_exit_code_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_daemon(monkeypatch)
    monkeypatch.setattr(pc, "main", lambda argv: 3)
    monkeypatch.setattr(sys, "argv", ["ContextPulseCLI.exe", "-m", d.CONSOLIDATOR_MODULE])
    with pytest.raises(SystemExit) as exc:
        d.main()
    assert exc.value.code == 3


@pytest.mark.parametrize("argv", [["-m", "contextpulse_core.other"], ["-m"]])
def test_unknown_module_is_refused_not_a_daemon(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    _no_daemon(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["ContextPulseCLI.exe", *argv])
    with pytest.raises(SystemExit) as exc:
        d.main()
    assert exc.value.code == 2
    assert "Unknown module for -m" in capsys.readouterr().err


def test_real_consolidator_help_through_daemon_main(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No fake: the dispatch reaches the real argparse and exits 0 on --help."""
    _no_daemon(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["ContextPulseCLI.exe", "-m", d.CONSOLIDATOR_MODULE, "--help"])
    with pytest.raises(SystemExit) as exc:
        d.main()
    assert exc.value.code == 0
    assert "--hours" in capsys.readouterr().out
