"""daemon.main() runs `--transcribe FILE` itself: no daemon, no lock, no log file.

Without this an unknown flag falls through to starting a daemon, which from the
console exe either takes the single-instance lock or exits "already running".
conftest.py mocks tkinter / pystray / windll before the daemon import.
"""

from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock

import pytest
from contextpulse_core import daemon as d


def _no_daemon(monkeypatch):
    boom = MagicMock(side_effect=AssertionError("daemon path must not run"))
    for name in ("_acquire_single_instance_or_exit", "_refuse_if_session_0", "ContextPulseDaemon", "_setup_logging"):
        monkeypatch.setattr(d, name, boom)


def _fake_cli(monkeypatch, rc: int):
    mod = types.ModuleType("contextpulse_voice.transcribe_cli")
    seen = {}
    mod.handles = lambda argv: any(a.split("=", 1)[0] == "--transcribe" for a in argv)
    mod.main = lambda argv: seen.setdefault("argv", argv) and rc
    monkeypatch.setitem(sys.modules, "contextpulse_voice.transcribe_cli", mod)
    return seen


@pytest.mark.parametrize("argv", [["--transcribe", "a.wav"], ["--transcribe=a.wav", "--model", "base"]])
def test_main_runs_transcribe_without_the_daemon(monkeypatch, argv):
    _no_daemon(monkeypatch)
    seen = _fake_cli(monkeypatch, 0)
    monkeypatch.setattr(sys, "argv", ["ContextPulseCLI.exe", *argv])
    with pytest.raises(SystemExit) as exc:
        d.main()
    assert exc.value.code == 0
    assert seen["argv"] == argv


def test_main_transcribe_exit_code_propagates(monkeypatch):
    _no_daemon(monkeypatch)
    _fake_cli(monkeypatch, 3)
    monkeypatch.setattr(sys, "argv", ["ContextPulseCLI.exe", "--transcribe", "a.wav"])
    with pytest.raises(SystemExit) as exc:
        d.main()
    assert exc.value.code == 3


def test_main_transcribe_without_voice_package_exits_two(monkeypatch, capsys):
    _no_daemon(monkeypatch)
    monkeypatch.setitem(sys.modules, "contextpulse_voice.transcribe_cli", None)  # ImportError on import
    monkeypatch.setattr(sys, "argv", ["ContextPulseCLI.exe", "--transcribe", "a.wav"])
    with pytest.raises(SystemExit) as exc:
        d.main()
    assert exc.value.code == 2
    assert "voice" in capsys.readouterr().err.lower()
