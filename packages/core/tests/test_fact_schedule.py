# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""The installed daemon distils facts on a schedule only when the person opts in.

cp-first-answer-has-no-facts: an installed ContextPulse carries the consolidator
(f9bb693, 4969976) but nothing ran it, so facts_about/context_at stayed raw on
every stranger's machine. The schedule is OFF by default because a pass sends
screen text to a Claude model; turning it on is the person's choice, and the
network notice already says "the fact consolidator (only when run or scheduled)".

conftest.py mocks tkinter / pystray / windll before the daemon import.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from contextpulse_core import config as cfg
from contextpulse_core import fact_schedule as fs
from contextpulse_core.daemon import CONSOLIDATOR_MODULE

H = 3600.0


# -- default and config ------------------------------------------------------


def test_schedule_is_off_by_default() -> None:
    assert cfg._DEFAULTS[fs.CONFIG_KEY] == 0


def test_hours_are_clamped_to_a_day(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "CONFIG_FILE", tmp_path / "config.json")
    cfg.clear_config_cache()
    (tmp_path / "config.json").write_text(json.dumps({fs.CONFIG_KEY: 500}), encoding="utf-8")
    cfg.clear_config_cache()
    assert cfg.load_config()[fs.CONFIG_KEY] == 24
    (tmp_path / "config.json").write_text(json.dumps({fs.CONFIG_KEY: -3}), encoding="utf-8")
    cfg.clear_config_cache()
    assert cfg.load_config()[fs.CONFIG_KEY] == 0
    cfg.clear_config_cache()


def test_set_hours_writes_only_that_key_and_reads_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(cfg, "APPDATA_DIR", tmp_path)
    (tmp_path / "config.json").write_text(json.dumps({"clipboard_enabled": False}), encoding="utf-8")
    cfg.clear_config_cache()
    assert fs.set_hours(6) is True
    on_disk = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert on_disk == {"clipboard_enabled": False, fs.CONFIG_KEY: 6}
    assert fs.set_hours(0) is True
    on_disk = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert on_disk == {"clipboard_enabled": False}
    cfg.clear_config_cache()


@pytest.mark.parametrize("save_clears_cache", [True, False], ids=["tray-save", "other-writer"])
def test_off_and_on_are_seen_on_every_read_without_a_cache_clear(
    isolated_config: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, save_clears_cache: bool
) -> None:
    """The tray's off switch reaches the schedule on the very next read.

    Reviewers of 0.1.5 asked whether the parsed-config cache could hand the
    schedule thread a stale "on" after the tray wrote "off". The cache key is
    the file's path AND bytes (config._read_json_layer), so any write is a new
    key. The "other-writer" case disables the cache clear that save_config
    does, which is what a write from another process looks like: only the
    content key can make the change visible. Five off/on cycles, no clear.
    """
    _appdata, config_file = isolated_config
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(json.dumps({"clipboard_enabled": False}), encoding="utf-8")
    if not save_clears_cache:
        monkeypatch.setattr(cfg, "clear_config_cache", lambda: None)
    schedule = fs.FactSchedule()  # the daemon's own reader: get_hours=current_hours

    assert schedule._get_hours() == 0  # parse once, so the cache is warm
    seen = []
    for _ in range(5):
        assert fs.set_hours(6) is True
        seen.append(schedule._get_hours())
        assert fs.set_hours(0) is True
        seen.append(schedule._get_hours())
    assert seen == [6.0, 0.0] * 5


# -- when a pass is due --------------------------------------------------------


def test_never_due_when_off() -> None:
    assert fs.is_due(now=10 * H, enabled_at=0.0, last_run_at=None, hours=0) is False


def test_first_pass_waits_the_first_delay_then_runs() -> None:
    t0 = 1000.0
    assert fs.is_due(now=t0 + fs.FIRST_DELAY_S - 1, enabled_at=t0, last_run_at=None, hours=6) is False
    assert fs.is_due(now=t0 + fs.FIRST_DELAY_S, enabled_at=t0, last_run_at=None, hours=6) is True


