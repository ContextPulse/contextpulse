"""Auto-context from the installed Windows build (PyInstaller, no Python on PATH).

The installer ships ContextPulse.exe (windowed, no stdout) and ContextPulseCLI.exe
(console twin, same code). A frozen build has no ``python -m`` to call, so:

  * daemon.main() must run ``-m contextpulse_core.auto_context <cmd>`` itself,
    without starting the daemon or taking the single-instance lock;
  * the hook that ``install`` registers must call ContextPulseCLI.exe, because a
    Claude Code hook reads the block from stdout and the windowed exe has none.

conftest.py mocks tkinter / pystray / windll before the daemon import.
"""

from __future__ import annotations

import sys
from unittest.mock import MagicMock

import pytest
from contextpulse_core import auto_context as ac
from contextpulse_core import daemon as d

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="the hook command is built for the Windows install layout"
)


APP = r"C:\Program Files\ContextPulse"


def _no_daemon(monkeypatch):
    boom = MagicMock(side_effect=AssertionError("daemon path must not run"))
    monkeypatch.setattr(d, "_acquire_single_instance_or_exit", boom)
    monkeypatch.setattr(d, "_refuse_if_session_0", boom)
    monkeypatch.setattr(d, "ContextPulseDaemon", boom)
    monkeypatch.setattr(d, "_setup_logging", boom)


# -- daemon.main() dispatch ---------------------------------------------------


@pytest.mark.parametrize("cmd", [["hook"], ["status"], ["install", "--yes"], ["off"]])
def test_main_runs_auto_context_module_without_the_daemon(monkeypatch, cmd):
    _no_daemon(monkeypatch)
    seen = {}
    monkeypatch.setattr(ac, "main", lambda a: seen.setdefault("argv", a) and 0)
    monkeypatch.setattr(sys, "argv", ["ContextPulseCLI.exe", "-m", ac.HOOK_MARKER, *cmd])
    with pytest.raises(SystemExit) as exc:
        d.main()
    assert exc.value.code == 0
    assert seen["argv"] == cmd


def test_main_auto_context_exit_code_propagates(monkeypatch):
    _no_daemon(monkeypatch)
    monkeypatch.setattr(ac, "main", lambda a: 1)
    monkeypatch.setattr(sys, "argv", ["ContextPulseCLI.exe", "-m", ac.HOOK_MARKER, "show"])
    with pytest.raises(SystemExit) as exc:
        d.main()
    assert exc.value.code == 1


def test_main_other_module_flag_is_not_auto_context(monkeypatch):
    """Only the exact module name dispatches; anything else is not swallowed by it."""
    called = MagicMock()
    monkeypatch.setattr(ac, "main", called)
    monkeypatch.setattr(sys, "argv", ["ContextPulse.exe", "-m", "contextpulse_core.other", "x"])
    assert d._auto_context_argv(sys.argv[1:]) is None
    called.assert_not_called()


# -- hook_command() -----------------------------------------------------------


@pytest.mark.parametrize("running", ["ContextPulse.exe", "ContextPulseCLI.exe"])
def test_frozen_hook_command_calls_the_console_twin(monkeypatch, running):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", APP + "\\" + running)
    cmd = ac.hook_command()
    assert cmd == '"C:/Program Files/ContextPulse/ContextPulseCLI.exe" -m contextpulse_core.auto_context hook'
    # uninstall/installed recognise it as ours
    assert ac._is_our_hook({"type": "command", "command": cmd})


def test_source_hook_command_unchanged(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Py\python.exe")
    assert ac.hook_command() == '"C:/Py/python.exe" -m contextpulse_core.auto_context hook'


def test_explicit_python_wins_even_when_frozen(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert ac.hook_command(r"C:\Py\python.exe").startswith('"C:/Py/python.exe"')


def test_frozen_install_registers_the_console_twin(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", APP + "\\ContextPulse.exe")
    settings = tmp_path / "settings.json"
    assert ac.install(settings) is True
    text = settings.read_text(encoding="utf-8")
    assert "ContextPulseCLI.exe" in text
    assert ac.installed(settings) is True
    assert ac.uninstall(settings) is True
    assert ac.installed(settings) is False


def test_cli_invocation_names_the_installed_command(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", APP + "\\ContextPulse.exe")
    assert ac.cli_invocation() == '"C:/Program Files/ContextPulse/ContextPulseCLI.exe" -m contextpulse_core.auto_context'
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert ac.cli_invocation() == "python -m contextpulse_core.auto_context"
