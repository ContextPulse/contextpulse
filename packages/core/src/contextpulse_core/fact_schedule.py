# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""Opt-in fact distillation on the installed daemon.

cp-first-answer-has-no-facts: an installed ContextPulse carries the fact
consolidator, but before this module nothing ran it, so facts_about and
context_at answered from raw records only on every machine but the founder's
(his runs from a Windows scheduled task the installer does not create).

The schedule is OFF by default (``facts_schedule_hours`` = 0). A pass sends a
window of captured screen text to a Claude model through the Claude Code CLI,
so it runs only when the person turns it on (tray menu, or the config key).
That keeps the network notice true as written: "the fact consolidator (only
when run or scheduled)". Turning it on by default is a change to what leaves
the PC, and is not made here.

The daemon checks once a minute. The first pass runs ``FIRST_DELAY_S`` after
the schedule is switched on (so a new user sees a fact the same session), then
one pass every ``hours`` over the last ``hours`` of capture. A failed pass is
logged and waits for the next interval; it never retries every minute.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

CONFIG_KEY = "facts_schedule_hours"
CONSOLIDATOR_MODULE = "contextpulse_core.probe_consolidator"
TRAY_HOURS = 6
FIRST_DELAY_S = 300.0
CHECK_EVERY_S = 60.0
RUN_TIMEOUT_S = 900


def is_due(now: float, enabled_at: float | None, last_run_at: float | None, hours: float) -> bool:
    """Whether a pass should start now."""
    if hours <= 0 or enabled_at is None:
        return False
    if last_run_at is None:
        return now - enabled_at >= FIRST_DELAY_S
    return now - last_run_at >= hours * 3600


def consolidator_command(
    hours: float, executable: str | None = None, frozen: bool | None = None
) -> list[str]:
    """The command that runs one consolidator pass over the last ``hours``.

    Frozen: ContextPulseCLI.exe beside the daemon (its main() dispatches
    ``-m contextpulse_core.probe_consolidator``), else the daemon's own exe,
    which shares that main(). From source: this interpreter with ``-m``.
    """
    exe = Path(executable or sys.executable)
    if frozen is None:
        frozen = bool(getattr(sys, "frozen", False))
    first = exe
    if frozen:
        cli = exe.with_name("ContextPulseCLI.exe")
        if cli.exists():
            first = cli
    return [str(first), "-m", CONSOLIDATOR_MODULE, "--hours", f"{hours:g}"]


def run_pass(cmd: list[str]) -> int:
    """Run one pass with no console window; log the tail of stderr on failure."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=RUN_TIMEOUT_S,
        creationflags=flags,
        check=False,
    )
    if proc.returncode != 0:
        logger.warning(
            "Fact consolidator pass exited %d: %s", proc.returncode, (proc.stderr or "").strip()[-400:]
        )
    return proc.returncode


def current_hours() -> float:
    from contextpulse_core import config as cfg

    return float(cfg.get(CONFIG_KEY, 0) or 0)


def set_hours(value: int) -> bool:
    """Persist the schedule (0 = off) and confirm it by reading the file back.

    Writes only this key into the file's own contents, so values that came
    from environment variables are not copied into config.json.
    """
    from contextpulse_core import config as cfg

    def on_disk() -> dict:
        try:
            raw = json.loads(cfg.CONFIG_FILE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(raw, dict):
            raise ValueError(f"{cfg.CONFIG_FILE} is not a JSON object; left untouched")
        return raw

    current = on_disk()
    current[CONFIG_KEY] = int(value)
    cfg.save_config(current)
    try:
        return int(on_disk().get(CONFIG_KEY, 0)) == int(value)
    except (OSError, ValueError):
        return False


class FactSchedule:
    """Decides when to run a pass; ``tick()`` is the whole policy."""

    def __init__(
        self,
        get_hours: Callable[[], float] = current_hours,
        run: Callable[[list[str]], int] = run_pass,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._get_hours = get_hours
        self._run = run
        self._clock = clock
        self._enabled_at: float | None = None
        self._last_run_at: float | None = None

    def tick(self) -> bool:
        """Run a pass if one is due. Returns True when a pass was started."""
        now = self._clock()
        hours = self._get_hours()
        if hours <= 0:
            self._enabled_at = None
            self._last_run_at = None
            return False
        if self._enabled_at is None:
            self._enabled_at = now
        if not is_due(now, self._enabled_at, self._last_run_at, hours):
            return False
        # Stamp before running: a failed pass waits a full interval.
        self._last_run_at = now
        cmd = consolidator_command(hours)
        logger.info("Fact consolidator pass starting (last %gh)", hours)
        try:
            rc = self._run(cmd)
        except (OSError, subprocess.SubprocessError):
            logger.exception("Fact consolidator pass could not run")
            return True
        if rc == 0:
            logger.info("Fact consolidator pass finished")
        return True

    def start(self, stop: threading.Event) -> threading.Thread:
        def loop() -> None:
            while not stop.wait(CHECK_EVERY_S):
                try:
                    self.tick()
                except Exception:  # never let the schedule kill itself
                    logger.exception("Fact schedule tick failed")

        thread = threading.Thread(target=loop, name="contextpulse-fact-schedule", daemon=True)
        thread.start()
        return thread
