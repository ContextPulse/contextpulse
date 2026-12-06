# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""The fact consolidator finds the Claude Code CLI the way Windows installs it.

cp-consolidator-bare-claude-name (Vera, release review of 0.1.5, journal row
47332): call_claude started a bare ``claude`` with a list argv and no shell.
CreateProcess appends only ``.exe`` and ignores PATHEXT, so on a PC whose CLI
is the npm shim (``claude.cmd``) every scheduled pass raised FileNotFoundError
and the failure showed up only in the log. The CLI is now resolved through
``contextpulse_voice.llm_backend.find_claude`` (shutil.which, which honours
PATHEXT), and a missing CLI fails with its own exit code and message.

The shim test runs a real ``claude.cmd`` through a real CreateProcess. It
does not mock subprocess: the bug lived in how Windows resolves the name.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "packages" / "core" / "src" / "contextpulse_core" / "probe_consolidator.py"
)

_ENVELOPE = '{"type":"result","is_error":false,"result":"[]","usage":{}}'


def _load_consolidator():
    spec = importlib.util.spec_from_file_location("probe_consolidator_cli_test", _SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def consolidator():
    return _load_consolidator()


def _system32() -> str:
    return str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32")


@pytest.mark.skipif(sys.platform != "win32", reason="the .cmd shim exists only on Windows")
def test_a_pass_runs_when_only_the_npm_cmd_shim_is_on_path(
    consolidator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only claude.cmd on PATH (the npm install shape): the CLI must still start.

    Fails before the fix with FileNotFoundError from CreateProcess.
    """
    bindir = tmp_path / "npm"
    bindir.mkdir()
    args_file = bindir / "args.txt"
    (bindir / "claude.cmd").write_text(
        "@echo off\r\n"
        f'echo %* > "{args_file}"\r\n'
        f"echo {_ENVELOPE}\r\n",
        encoding="ascii",
    )
    monkeypatch.setenv("PATH", f"{bindir};{_system32()}")
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")

    text, _elapsed = consolidator.call_claude("prompt on stdin", timeout=60)

    assert text == "[]"
    received = args_file.read_text(encoding="ascii", errors="replace")
    # The locked flags and the whole system prompt survived cmd.exe.
    assert "--safe-mode" in received
    assert "--strict-mcp-config" in received
    assert "Reply with the JSON array only." in received


# npm's own shim body (cmd-shim), as installed for every global package on
# Windows; only the script path differs. Copied from a real %APPDATA%\npm\*.cmd.
_NPM_SHIM = (
    "@ECHO off\r\n"
    "GOTO start\r\n"
    ":find_dp0\r\n"
    "SET dp0=%~dp0\r\n"
    "EXIT /b\r\n"
    ":start\r\n"
    "SETLOCAL\r\n"
    "CALL :find_dp0\r\n"
    "\r\n"
    'IF EXIST "%dp0%\\node.exe" (\r\n'
    '  SET "_prog=%dp0%\\node.exe"\r\n'
    ") ELSE (\r\n"
    '  SET "_prog=node"\r\n'
    "  SET PATHEXT=%PATHEXT:;.JS;=;%\r\n"
    ")\r\n"
    "\r\n"
    'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  '
    '"%dp0%\\node_modules\\fake-claude\\cli.js" %*\r\n'
)

# Stands in for the CLI: records argv and stdin, prints a result envelope.
_FAKE_CLI_JS = r"""
const fs = require("fs");
const path = require("path");
const input = fs.readFileSync(0, "utf8");
fs.writeFileSync(path.join(__dirname, "seen.json"),
  JSON.stringify({argv: process.argv.slice(2), stdin: input}));
process.stdout.write(JSON.stringify({type: "result", is_error: false, result: "[]", usage: {}}));
"""


@pytest.mark.skipif(sys.platform != "win32", reason="the .cmd shim exists only on Windows")
def test_a_pass_runs_through_npms_real_shim_and_node(
    consolidator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """npm's cmd-shim forwards argv with %* and stdin to node; both arrive intact."""
    import json
    import shutil

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    bindir = tmp_path / "npm"
    pkg = bindir / "node_modules" / "fake-claude"
    pkg.mkdir(parents=True)
    (pkg / "cli.js").write_text(_FAKE_CLI_JS, encoding="utf-8")
    (bindir / "claude.cmd").write_text(_NPM_SHIM, encoding="ascii")
    monkeypatch.setenv("PATH", f"{bindir};{Path(node).parent};{_system32()}")
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    prompt = "line one\nline two with 100% & <tags> é\n" * 50

    text, _elapsed = consolidator.call_claude(prompt, timeout=60)

    assert text == "[]"
    seen = json.loads((pkg / "seen.json").read_text(encoding="utf-8"))
    # Text-mode stdin on Windows writes \n as \r\n for any child, shim or not.
    assert seen["stdin"].splitlines() == prompt.splitlines()
    argv = seen["argv"]
    assert argv[0] == "-p"
    assert argv[argv.index("--system-prompt") + 1] == consolidator.DISTILLER_SYSTEM_PROMPT
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--model") + 1] == consolidator.CONSOLIDATOR_MODEL


# Stands in for a CLI that never answers: records its pid, then holds stdout open.
_HANGING_CLI_JS = r"""
const fs = require("fs");
const path = require("path");
fs.writeFileSync(path.join(__dirname, "pid.txt"), String(process.pid));
setInterval(() => {}, 1000);
"""


@pytest.mark.skipif(sys.platform != "win32", reason="the .cmd shim exists only on Windows")
def test_a_hung_cli_behind_npms_shim_is_killed_at_the_timeout(
    consolidator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cp-consolidator-npm-timeout-hang (Vera, 0.1.5 addendum 2).

    subprocess.run's timeout killed only claude.cmd's cmd.exe, then waited with
    no bound for node, which still held the pipes, to close them. The call must
    end near its timeout, raise TimeoutExpired, and leave no node behind.
    """
    import shutil
    import subprocess
    import time

    import psutil

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    bindir = tmp_path / "npm"
    pkg = bindir / "node_modules" / "fake-claude"
    pkg.mkdir(parents=True)
    (pkg / "cli.js").write_text(_HANGING_CLI_JS, encoding="utf-8")
    (bindir / "claude.cmd").write_text(_NPM_SHIM, encoding="ascii")
    monkeypatch.setenv("PATH", f"{bindir};{Path(node).parent};{_system32()}")
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")

    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        consolidator.call_claude("prompt", timeout=3)
    took = time.monotonic() - start

    assert took < 15, f"call_claude took {took:.1f}s for a 3 s timeout"
    node_pid = int((pkg / "pid.txt").read_text(encoding="ascii"))
    deadline = time.monotonic() + 5
    while psutil.pid_exists(node_pid) and time.monotonic() < deadline:
        time.sleep(0.2)
    alive = psutil.pid_exists(node_pid)
    if alive:  # do not leave a stray node on the test machine
        psutil.Process(node_pid).kill()
    assert not alive, "the hung CLI's node process survived the timeout"


def test_a_missing_cli_raises_its_own_error_naming_the_fix(
    consolidator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))

    with pytest.raises(consolidator.ClaudeCLINotFound) as err:
        consolidator.call_claude("prompt", timeout=5)

    assert "Claude Code" in str(err.value)
    assert "PATH" in str(err.value)


def test_main_exits_with_the_cli_missing_code_and_records_the_run(
    consolidator, tmp_path: Path
) -> None:
    import json
    import sqlite3

    from contextpulse_core import probe

    adb = tmp_path / "activity.db"
    conn = sqlite3.connect(str(adb))
    conn.execute(
        "CREATE TABLE events (event_id TEXT, timestamp REAL, modality TEXT, "
        "event_type TEXT, app_name TEXT, window_title TEXT, payload TEXT)"
    )
    conn.execute(
        "INSERT INTO events VALUES (?,?,?,?,?,?,?)",
        ("e1", 9_999_999_999.0, "touch", "text", "App", "Win", json.dumps({"text": "x"})),
    )
    conn.commit()
    conn.close()
    pdb = tmp_path / "probe.db"

    with patch.object(consolidator, "find_claude", return_value=None):
        rc = consolidator.main(
            ["--hours", "999999", "--activity-db", str(adb), "--probe-db", str(pdb)]
        )

    assert rc == consolidator.EXIT_CLI_NOT_FOUND
    assert rc not in (0, 1)
    pconn = probe.connect_probe(pdb)
    [(error,)] = pconn.execute("SELECT error FROM probe_runs").fetchall()
    pconn.close()
    assert "Claude Code" in error


@pytest.mark.parametrize("bad", ["100%", "a & b", "a | b", "x^y", 'say "hi"', "two\nlines"])
def test_a_shim_refuses_an_argument_cmd_exe_would_rewrite(consolidator, bad: str) -> None:
    """A .cmd runs through cmd.exe, which expands % and splits on & | ^ and newlines.

    The distiller's argv is fixed text today; this guard keeps a future edit
    from sending a silently rewritten prompt to the model.
    """
    with pytest.raises(consolidator.ClaudeCLINotFound):
        consolidator.check_shim_argv(r"C:\npm\claude.cmd", ["-p", "--system-prompt", bad])


def test_a_native_exe_takes_any_argument(consolidator) -> None:
    consolidator.check_shim_argv(r"C:\bin\claude.exe", ["-p", "100% & more"])


def test_the_real_distiller_argv_passes_the_shim_check(consolidator) -> None:
    cmd = consolidator.build_cli_command(exe=r"C:\npm\claude.cmd")
    consolidator.check_shim_argv(cmd[0], cmd[1:])
    assert cmd[0] == r"C:\npm\claude.cmd"
    assert cmd[1] == "-p"