def test_later_passes_wait_the_interval() -> None:
    last = 5000.0
    assert fs.is_due(now=last + 6 * H - 1, enabled_at=0.0, last_run_at=last, hours=6) is False
    assert fs.is_due(now=last + 6 * H, enabled_at=0.0, last_run_at=last, hours=6) is True


# -- the command --------------------------------------------------------------


def test_command_from_source_runs_the_module() -> None:
    cmd = fs.consolidator_command(6, executable="C:/py/python.exe", frozen=False)
    assert cmd == [str(Path("C:/py/python.exe")), "-m", CONSOLIDATOR_MODULE, "--hours", "6"]


def test_command_when_frozen_prefers_the_cli_next_to_the_daemon(tmp_path: Path) -> None:
    gui = tmp_path / "ContextPulse.exe"
    cli = tmp_path / "ContextPulseCLI.exe"
    gui.write_bytes(b"")
    cli.write_bytes(b"")
    cmd = fs.consolidator_command(6, executable=str(gui), frozen=True)
    assert cmd[0] == str(cli)
    assert cmd[1:] == ["-m", CONSOLIDATOR_MODULE, "--hours", "6"]


def test_command_when_frozen_without_a_cli_uses_its_own_exe(tmp_path: Path) -> None:
    gui = tmp_path / "ContextPulse.exe"
    gui.write_bytes(b"")
    assert fs.consolidator_command(6, executable=str(gui), frozen=True)[0] == str(gui)


# -- the scheduler itself -------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def _schedule(hours: list[float], runs: list[list[str]], rc: int = 0) -> tuple[fs.FactSchedule, _Clock]:
    clock = _Clock()

    def run(cmd: list[str]) -> int:
        runs.append(cmd)
        return rc

    return fs.FactSchedule(get_hours=lambda: hours[0], run=run, clock=clock), clock


def test_off_never_runs() -> None:
    runs: list[list[str]] = []
    s, clock = _schedule([0], runs)
    for _ in range(50):
        clock.t += H
        s.tick()
    assert runs == []


def test_on_runs_once_after_delay_then_every_interval() -> None:
    runs: list[list[str]] = []
    s, clock = _schedule([6], runs)
    s.tick()  # enabled now
    clock.t += fs.FIRST_DELAY_S - 1
    assert s.tick() is False
    clock.t += 1
    assert s.tick() is True
    assert len(runs) == 1 and runs[0][-2:] == ["--hours", "6"]
    clock.t += 6 * H - 1
    assert s.tick() is False
    clock.t += 1
    assert s.tick() is True
    assert len(runs) == 2


def test_a_failed_pass_waits_the_interval_instead_of_retrying_every_tick() -> None:
    runs: list[list[str]] = []
    s, clock = _schedule([6], runs, rc=1)
    s.tick()
    clock.t += fs.FIRST_DELAY_S
    s.tick()
    for _ in range(10):
        clock.t += fs.CHECK_EVERY_S
        s.tick()
    assert len(runs) == 1


def test_turning_it_off_and_on_restarts_the_first_delay() -> None:
    runs: list[list[str]] = []
    hours = [6.0]
    s, clock = _schedule(hours, runs)
    s.tick()
    clock.t += fs.FIRST_DELAY_S
    s.tick()
    assert len(runs) == 1
    hours[0] = 0
    clock.t += 60
    s.tick()
    hours[0] = 6
    s.tick()
    clock.t += fs.FIRST_DELAY_S
    assert s.tick() is True
    assert len(runs) == 2


def test_a_run_that_raises_does_not_kill_the_thread() -> None:
    clock = _Clock()
    calls: list[int] = []

    def boom(cmd: list[str]) -> int:
        calls.append(1)
        raise OSError("cli vanished")

    s = fs.FactSchedule(get_hours=lambda: 6, run=boom, clock=clock)
    s.tick()
    clock.t += fs.FIRST_DELAY_S
    assert s.tick() is True  # logged, not raised
    assert calls == [1]


def test_the_thread_runs_and_stops_on_its_own_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fs, "CHECK_EVERY_S", 0.01)
    monkeypatch.setattr(fs, "FIRST_DELAY_S", 0.0)
    ran = threading.Event()

    def run(cmd: list[str]) -> int:
        ran.set()
        return 0

    stop = threading.Event()
    s = fs.FactSchedule(get_hours=lambda: 6, run=run)
    t = s.start(stop)
    assert ran.wait(5), "the schedule thread never ran a pass"
    stop.set()
    t.join(5)
    assert not t.is_alive()


# -- daemon wiring ----------------------------------------------------------------


@pytest.mark.skipif(
    sys.platform == "darwin",
    reason=(
        "Drives the pystray tray menu (_create_tray_menu). daemon.py imports pystray "
        "only off macOS, and the macOS tray (tray_macos.py) has no 'Distil facts' item, "
        "so contextpulse_core.daemon.pystray does not exist here and there is no menu "
        "path to test. Same convention as test_daemon.py's keep-alive test."
    ),
)
def test_tray_toggle_turns_the_schedule_on_and_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextpulse_core import daemon as d

    items: list[tuple] = []

    def fake_item(*args, **kwargs):
        items.append((args, kwargs))
        return object()

    monkeypatch.setattr(d.pystray, "MenuItem", fake_item)
    monkeypatch.setattr(d.pystray, "Menu", MagicMock())
    hours = [0.0]
    saved: list[int] = []
    monkeypatch.setattr(fs, "current_hours", lambda: hours[0])

    def fake_set(v: int) -> bool:
        saved.append(v)
        hours[0] = v
        return True

    monkeypatch.setattr(fs, "set_hours", fake_set)
    daemon = object.__new__(d.ContextPulseDaemon)
    daemon._sight_app = None
    daemon._create_tray_menu()
    facts = [(a, k) for a, k in items if a and isinstance(a[0], str) and a[0].startswith("Distil facts")]
    assert len(facts) == 1, [a[0] for a, _ in items if a]
    args, kwargs = facts[0]
    assert "sends captured text to Claude" in args[0]
    assert kwargs["checked"](None) is False
    args[1]()
    assert saved == [fs.TRAY_HOURS] and kwargs["checked"](None) is True
    args[1]()
    assert saved == [fs.TRAY_HOURS, 0] and kwargs["checked"](None) is False


def test_daemon_starts_the_schedule_with_its_stop_event() -> None:
    import inspect

    from contextpulse_core import daemon as d

    src = inspect.getsource(d.ContextPulseDaemon)
    assert "FactSchedule(on_failure=self._on_fact_pass_failed)" in src
    assert "self._fact_schedule.start(self.stop_event)" in src


# -- a pass must not outlive the daemon (0.1.5 review pass 1, finding I2) ---------

_TREE_SCRIPT = """
import subprocess, sys, time
from pathlib import Path
grand = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
Path(sys.argv[1]).write_text(str(grand.pid))
time.sleep(120)
"""


def _alive(pid: int) -> bool:
    import psutil

    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _run_tree_in_thread(tmp_path: Path, stop: threading.Event) -> tuple[threading.Thread, list, Path]:
    script = tmp_path / "tree.py"
    script.write_text(_TREE_SCRIPT, encoding="utf-8")
    pid_file = tmp_path / "grandchild.pid"
    result: list = []
    t = threading.Thread(
        target=lambda: result.append(fs.run_pass([sys.executable, str(script), str(pid_file)], stop)),
        daemon=True,
    )
    t.start()
    for _ in range(200):
        if pid_file.exists() and pid_file.read_text():
            break
        threading.Event().wait(0.05)
    assert pid_file.exists(), "the child never started its grandchild"
    return t, result, pid_file


def test_run_pass_kills_the_whole_tree_when_the_daemon_stops(tmp_path: Path) -> None:
    stop = threading.Event()
    t, result, pid_file = _run_tree_in_thread(tmp_path, stop)
    grand = int(pid_file.read_text())
    assert _alive(grand)
    stop.set()
    t.join(15)
    assert not t.is_alive(), "run_pass did not return after the stop event"
    assert result and result[0] != 0
    for _ in range(50):
        if not _alive(grand):
            break
        threading.Event().wait(0.1)
    assert not _alive(grand), "the consolidator's own child (claude) outlived the stop"


def test_run_pass_kills_the_whole_tree_on_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fs, "RUN_TIMEOUT_S", 2)
    t, result, pid_file = _run_tree_in_thread(tmp_path, threading.Event())
    grand = int(pid_file.read_text())
    t.join(20)
    assert not t.is_alive(), "run_pass ignored its timeout"
    assert result and result[0] != 0
    for _ in range(50):
        if not _alive(grand):
            break
        threading.Event().wait(0.1)
    assert not _alive(grand), "a timed-out pass left its child running"


def test_run_pass_returns_the_exit_code_and_logs_stderr(caplog: pytest.LogCaptureFixture) -> None:
    cmd = [sys.executable, "-c", "import sys; sys.stderr.write('boom-tail'); sys.exit(3)"]
    with caplog.at_level("WARNING"):
        assert fs.run_pass(cmd, threading.Event()) == 3
    assert "boom-tail" in caplog.text
    assert fs.run_pass([sys.executable, "-c", "pass"], threading.Event()) == 0


def test_default_runner_gets_the_daemons_stop_event(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list = []
    monkeypatch.setattr(fs, "run_pass", lambda cmd, stop=None: seen.append(stop) or 0)
    now = [1000.0]
    s = fs.FactSchedule(get_hours=lambda: 6, clock=lambda: now[0])
    stop = threading.Event()
    s.start(stop).join(0)
    stop.set()
    s.tick()
    now[0] += fs.FIRST_DELAY_S
    assert s.tick() is True
    assert seen == [stop]


def test_daemon_stop_waits_for_the_schedule_thread() -> None:
    from contextpulse_core import daemon as d

    daemon = object.__new__(d.ContextPulseDaemon)
    daemon.stop_event = threading.Event()
    finished = threading.Event()

    def pass_in_flight() -> None:
        daemon.stop_event.wait(5)
        threading.Event().wait(0.3)  # the tree kill takes a moment
        finished.set()

    daemon._fact_schedule_thread = threading.Thread(target=pass_in_flight, daemon=True)
    daemon._fact_schedule_thread.start()
    daemon.stop_event.set()
    daemon._stop_fact_schedule()
    assert finished.is_set(), "stop returned while the pass was still being killed"


def test_stop_modules_stops_the_fact_schedule() -> None:
    import inspect

    from contextpulse_core import daemon as d

    assert "self._stop_fact_schedule()" in inspect.getsource(d.ContextPulseDaemon._stop_modules)


# -- a failed pass is visible, not only logged (cp-consolidator-bare-claude-name) --


def _failing(rc: int, notices: list[str]) -> tuple[fs.FactSchedule, _Clock]:
    clock = _Clock()
    s = fs.FactSchedule(get_hours=lambda: 6, run=lambda cmd: rc, clock=clock, on_failure=notices.append)
    s.tick()
    clock.t += fs.FIRST_DELAY_S
    return s, clock


def test_a_missing_cli_is_reported_by_name_through_on_failure() -> None:
    notices: list[str] = []
    s, _ = _failing(fs.EXIT_CLI_NOT_FOUND, notices)
    assert s.tick() is True
    assert len(notices) == 1
    assert "Claude Code" in notices[0]
    assert s.last_error == notices[0]


def test_any_other_failed_pass_is_reported_with_its_exit_code() -> None:
    notices: list[str] = []
    s, _ = _failing(1, notices)
    s.tick()
    assert len(notices) == 1 and "exit 1" in notices[0]


def test_a_pass_that_cannot_start_is_reported() -> None:
    notices: list[str] = []
    clock = _Clock()

    def boom(cmd: list[str]) -> int:
        raise OSError("no such file")

    s = fs.FactSchedule(get_hours=lambda: 6, run=boom, clock=clock, on_failure=notices.append)
    s.tick()
    clock.t += fs.FIRST_DELAY_S
    s.tick()
    assert len(notices) == 1 and s.last_error


def test_a_good_pass_clears_the_error_and_reports_nothing() -> None:
    notices: list[str] = []
    rc = [1]
    clock = _Clock()
    s = fs.FactSchedule(get_hours=lambda: 6, run=lambda cmd: rc[0], clock=clock, on_failure=notices.append)
    s.tick()
    clock.t += fs.FIRST_DELAY_S
    s.tick()
    assert s.last_error
    rc[0] = 0
    clock.t += 6 * H
    s.tick()
    assert s.last_error is None
    assert len(notices) == 1


def test_a_failing_notifier_does_not_break_the_schedule() -> None:
    def bad(msg: str) -> None:
        raise RuntimeError("tray gone")

    clock = _Clock()
    s = fs.FactSchedule(get_hours=lambda: 6, run=lambda cmd: 3, clock=clock, on_failure=bad)
    s.tick()
    clock.t += fs.FIRST_DELAY_S
    assert s.tick() is True
    assert s.last_error


def test_the_schedule_and_the_consolidator_agree_on_the_cli_missing_code() -> None:
    from contextpulse_core import probe_consolidator as pc

    assert fs.EXIT_CLI_NOT_FOUND == pc.EXIT_CLI_NOT_FOUND
    assert fs.EXIT_CLI_NOT_FOUND not in (0, 1)


def test_daemon_shows_a_failed_pass_in_a_notice_and_the_tray_status() -> None:
    from contextpulse_core import daemon as d

    daemon = object.__new__(d.ContextPulseDaemon)
    daemon._modules = []
    daemon._module_errors = {}
    daemon._voice_downloading = False
    shown: list[tuple] = []
    daemon._notify_tray = lambda title, msg, **kw: shown.append((title, msg, kw))
    clock = _Clock()
    daemon._fact_schedule = fs.FactSchedule(
        get_hours=lambda: 6, run=lambda cmd: fs.EXIT_CLI_NOT_FOUND, clock=clock,
        on_failure=daemon._on_fact_pass_failed,
    )
    assert "facts=" not in daemon._get_status_text()
    daemon._fact_schedule.tick()
    clock.t += fs.FIRST_DELAY_S
    daemon._fact_schedule.tick()
    assert len(shown) == 1
    title, msg, kw = shown[0]
    assert "Claude Code" in msg and kw.get("force") is True
    assert "facts=ERR" in daemon._get_status_text()


def test_a_pass_killed_by_quit_is_not_reported_as_a_failure() -> None:
    """Quit kills a pass in flight and it exits nonzero; that is not a failed pass.

    reader-pass10 on e910bee: tick reported it, so quitting during a pass raised a
    forced tray notice and facts=ERR while ContextPulse was shutting down.
    """
    notices: list[str] = []
    clock = _Clock()
    stop = threading.Event()

    def killed_by_quit(cmd: list[str]) -> int:
        stop.set()  # the daemon is quitting; run_pass kills the tree
        return 1

    s = fs.FactSchedule(get_hours=lambda: 6, run=killed_by_quit, clock=clock, on_failure=notices.append)
    s._stop = stop
    s.tick()
    clock.t += fs.FIRST_DELAY_S
    assert s.tick() is True
    assert notices == []
    assert s.last_error is None
