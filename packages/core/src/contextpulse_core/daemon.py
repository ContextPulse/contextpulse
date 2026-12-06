# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Jerard Ventures LLC

"""ContextPulse Daemon — unified launcher for all modality modules.

Single process, single tray icon. Starts:
  - SightModule (screen capture + OCR + clipboard)
  - VoiceModule (hotkey → record → transcribe → paste)
  - TouchModule (keyboard bursts + mouse events + correction detection)

All modules emit to a shared EventBus backed by activity.db.

Production features:
  - Watchdog: restarts Voice/Touch if they die
  - Crash reporting: logs + tray notification on module failure
  - Model download: progress indicator for first-run Whisper download
"""

import atexit
import importlib
import logging
import os
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

# Import _thread_caps FIRST so that OMP/MKL/OPENBLAS/NUMEXPR env vars are set
# before any contextpulse module transitively imports numpy or faster-whisper.
# Without this, each pool eagerly allocates ``cpu_count()`` worker threads at
# first import — see _thread_caps.py for the full incident write-up.
from contextpulse_core import _thread_caps  # noqa: F401  -- side-effect import; must be first

if sys.platform == "darwin":
    # rumps imported lazily in tray_macos.py
    pass
else:
    import pystray

from contextpulse_core import fact_schedule
from contextpulse_core.config import ACTIVITY_DB_PATH as _cfg_activity_db
from contextpulse_core.config import OUTPUT_DIR as _cfg_output_dir
from contextpulse_core.fact_schedule import FactSchedule
from contextpulse_core.first_run import is_first_run, show_welcome_dialog
from contextpulse_core.license_dialog import show_nag_dialog
from contextpulse_core.log_rotation import (
    get_repeat_dedupe_filter,
    rotate_if_oversized,
    rotating_file_handler,
)
from contextpulse_core.platform import get_platform_provider
from contextpulse_core.session_check import get_windows_session_id
from contextpulse_core.settings import show_settings
from contextpulse_core.spine import EventBus

logger = logging.getLogger("contextpulse.daemon")

OUTPUT_DIR = _cfg_output_dir
LOG_FILE = OUTPUT_DIR / "contextpulse.log"
CRASH_LOG = OUTPUT_DIR / "contextpulse_crash.log"
# Imported, not recomputed. This line used to be its own
# `OUTPUT_DIR / os.environ.get("CONTEXTPULSE_ACTIVITY_DB", "activity.db")`,
# a third expression of the same path beside contextpulse_core.config and
# contextpulse_sight.config -- three copies that agreed only while all three
# read the same env var with the same default. The daemon writes the DB that
# contextpulse_sight.activity and the MCP server read, so a disagreement here
# is a split-brain database, not a cosmetic duplicate.
ACTIVITY_DB_PATH = _cfg_activity_db

# Default warn threshold for the thread-budget diagnostic. Override via
# CONTEXTPULSE_THREAD_BUDGET_WARN. The 2026-04-29 incident saw a 163-thread
# baseline; with _thread_caps in place the steady-state AT THE TIME was
# ~30-50. That baseline is stale: verified live 2026-09-03 (psutil against
# the running daemon, corroborated by 24h of logs/healthcheck.log) that the
# current steady-state is ~137-154, not growing over a run's lifetime (so
# NOT a leak) -- Sight/OCR, Voice/Whisper, Touch, the Knowledge bridge
# ingest thread, and per-monitor dxcam capture threads have all been added
# since the ~30-50 figure was measured.
#
# The measurement this comment used to defer is now done. The daily daemon
# restart this WARNING was suspected of causing/predicting
# (cp-daemon-heartbeat-kill-cause-unconfirmed) was root-caused 2026-09-04 to
# contextpulse-memory-guard.ps1's own scheduled 4 AM kill racing
# daemon-watchdog.ps1's relaunch -- a supervisor collision, unrelated to
# thread count. The heartbeat-staleness hypothesis that would have tied the
# ~146-thread baseline to a real symptom was explicitly checked and refuted
# 2026-09-03 (no Kill-WedgedDaemon correlation in logs/healthcheck.log). So
# at 100 this metric fired a false-positive WARNING roughly once a minute on
# every healthy run -- confirmed live 2026-09-07: 651 of 5427 daemon_stderr
# lines (12%) over one 11h run, os= values 138-151, matching the confirmed
# non-leak steady state exactly. Raised to 200: ~30% margin above the
# highest steady-state value measured across both the 2026-09-03 24h sample
# (top 154) and this same-day 11h sample (top 151), while still catching a
# leak well before it doubles the healthy baseline. If a future feature
# genuinely moves the steady state, re-measure rather than silence this by
# raising it again without evidence.
THREAD_BUDGET_WARN_DEFAULT = 200


def sample_os_thread_count() -> int | None:
    """Return the OS-level thread count for the current process.

    Uses psutil if available; returns None on ImportError so the caller
    can gracefully fall back. C extension threads (OpenMP/BLAS workers)
    only appear in the OS count, not threading.active_count() — that's
    why this is the metric that actually matters for the leak we're
    monitoring.
    """
    try:
        import psutil
    except ImportError:
        return None
    try:
        return int(psutil.Process().num_threads())
    except Exception:
        # psutil raised — process may be in an odd state. Don't crash the
        # watchdog; just degrade.
        return None


def format_thread_budget(py_active: int, os_threads: int | None) -> str:
    """One-line diagnostic format for the thread-budget log."""
    os_part = str(os_threads) if os_threads is not None else "?"
    return f"thread budget: py={py_active} os={os_part}"


def log_thread_budget(
    py_active: int,
    os_threads: int | None,
    warn_threshold: int = THREAD_BUDGET_WARN_DEFAULT,
) -> None:
    """Emit the thread-budget log line at INFO or WARNING.

    The OS thread count is preferred for threshold comparison (it reflects
    C extension worker pools); when psutil is unavailable, fall back to
    the Python-level active_count(). Note that ``py_active`` is typically
    much smaller than ``os_threads``, so a fallback warning is intentionally
    noisier than a normal one would be.
    """
    msg = format_thread_budget(py_active, os_threads)
    metric_for_threshold = os_threads if os_threads is not None else py_active
    if metric_for_threshold >= warn_threshold:
        logger.warning("%s (>= %d)", msg, warn_threshold)
    else:
        logger.info(msg)


def _setup_logging() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
        handlers=[
            rotating_file_handler(LOG_FILE),
            logging.StreamHandler(),
        ],
    )
    # Attached to the root LOGGER (not a handler) so it is evaluated once per
    # record regardless of how many handlers exist -- including the
    # StreamHandler above, whose stderr output is what daemon-watchdog.ps1
    # redirects to daemon_stderr.log. That file is only rotated at process
    # RESTART (see Rotate-StderrLog), so a daemon that never crashes but gets
    # stuck logging the same error on a timer can regrow it without bound
    # between restarts -- see cp-daemon-session0-blind-capture (10,524
    # identical "Auto-capture failed" tracebacks, 20.5MB, over 4 days with no
    # restart to trigger rotation). This does not replace rotation, it
    # prevents a single stuck loop from outrunning it.
    logging.getLogger().addFilter(get_repeat_dedupe_filter())


def _refuse_if_session_0() -> None:
    """Refuse to start in Windows Session 0 -- fail loud and fail closed.

    Session 0 is the non-interactive services session: no desktop, no audio
    endpoint, no input queue. Every capture modality silently produces
    nothing there while every existing liveness signal (heartbeat file,
    process-alive, MCP port listening) stays green, because none of them
    observe whether a capture actually happened. That combination produced
    a 4-day silent outage starting 2026-09-15 (cp-daemon-session0-blind-
    capture): a scheduled task's recovery path relaunched the whole
    supervision chain from within Session 0, and it stayed there, reporting
    healthy the entire time.

    Fails CLOSED: an undeterminable session (``None``) is treated the same
    as Session 0. We are refusing to run somewhere we cannot prove is safe
    to capture in, not merely somewhere we can prove is unsafe.

    No-ops on non-Windows -- Session 0 is a Windows-only concept.
    """
    if sys.platform != "win32":
        return
    session_id = get_windows_session_id()
    if session_id == 0:
        reason = "Windows Session 0 (the non-interactive services session)"
    elif session_id is None:
        reason = "an undeterminable Windows session"
    else:
        return  # a real, non-zero, interactive-capable session

    logger.error(
        "Refusing to start ContextPulse in %s -- screen/voice/touch capture "
        "cannot function without a real interactive desktop. See "
        "cp-daemon-session0-blind-capture for the incident this guard "
        "exists to prevent. Run ContextPulse from an interactive logon "
        "session instead of a service/task context.",
        reason,
    )
    print(f"ContextPulse: refusing to start in {reason}.", file=sys.stderr)
    sys.exit(1)


def _copy_mcp_token(notify=None) -> None:
    """Put the Claude Code MCP snippet, token included, on the clipboard.

    Runs on a spawned thread from the tray callback -- never inline, because
    blocking a pystray menu callback blocks the whole message pump. And the
    copy itself goes through clipboard_lock.copy_text: pyperclip.copy calls
    EmptyClipboard, and doing that while the sight poller holds a GlobalLock'd
    pointer is the 0xC0000374 heap corruption the lock exists to prevent.

    `notify` is the daemon's tray notifier, so a clipboard that was busy
    reaches the user the same way every other tray failure does instead of
    only a log line.
    """
    from contextpulse_core import mcp_auth
    from contextpulse_core.clipboard_lock import copy_text

    try:
        snippet = mcp_auth.config_snippet("claude-code")
    except Exception:
        logger.exception("Could not build the MCP client config")
        if notify:
            notify("ContextPulse", "Could not read the MCP token — see the log.")
        return

    if copy_text(snippet, what="the MCP client config"):
        logger.info("Copied MCP client config to the clipboard")
        return

    if notify:
        notify(
            "ContextPulse",
            "Clipboard busy — MCP config not copied. Try again, or run "
            "contextpulse-mcp --print-config claude-code",
        )


def start_secret_migration() -> threading.Thread:
    """Run the sweep on a background thread and return it.

    NOT synchronous. The sweep is a full-table scan over `events`, and on a
    real multi-month store that is long enough to look like a startup hang --
    it timed out the test suite the first time it was wired into __init__,
    which is how this was found rather than reasoned about.

    Backgrounding is safe HERE specifically because the search paths redact
    independently (search_clipboard matches redacted text; EventBus.search
    drops rows that only matched redacted content), so the count oracle is
    closed with or without this. The sweep is a data cleanup and defence in
    depth, not the control. If that ever stops being true, this has to become
    a blocking gate again.
    """
    thread = threading.Thread(
        target=run_secret_migration, name="cp-secret-migration", daemon=True,
    )
    thread.start()
    return thread


def run_secret_migration() -> None:
    """Sweep pre-redaction rows out of activity.db and the four derived stores.

    Separate from purge.ensure_migrated so the daemon does not have to know how
    to resolve probe.db, knowledge.db and the two memory databases, and so the
    MCP server can call the identical entry point -- they are different
    processes and either can be the one that starts first.

    Each path is resolved independently and a failure to resolve one skips only
    that store: ensure_migrated keeps a marker per store, so a store that is
    skipped here is simply swept on a later start.
    """
    from contextpulse_core.purge import ensure_migrated

    probe_db = None
    knowledge_db = None
    memory_db = None
    memory_cold_db = None
    try:
        from contextpulse_core.probe import default_probe_db

        probe_db = Path(default_probe_db())
    except Exception:
        logger.debug("probe.db path unresolvable; skipping it in the sweep", exc_info=True)
    try:
        from contextpulse_knowledge.bridge import default_knowledge_db

        knowledge_db = Path(default_knowledge_db())
    except Exception:
        logger.debug("knowledge.db path unresolvable; skipping it", exc_info=True)
    try:
        from contextpulse_memory.storage import default_memory_dir

        memory_dir = Path(default_memory_dir())
        memory_db = memory_dir / "memory.db"
        memory_cold_db = memory_dir / "memory_cold.db"
    except Exception:
        logger.debug("memory database paths unresolvable; skipping them", exc_info=True)

    ensure_migrated(
        Path(ACTIVITY_DB_PATH),
        probe_db=probe_db,
        knowledge_db=knowledge_db,
        memory_db=memory_db,
        memory_cold_db=memory_cold_db,
    )


class ContextPulseDaemon:
    """Unified daemon that runs all ContextPulse modules in one process."""

    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self._running = True  # set False in _quit() so tray restart loop stops

        # EventBus — shared by all modules
        self._event_bus = EventBus(ACTIVITY_DB_PATH)

        # Module registry: (name, module)
        self._modules: list[tuple[str, object]] = []
        self._module_errors: dict[str, str] = {}
        self._restart_counts: dict[str, int] = {}  # watchdog restart tracking
        self._last_tray_notification: float = 0  # debounce tray notifications
        # Notices raised before the tray icon is visible (the voice model
        # download starts while the first-run dialog is still open), keyed so
        # a later notice on the same subject replaces an obsolete one.
        self._pending_notices: dict[str, tuple[str, str]] = {}
        self._notice_lock = threading.Lock()
        # True while voice start is downloading the Whisper model; the tray
        # tooltip says so instead of voice=OFF.
        self._voice_downloading = False
        # Set by run() on a first run; _on_tray_ready opens the welcome dialog
        # once the tray icon is visible (Windows), then clears it.
        self._welcome_pending = False

        # Initialize modules
        self._sight_app = None
        self._voice_module = None
        self._touch_module = None
        # Phase-1 knowledge graph — stays None unless knowledge_enabled (see
        # _init_knowledge); None keeps the capture path byte-identical (AT-4).
        self._knowledge_store = None
        self._knowledge_ingestor = None
        # Installed (frozen) build only: the MCP server child this daemon owns.
        self._mcp_proc: subprocess.Popen | None = None
        self._mcp_restarts = 0

        self._init_sight()
        self._init_voice()
        self._init_touch()
        self._init_knowledge()

    # ── Properties for tray integration (used by tray_macos) ────────

    @property
    def paused(self) -> bool:
        """Whether screen capture is currently paused."""
        return bool(self._sight_app and self._sight_app.paused)

    @property
    def output_dir(self) -> Path:
        return OUTPUT_DIR

    def toggle_pause(self) -> None:
        """Toggle Sight capture pause state."""
        if self._sight_app:
            self._sight_app.toggle_pause()

    def shutdown(self) -> None:
        """Graceful shutdown — stop modules and clean up."""
        self._quit()

    # ── Module Initialization ─────────────────────────────────────

    def _init_sight(self) -> None:
        """Initialize Sight (screen capture + OCR + clipboard)."""
        try:
            from contextpulse_sight.app import ContextPulseSightApp
            self._sight_app = ContextPulseSightApp()
            # Override its EventBus to use ours
            self._sight_app._event_bus.close()
            self._sight_app._event_bus = self._event_bus
            self._sight_app._sight_module.register(self._event_bus.emit)
            self._modules.append(("sight", self._sight_app))
            logger.info("Sight module initialized")
        except Exception as exc:
            self._module_errors["sight"] = str(exc)
            self._sight_app = None
            logger.exception("Sight module failed to initialize: %s", exc)

    def _init_voice(self) -> None:
        """Initialize Voice (hotkey → record → transcribe → paste)."""
        try:
            from contextpulse_voice.voice_module import VoiceModule
            self._voice_module = VoiceModule()
            self._voice_module.register(self._event_bus.emit)
            self._modules.append(("voice", self._voice_module))
            logger.info("Voice module initialized")
        except Exception as exc:
            self._module_errors["voice"] = str(exc)
            self._voice_module = None
            logger.exception("Voice module failed to initialize: %s", exc)

    def _init_touch(self) -> None:
        """Initialize Touch (keyboard + mouse input capture)."""
        try:
            from contextpulse_touch.touch_module import TouchModule
            self._touch_module = TouchModule(db_path=ACTIVITY_DB_PATH)
            self._touch_module.register(self._event_bus.emit)
            self._modules.append(("touch", self._touch_module))
            logger.info("Touch module initialized")
        except Exception as exc:
            self._module_errors["touch"] = str(exc)
            self._touch_module = None
            logger.exception("Touch module failed to initialize: %s", exc)

    def _init_knowledge(self) -> None:
        """Initialize the Phase-1 knowledge-graph ingestor (gated on knowledge_enabled).

        Default false -> a no-op: no store, no ingest thread, no knowledge.db, so the
        capture path is byte-identical to a build without the KG (AT-4). Fail-soft:
        any error is recorded and swallowed so KG problems never impact capture. The
        ingestor is a passive, enqueue-only EventBus listener; EventBus.emit already
        isolates listener exceptions from the capture write path.
        """
        from contextpulse_core import config
        if not config.get("knowledge_enabled", False):
            return
        try:
            from contextpulse_knowledge.bridge import KnowledgeIngestor, default_knowledge_db
            from contextpulse_knowledge.store_sqlite import KnowledgeStore

            store = KnowledgeStore(default_knowledge_db())
            # WAL so the separate MCP server process can read knowledge.db while
            # this daemon writes it (reader/writer concurrency without lock churn).
            store.conn.execute("PRAGMA journal_mode=WAL")
            ingestor = KnowledgeIngestor(store, activity_db=str(ACTIVITY_DB_PATH))
            ingestor.attach(self._event_bus)
            self._knowledge_store = store
            self._knowledge_ingestor = ingestor
            logger.info("Knowledge ingestor initialized (knowledge_enabled=true)")
        except Exception as exc:
            self._module_errors["knowledge"] = str(exc)
            self._knowledge_store = None
            self._knowledge_ingestor = None
            logger.exception("Knowledge ingestor failed to initialize: %s", exc)

    # ── Module Lifecycle ──────────────────────────────────────────

    def _start_modules(self) -> None:
        """Start all initialized modules."""
        # Sight — has its own internal thread management
        if self._sight_app:
            self._sight_app._event_detector.start()
            self._sight_app._ocr_worker.start()
            # Via the app's own helper, not _clipboard_monitor.start(): the
            # monitor is None when clipboard_enabled is false, and this
            # daemon -- not ContextPulseSightApp.run() -- is the process that
            # actually runs, so dereferencing it here would AttributeError on
            # startup and take Sight, Voice and Touch down with it.
            self._sight_app._start_clipboard_monitor()
            self._sight_app._sight_module.start()

            from contextpulse_sight.privacy import SessionMonitor
            self._sight_app._session_monitor = SessionMonitor(
                on_lock=self._sight_app._on_session_lock,
                on_unlock=self._sight_app._on_session_unlock,
            )
            self._sight_app._session_monitor.start()

            # Both threads start unconditionally. They used to be gated on
            # `contextpulse_sight.config.AUTO_INTERVAL > 0` -- a module
            # constant frozen at import -- which meant auto_interval: 0 was a
            # one-way door: nothing in the process could ever start capturing
            # again without a daemon restart, and the Settings slider that
            # claims to set it could not undo it.
            #
            # It also took the WATCHDOG down with it, which has nothing to do
            # with the capture interval: _watchdog_loop is what re-reads
            # clipboard_enabled every 15s and restarts a dead capture thread.
            # With auto_interval: 0 the "Capture clipboard" checkbox was
            # silently inert too.
            #
            # `auto_interval <= 0` now means "skip this iteration" INSIDE
            # _auto_capture_loop (contextpulse_sight.app), so both 0 -> N and
            # N -> 0 take effect live.
            self._sight_app._capture_thread = threading.Thread(
                target=self._sight_app._auto_capture_loop, daemon=True
            )
            self._sight_app._capture_thread.start()

            self._sight_app._watchdog_thread = threading.Thread(
                target=self._sight_app._watchdog_loop, daemon=True
            )
            self._sight_app._watchdog_thread.start()

            # Sight hotkeys (Ctrl+Shift+S/A/Z/P)
            from pynput import keyboard
            self._sight_app.hotkey_listener = keyboard.Listener(
                on_press=self._sight_app._on_press,
                on_release=self._sight_app._on_release,
            )
            self._sight_app.hotkey_listener.start()

            logger.info("Sight module started (auto-capture, OCR, clipboard, hotkeys)")

        # Voice — start in background thread (model download can be slow)
        if self._voice_module:
            threading.Thread(
                target=self._start_voice_with_progress, daemon=True
            ).start()

        # Touch — starts keyboard + mouse listeners
        if self._touch_module:
            try:
                self._touch_module.start()
                logger.info("Touch module started (keyboard + mouse capture)")
            except Exception as exc:
                self._module_errors["touch"] = str(exc)
                logger.exception("Touch module failed to start: %s", exc)

        # Knowledge graph — start the ingest thread (no-op when disabled)
        self._start_knowledge()

    def _start_knowledge(self) -> None:
        """Start the KG ingest thread if the ingestor was initialized. Fail-soft."""
        if not self._knowledge_ingestor:
            return
        try:
            self._knowledge_ingestor.start()
            logger.info("Knowledge ingestor started (live event-bus ingest)")
        except Exception as exc:
            self._module_errors["knowledge"] = str(exc)
            logger.exception("Knowledge ingestor failed to start: %s", exc)

    def _stop_knowledge(self) -> None:
        """Stop the KG ingest thread and close its store, if running. Fail-soft."""
        if self._knowledge_ingestor:
            try:
                self._knowledge_ingestor.stop()
            except Exception:
                logger.exception("Knowledge ingestor stop failed")
        if self._knowledge_store:
            try:
                self._knowledge_store.close()
            except Exception:
                logger.exception("Knowledge store close failed")

    def _start_voice_with_progress(self) -> None:
        """Start Voice module, telling the user about a first-time model download.

        The dictation hotkey is not listened for until the model is loaded, and
        a first download can take minutes, so without a notice the first
        dictation looks dead. The notice is keyed so it waits for the tray
        icon if voice starts before it (the first-run dialog is still open).
        """
        downloading = False
        try:
            downloading = _voice_model_needs_download()
        except Exception:
            logger.warning("Could not tell whether the voice model is downloaded", exc_info=True)
        if downloading:
            logger.info("First run: downloading the Whisper model; this may take a few minutes")
            self._voice_downloading = True
            try:
                self._update_tray()
            except Exception:
                logger.warning("Tray refresh before the model download failed", exc_info=True)
            self._notify_tray(
                "Downloading voice model",
                "Voice dictation is downloading its speech model (one time). "
                "A notice will say when dictation is ready.",
                key="voice-model", force=True,
            )
        try:
            self._voice_module.start()
            logger.info("Voice module started (hotkey listener active)")
            self._voice_downloading = False
            if downloading:
                self._notify_tray(
                    "Voice dictation ready",
                    "The speech model is downloaded. Hold the dictation hotkey to talk.",
                    key="voice-model", force=True,
                )
            # Refresh tray tooltip now that voice is alive — without this,
            # the tooltip shows "voice=OFF" until the watchdog cycle (15s).
            self._update_tray()
        except Exception as exc:
            self._voice_downloading = False
            self._module_errors["voice"] = str(exc)
            self._log_crash("voice", exc)
            logger.exception("Voice module failed to start: %s", exc)
            if downloading:
                self._notify_tray(
                    "Voice dictation unavailable",
                    "Voice could not start. If the speech model did not finish "
                    "downloading, check the internet connection and restart ContextPulse.",
                    key="voice-model", force=True,
                )
            try:
                self._update_tray()
            except Exception:
                logger.warning("Tray refresh after the voice failure failed", exc_info=True)

    def _stop_modules(self) -> None:
        """Stop all modules gracefully."""
        self.stop_event.set()
        self._stop_fact_schedule()

        if self._sight_app:
            self._sight_app.stop_event.set()
            self._sight_app._event_detector.stop()
            self._sight_app._ocr_worker.stop()
            self._sight_app._stop_clipboard_monitor()
            self._sight_app._sight_module.stop()
            if hasattr(self._sight_app, "hotkey_listener") and self._sight_app.hotkey_listener:
                self._sight_app.hotkey_listener.stop()
            self._sight_app.activity_db.close()

        if self._voice_module:
            self._voice_module.stop()

        if self._touch_module:
            self._touch_module.stop()

        # Stop KG ingest + close its store before the shared bus closes.
        self._stop_knowledge()

        self._event_bus.close()
        logger.info("All modules stopped")

    def _stop_fact_schedule(self) -> None:
        """Give a pass in flight time to be killed before this process exits.

        stop_event is already set; run_pass sees it within a second and kills
        the pass's process tree. The thread is a daemon thread, so without this
        join the process could exit first and leave the pass running.
        """
        thread = getattr(self, "_fact_schedule_thread", None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=10)
            if thread.is_alive():
                logger.warning("Fact schedule thread still running after 10 s at shutdown")

    # ── Watchdog ──────────────────────────────────────────────────

    def _watchdog_loop(self) -> None:
        """Monitor Voice and Touch modules, restart if they die.

        Sight has its own internal watchdog. This covers Voice and Touch.
        Max 3 restarts per module before giving up.

        Also writes a heartbeat file so external monitors (MCP tools,
        health checks) can detect if the daemon is alive without needing
        to probe the process directly.

        Additionally monitors for "stuck paused" state: if Sight has been
        paused for longer than expected (e.g. session monitor died and
        never delivered the unlock event), it forces an un-pause.
        """
        MAX_RESTARTS = 3
        STUCK_PAUSE_THRESHOLD = 3600  # 1 hour — if paused this long, likely stuck
        # Thread-budget diagnostic cadence: log every 4 watchdog ticks (~60s).
        BUDGET_LOG_EVERY = 4
        budget_warn = int(os.environ.get(
            "CONTEXTPULSE_THREAD_BUDGET_WARN", str(THREAD_BUDGET_WARN_DEFAULT)
        ))
        heartbeat_path = OUTPUT_DIR / "heartbeat"
        logger.info("Daemon watchdog started (monitoring Voice + Touch + heartbeat + stuck-pause)")

        # A first-run model download (frozen EXE) can take minutes; a normal
        # load takes 6-50 s in the 10-2026 log.
        VOICE_START_STALL_SECONDS = 600
        tick = 0
        voice_starting_since: float | None = None
        voice_stall_reported = False
        while not self.stop_event.is_set():
            self.stop_event.wait(15)  # check every 15 seconds
            if self.stop_event.is_set():
                break
            tick += 1

            # Write heartbeat file (timestamp) for external health checks
            try:
                heartbeat_path.write_text(str(time.time()), encoding="utf-8")
            except Exception:
                logger.debug("Heartbeat write failed", exc_info=True)

            try:
                self._check_bundled_mcp_server()
            except Exception:
                logger.exception("MCP server watchdog check failed")

            # Thread-budget diagnostic — emit every ~60s so leak regressions
            # are visible in the log without an external probe.
            if tick % BUDGET_LOG_EVERY == 0:
                try:
                    log_thread_budget(
                        py_active=threading.active_count(),
                        os_threads=sample_os_thread_count(),
                        warn_threshold=budget_warn,
                    )
                except Exception:
                    logger.debug("Thread budget log failed", exc_info=True)

            # Stuck-pause detection: if Sight has been paused but the user
            # didn't manually pause, the session monitor may have died.
            # After STUCK_PAUSE_THRESHOLD seconds, force un-pause.
            if self._sight_app and self._sight_app.paused and not self._sight_app._user_paused:
                if not hasattr(self, "_pause_detected_at"):
                    self._pause_detected_at = time.time()
                elif time.time() - self._pause_detected_at > STUCK_PAUSE_THRESHOLD:
                    logger.warning(
                        "Sight has been auto-paused for >%ds without unlock — "
                        "forcing un-pause (session monitor may have died)",
                        STUCK_PAUSE_THRESHOLD,
                    )
                    self._sight_app.paused = False
                    self._pause_detected_at = None
                    self._notify_tray(
                        "Auto-resumed capture",
                        "Screen capture was stuck paused. Resumed automatically."
                    )
            else:
                self._pause_detected_at = None  # type: ignore[attr-defined]

            # Voice watchdog. A module still inside start() (loading Whisper)
            # is not dead: replacing it left the first one running too, and
            # both started a hotkey listener (2 of 29 starts in the 10-2026 log).
            voice_starting = (
                self._voice_module is not None
                and getattr(self._voice_module, "is_starting", lambda: False)() is True
            )
            if not voice_starting:
                voice_starting_since = None
                voice_stall_reported = False
            elif voice_starting_since is None:
                voice_starting_since = time.time()
                logger.info("Voice module still starting (model loading) — watchdog waiting")
            elif (not voice_stall_reported
                  and time.time() - voice_starting_since > VOICE_START_STALL_SECONDS):
                # Not restarted: a second module would load beside the stuck
                # one. Say so instead of waiting in silence.
                voice_stall_reported = True
                logger.error("Voice module still starting after %ds — start appears stuck; "
                             "restart ContextPulse to recover dictation",
                             VOICE_START_STALL_SECONDS)
                self._notify_tray(
                    "Voice is not starting",
                    "Dictation has been loading for over 10 minutes. Restart ContextPulse."
                )
            if not voice_starting and self._voice_module and not self._voice_module.is_alive():
                count = self._restart_counts.get("voice", 0)
                if count < MAX_RESTARTS:
                    logger.warning("Voice module died — restarting (attempt %d/%d)",
                                   count + 1, MAX_RESTARTS)
                    try:
                        from contextpulse_voice.voice_module import VoiceModule
                        self._voice_module = VoiceModule()
                        self._voice_module.register(self._event_bus.emit)
                        self._voice_module.start()
                        self._restart_counts["voice"] = count + 1
                        # Update module list
                        self._modules = [(n, m) for n, m in self._modules if n != "voice"]
                        self._modules.append(("voice", self._voice_module))
                        self._module_errors.pop("voice", None)
                        logger.info("Voice module restarted successfully")
                    except Exception as exc:
                        self._module_errors["voice"] = str(exc)
                        self._log_crash("voice", exc)
                        logger.exception("Voice module restart failed: %s", exc)
                elif count == MAX_RESTARTS:
                    logger.error("Voice module exceeded max restarts (%d) — giving up", MAX_RESTARTS)
                    self._restart_counts["voice"] = count + 1  # prevent repeated log
                    self._notify_tray(
                        "Voice module stopped",
                        "Voice dictation is unavailable. Check the log for details."
                    )

            # Touch watchdog
            if self._touch_module and not self._touch_module.is_alive():
                count = self._restart_counts.get("touch", 0)
                if count < MAX_RESTARTS:
                    logger.warning("Touch module died — restarting (attempt %d/%d)",
                                   count + 1, MAX_RESTARTS)
                    try:
                        from contextpulse_touch.touch_module import TouchModule
                        self._touch_module = TouchModule(db_path=ACTIVITY_DB_PATH)
                        self._touch_module.register(self._event_bus.emit)
                        self._touch_module.start()
                        self._restart_counts["touch"] = count + 1
                        self._modules = [(n, m) for n, m in self._modules if n != "touch"]
                        self._modules.append(("touch", self._touch_module))
                        self._module_errors.pop("touch", None)
                        logger.info("Touch module restarted successfully")
                    except Exception as exc:
                        self._module_errors["touch"] = str(exc)
                        self._log_crash("touch", exc)
                        logger.exception("Touch module restart failed: %s", exc)
                elif count == MAX_RESTARTS:
                    logger.error("Touch module exceeded max restarts (%d) — giving up", MAX_RESTARTS)
                    self._restart_counts["touch"] = count + 1
                    self._notify_tray(
                        "Touch module stopped",
                        "Keyboard/mouse capture is unavailable. Check the log for details."
                    )

            # Refresh tray tooltip so it reflects current module state
            self._update_tray()

        logger.info("Daemon watchdog stopped")

    # ── Crash Reporting ───────────────────────────────────────────

    def _log_crash(self, module_name: str, exc: Exception):
        """Write crash details to crash log file."""
        try:
            rotate_if_oversized(CRASH_LOG)
            with open(CRASH_LOG, "a", encoding="utf-8") as f:
                f.write(f"\n{'='*60}\n")
                f.write(f"Module: {module_name}\n")
                f.write(f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write(f"Error: {exc}\n")
                f.write(traceback.format_exc())
                f.write(f"\n{'='*60}\n")
        except Exception:
            pass  # Don't crash the crash reporter

    def _notify_tray(
        self, title: str, message: str, *, key: str | None = None, force: bool = False,
    ) -> None:
        """Show a tray notification (debounced to 1 per 30 seconds unless *force*).

        A notice with a *key* is never lost to timing: if the tray icon is not
        visible yet (first run, while the welcome dialog is open), it is queued
        and shown by _on_tray_ready. A later notice with the same key replaces
        the queued one, so "Downloading" is not shown after "Ready".
        """
        tray = getattr(self, "tray", None)
        if key is not None:
            with self._notice_lock:
                if not (tray and getattr(tray, "visible", False)):
                    self._pending_notices[key] = (title, message)
                    logger.info("Tray notice queued until the tray is visible: %s", title)
                    return
                self._pending_notices.pop(key, None)
        now = time.time()
        if not force and now - self._last_tray_notification < 30:
            return
        self._last_tray_notification = now
        self._show_notice(tray, title, message)

    @staticmethod
    def _show_notice(tray, title: str, message: str) -> None:
        if not tray:
            return
        try:
            tray.notify(message, title)
            logger.info("Tray notice shown: %s", title)
        except Exception:
            logger.warning("Tray notice failed: %s", title, exc_info=True)

    def _on_tray_ready(self, icon) -> None:
        """pystray setup callback: show the icon, then any notice raised before it was up.

        Runs on pystray's setup thread. pystray's default setup only sets
        ``visible``; a custom one must do that itself. Everything happens under
        the notice lock, so a keyed notice raised meanwhile on another thread
        (voice finishing) is shown after the queued ones, never before them.
        """
        with self._notice_lock:
            try:
                icon.visible = True
                logger.info("Tray icon visible")
            except Exception:
                logger.warning("Could not show the tray icon", exc_info=True)
            pending = list(self._pending_notices.values())
            self._pending_notices.clear()
            for title, message in pending:
                self._last_tray_notification = time.time()
                self._show_notice(icon, title, message)
            start_welcome = self._welcome_pending
            self._welcome_pending = False  # once, even if the tray restarts
        if start_welcome:
            # Its own thread, not this setup thread: pystray joins the setup
            # thread on stop, and the dialog waits for the user. Through the
            # gui_theme singleton root, as Settings opens from a menu thread.
            threading.Thread(
                target=self._show_welcome_safely, name="cp-welcome", daemon=True,
            ).start()

    @staticmethod
    def _show_welcome_safely() -> None:
        """Show the first-run welcome dialog; a dialog that fails must not take anything down."""
        logger.info("First run — showing welcome dialog (capture already running)")
        try:
            show_welcome_dialog()
        except Exception:
            logger.exception("Welcome dialog failed; continuing without it")

    # ── Status & Tray ─────────────────────────────────────────────

    def _get_status_text(self) -> str:
        """Build status string for tray tooltip."""
        parts = ["ContextPulse"]
        for name, mod in self._modules:
            alive = False
            if name == "sight" and hasattr(mod, "_sight_module"):
                alive = mod._sight_module.is_alive()
            elif hasattr(mod, "is_alive") and callable(mod.is_alive):
                alive = mod.is_alive()
            status = "ON" if alive else "OFF"
            if name == "voice" and self._voice_downloading:
                status = "DOWNLOADING"
            parts.append(f"{name}={status}")
        if self._module_errors:
            for name, err in self._module_errors.items():
                if name not in [n for n, _ in self._modules]:
                    parts.append(f"{name}=ERR")
        schedule = getattr(self, "_fact_schedule", None)
        if schedule is not None and schedule.last_error:
            parts.append("facts=ERR")
        return " | ".join(parts)

    def _on_fact_pass_failed(self, message: str) -> None:
        """Tell the person a fact pass failed. Called from the schedule thread."""
        self._notify_tray("ContextPulse: facts not distilled", message, force=True)
        tray = getattr(self, "tray", None)
        if tray is not None:
            try:
                tray.title = self._get_status_text()
            except Exception:
                logger.warning("Could not update the tray status", exc_info=True)

    def _create_tray_menu(self):
        from contextpulse_sight.icon import _COLORS
        _WARNING_COLOR = _COLORS.get("dark", {}).get("warning", "#F0B429")

        def _toggle_facts():
            on = fact_schedule.current_hours() > 0
            if not fact_schedule.set_hours(0 if on else fact_schedule.TRAY_HOURS):
                logger.warning("Could not save the fact schedule setting")

        def _toggle_sight():
            if self._sight_app:
                self._sight_app.toggle_pause()
                self._update_tray()

        return pystray.Menu(
            pystray.MenuItem(
                lambda _: self._get_status_text(),
                lambda: None,
                enabled=False,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                lambda _: "Resume Capture" if (self._sight_app and self._sight_app.paused) else "Pause Capture",
                lambda: _toggle_sight(),
            ),
            pystray.MenuItem(
                "Open Screenshots",
                lambda: subprocess.Popen(
                    ["open", str(OUTPUT_DIR)] if sys.platform == "darwin"
                    else ["xdg-open", str(OUTPUT_DIR)] if sys.platform.startswith("linux")
                    else ["explorer", str(OUTPUT_DIR)]
                ),
            ),
            pystray.MenuItem(
                "Open Log",
                lambda: subprocess.Popen(
                    ["open", str(LOG_FILE)] if sys.platform == "darwin"
                    else ["xdg-open", str(LOG_FILE)] if sys.platform.startswith("linux")
                    else ["notepad", str(LOG_FILE)]
                ),
            ),
            pystray.MenuItem(
                f"Distil facts every {fact_schedule.TRAY_HOURS} h (sends captured text to Claude)",
                lambda: _toggle_facts(),
                checked=lambda _: fact_schedule.current_hours() > 0,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Settings",
                lambda: threading.Thread(target=show_settings, daemon=True).start(),
            ),
            pystray.MenuItem(
                "Enter License Key",
                lambda: threading.Thread(target=show_nag_dialog, daemon=True).start(),
            ),
            pystray.MenuItem(
                "Copy MCP Token",
                lambda: threading.Thread(
                    target=_copy_mcp_token, args=(self._notify_tray,), daemon=True,
                ).start(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", self._quit),
        )

    def _update_tray(self) -> None:
        """Update tray icon and tooltip based on current module state."""
        if not hasattr(self, "tray") or not self.tray:
            return
        from contextpulse_sight.icon import _COLORS, create_icon
        warning = _COLORS.get("dark", {}).get("warning", "#F0B429")
        paused = self._sight_app and self._sight_app.paused
        self.tray.icon = create_icon(warning if paused else None)
        self.tray.title = self._get_status_text()

    # ── Bundled MCP server (installed build only) ─────────────────

    def _start_bundled_mcp_server(self) -> None:
        """Start the MCP server as a child process, in the installed build only.

        From source, the MCP server is a separate ``python -m
        contextpulse_core.mcp_unified`` process that an external supervisor
        (scripts/daemon-watchdog.ps1) starts. A buyer's machine has neither a
        Python nor that supervisor, so the frozen daemon re-runs its own
        executable with ``--mcp-server``. Fail-soft: capture keeps running.
        """
        if not getattr(sys, "frozen", False):
            return
        if getattr(self, "stop_event", None) is not None and self.stop_event.is_set():
            return  # quitting: never start a child that _quit has already passed
        cmd = _bundled_mcp_command()
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            # The child's own output goes to a log file the parent opens, so a
            # startup failure is readable even if the child never gets that far.
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            with open(OUTPUT_DIR / "mcp_server.log", "ab") as log:
                self._mcp_proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    creationflags=flags,
                )
            if not getattr(self, "_mcp_atexit", False):
                # sys.exit paths (tray restart limit, fatal crash) skip _quit.
                atexit.register(self._stop_bundled_mcp_server)
                self._mcp_atexit = True
            logger.info("MCP server started (pid=%d): %s", self._mcp_proc.pid, " ".join(cmd[1:]))
        except OSError as exc:
            self._mcp_proc = None
            self._module_errors["mcp"] = str(exc)
            logger.exception("MCP server failed to start: %s", exc)

    def _check_bundled_mcp_server(self) -> None:
        """Watchdog tick: restart a dead MCP child, at most MCP_MAX_RESTARTS times."""
        proc = self._mcp_proc
        if proc is None or proc.poll() is None:
            return
        if self._mcp_restarts >= MCP_MAX_RESTARTS:
            return
        self._mcp_restarts += 1
        logger.warning(
            "MCP server exited (code=%s) — restart %d/%d",
            proc.returncode, self._mcp_restarts, MCP_MAX_RESTARTS,
        )
        self._start_bundled_mcp_server()

    def _stop_bundled_mcp_server(self) -> None:
        proc, self._mcp_proc = self._mcp_proc, None
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    def _quit(self) -> None:
        logger.info("ContextPulse shutting down")
        self._running = False
        self._stop_modules()
        try:
            self._stop_bundled_mcp_server()
        except Exception:
            logger.exception("MCP server stop failed")

        # Clean up tkinter root
        try:
            from contextpulse_core.gui_theme import destroy_root
            destroy_root()
        except Exception:
            pass

        # Release mutex
        if hasattr(self, "_mutex") and self._mutex:
            get_platform_provider().release_single_instance_lock(self._mutex)

        if hasattr(self, "tray") and self.tray:
            self.tray.stop()

    # ── Main Entry ────────────────────────────────────────────────

    def run(self) -> None:
        """Main entry point — single-instance guard, start modules, run tray.

        The single-instance guard normally already ran in ``main()`` BEFORE
        this daemon was constructed, so ``self._mutex`` is pre-set here (see
        ``_acquire_single_instance_or_exit`` and cp-daemon-double-launch-
        race-wastes-4s). This is a fallback for any caller that constructs
        and runs a ``ContextPulseDaemon`` directly without going through
        ``main()`` first — it keeps ``run()`` a complete guard on its own.

        Same pattern for the Session 0 guard: ``main()`` checks it before
        ``ContextPulseDaemon()`` is even constructed (cheapest possible
        rejection), and this is the fallback for direct construct-and-run
        callers.
        """
        _refuse_if_session_0()
        if not getattr(self, "_mutex", None):
            self._mutex = _acquire_single_instance_or_exit()

        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

        # One-time redaction of rows written before capture-side redaction
        # shipped. In run(), not __init__: a constructor must not do I/O, and
        # constructing a daemon in a test must not touch the real store.
        # Threaded, because it is a full-table scan -- run synchronously it
        # blocks startup for as long as the sweep takes, which on a real
        # multi-month events table is long enough to be a hang. That is safe
        # here specifically because the search paths redact independently, so
        # the oracle is already closed with or without this; the sweep is a
        # data cleanup and defence in depth, not the control.
        start_secret_migration()

        logger.info("ContextPulse starting (pid=%d)", os.getpid())
        logger.info("Modules: %s", ", ".join(n for n, _ in self._modules))
        if self._module_errors:
            logger.warning("Module errors: %s", self._module_errors)

        # Start all modules
        self._start_modules()
        # Installed build: this daemon is also the MCP server's supervisor.
        self._start_bundled_mcp_server()

        # Rebuild context vocabulary from project directories (non-blocking).
        # This generates vocabulary_context.json with CamelCase project names
        # so Voice can correct "context pulse" → "ContextPulse" etc.
        try:
            from contextpulse_voice.context_vocab import rebuild_context_vocabulary
            count = rebuild_context_vocabulary()
            logger.info("Context vocabulary rebuilt: %d entries", count)
        except Exception:
            logger.debug("Context vocabulary rebuild skipped (voice not available)")

        # Start daemon watchdog for Voice + Touch
        self._daemon_watchdog_thread = threading.Thread(
            target=self._watchdog_loop, daemon=True
        )
        self._daemon_watchdog_thread.start()

        # Opt-in fact distillation (cp-first-answer-has-no-facts). Off unless
        # facts_schedule_hours > 0; read every minute, so the tray toggle takes
        # effect without a restart.
        # A failed pass shows a tray notice and facts=ERR in the tooltip, not only a
        # log line (cp-consolidator-bare-claude-name).
        self._fact_schedule = FactSchedule(on_failure=self._on_fact_pass_failed)
        self._fact_schedule_thread = self._fact_schedule.start(self.stop_event)

        # First-run welcome. AFTER the modules, the MCP server and the watchdog
        # have started (cp-first-run-dialog-blocks-capture: when it ran first,
        # a new user's machine captured nothing and port 8420 stayed closed for
        # as long as the dialog sat unread). On Windows it opens from
        # _on_tray_ready, so the tray icon -- with Pause Capture and Quit --
        # is on screen before the dialog that says capture is running. macOS
        # keeps it on the main thread before the menu bar (Tk there must own
        # the main thread).
        self._welcome_pending = is_first_run()
        if self._welcome_pending and sys.platform == "darwin":
            self._welcome_pending = False
            self._show_welcome_safely()

        # System tray — platform-branched
        if sys.platform == "darwin":
            from contextpulse_core.tray_macos import create_tray
            self.tray = create_tray(self)
            logger.info("ContextPulse running — Sight + Voice + Touch (macOS menu bar)")
            self.tray.run()  # blocks on main thread (AppKit requirement)
        else:
            from contextpulse_sight.icon import create_icon
            self.tray = pystray.Icon(
                name="ContextPulse",
                icon=create_icon(),
                title=self._get_status_text(),
                menu=self._create_tray_menu(),
            )
            logger.info("ContextPulse running — Sight + Voice + Touch")

            # Keep-alive sentinel: pystray.Icon.run() can exit silently when
            # Windows rebuilds the notification area (explorer.exe restart,
            # WM_ENDSESSION, clipboard interaction).  We retry automatically
            # so the daemon doesn't die.
            #
            # The restart budget counts only *rapid* exits. A tray that ran
            # healthy for a while before glitching is not a boot-loop, so its
            # counter resets — otherwise occasional notification-area rebuilds
            # accumulate over ~24h and silently exhaust the budget. When the
            # budget IS genuinely exhausted we exit NON-ZERO so the external
            # watchdog treats it as a crash and relaunches (exit 0 reads as a
            # graceful shutdown and the watchdog would stop too).
            _MAX_TRAY_RESTARTS = 5
            _HEALTHY_RUN_SECONDS = 300  # ran this long → not a boot-loop, reset budget
            _tray_attempt = 0
            while True:
                _tray_start = time.time()
                # blocks until quit or unexpected exit; setup shows the icon and
                # any notice raised before it existed (_on_tray_ready)
                self.tray.run(setup=self._on_tray_ready)
                _tray_runtime = time.time() - _tray_start
                if not self._running:
                    break  # intentional quit via menu

                if _tray_runtime > _HEALTHY_RUN_SECONDS:
                    _tray_attempt = 0  # stable run before glitch — not a boot-loop
                _tray_attempt += 1
                if _tray_attempt > _MAX_TRAY_RESTARTS:
                    logger.error(
                        "Tray restart limit reached (%d rapid exits) — daemon exiting non-zero for watchdog relaunch",
                        _MAX_TRAY_RESTARTS,
                    )
                    sys.exit(1)

                logger.warning(
                    "Tray exited unexpectedly after %.0fs (attempt %d/%d) — restarting",
                    _tray_runtime, _tray_attempt, _MAX_TRAY_RESTARTS,
                )
                try:
                    from contextpulse_sight.icon import create_icon
                    self.tray = pystray.Icon(
                        name="ContextPulse",
                        icon=create_icon(),
                        title=self._get_status_text(),
                        menu=self._create_tray_menu(),
                    )
                except Exception:
                    logger.exception("Failed to recreate tray icon")
                    sys.exit(1)


def _write_fatal_crash_log(header: str) -> None:
    """Append a fatal top-level crash entry to CRASH_LOG, rotating first.

    Mirrors ``ContextPulseDaemon._log_crash``'s format and rotation behavior
    but is standalone at module level: a fatal MemoryError/Exception in
    ``main()`` can occur before (or instead of) a ``ContextPulseDaemon``
    instance ever existing, so there is no ``self`` to call ``_log_crash``
    on. Without the ``rotate_if_oversized`` call, a crash loop on this path
    can regrow ``contextpulse_crash.log`` without bound — this is exactly
    the path that caused the original 431MB/339MB unrotated logs (see
    ``log_rotation.py`` module docstring). Never raises: this runs on the
    process-death path, where a logging failure must not mask the original
    crash.
    """
    try:
        rotate_if_oversized(CRASH_LOG)
        with open(CRASH_LOG, "a", encoding="utf-8") as f:
            f.write(f"\n{'='*60}\n")
            f.write(f"{header}: {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(traceback.format_exc())
            f.write(f"\n{'='*60}\n")
    except Exception:
        pass


def _voice_model_needs_download() -> bool:
    """Whether starting voice will download the Whisper model first (no network call).

    macOS on Apple Silicon uses mlx-whisper, which manages its own model, so
    the faster-whisper check does not apply there.
    """
    if sys.platform == "darwin":
        return False
    from contextpulse_voice.config import get_voice_config
    from contextpulse_voice.model_manager import model_needs_download

    return model_needs_download(get_voice_config()["whisper_model"])


MCP_DEFAULT_PORT = 8420  # contextpulse_core.mcp_unified.MCP_PORT; not imported (heavy module)
MCP_MAX_RESTARTS = 3
_INSTANCE_BASE = "ContextPulse_SingleInstance"


def _single_instance_name() -> str:
    """Name of the single-instance mutex.

    ``CONTEXTPULSE_INSTANCE`` appends a suffix so a second, fully isolated
    instance (its own APPDATA / output dir, e.g. an installed build being
    smoke-tested next to a dev checkout) can run. Unset = the historic name, so
    upgrades still see an older running copy. Not a security control: the
    mutex only prevents accidental double launches by the same user.
    """
    suffix = os.environ.get("CONTEXTPULSE_INSTANCE", "")
    if not suffix:
        return _INSTANCE_BASE
    if len(suffix) > 64 or not suffix.replace("-", "").replace("_", "").isalnum():
        print(f"instance suffix must be 1-64 letters, digits, '-' or '_': {suffix!r}",
              file=sys.stderr)
        sys.exit(2)
    return f"{_INSTANCE_BASE}_{suffix}"


def _bundled_mcp_command() -> list[str]:
    """argv the installed daemon uses to start its MCP server child."""
    raw = os.environ.get("CONTEXTPULSE_MCP_PORT", "")
    port = MCP_DEFAULT_PORT
    if raw:
        if raw.isdigit() and 0 < int(raw) < 65536:
            port = int(raw)
        else:
            logger.warning("Ignoring invalid CONTEXTPULSE_MCP_PORT=%r; using %d", raw, port)
    return [sys.executable, "--mcp-server", "--port", str(port)]


def _ensure_std_streams(log_path: Path) -> None:
    """Give a windowed (no-console) build real stdout/stderr.

    A PyInstaller ``console=False`` exe starts with ``sys.stdout`` and
    ``sys.stderr`` set to None. uvicorn calls ``sys.stdout.isatty()`` while
    configuring logging and dies on None, so the MCP server child would exit
    at startup with nowhere to say why. Point both at a log file instead.
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stream = open(log_path, "a", encoding="utf-8", errors="replace", buffering=1)  # noqa: SIM115
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def _acquire_single_instance_or_exit() -> object:
    """Kill zombie ContextPulse processes and acquire the single-instance mutex.

    Exits the process (``sys.exit(1)``) if another instance already holds
    the lock. Extracted to a standalone function so ``main()`` can call it
    BEFORE constructing ``ContextPulseDaemon()`` — module init (Sight, Voice,
    Touch, the Phase-1 knowledge ingestor) does real work, and paying that
    cost only to discover another instance already won the race wastes it
    every time two launch attempts overlap (observed ~4-7s per occurrence at
    the nightly 4am restart racing a manual relaunch — see
    cp-daemon-double-launch-race-wastes-4s).
    """
    platform = get_platform_provider()

    # Kill zombie ContextPulse processes before acquiring mutex. These are
    # leftover pythonw processes from previous crashes or the mutex race
    # condition (fixed in windows.py).
    my_pid = os.getpid()
    if hasattr(platform, "find_contextpulse_processes"):
        zombies = platform.find_contextpulse_processes(exclude_pid=my_pid)
        if zombies:
            logger.warning(
                "Found %d zombie ContextPulse process(es): %s — killing",
                len(zombies), zombies,
            )
            for pid in zombies:
                platform.kill_process(pid)
                logger.info("Killed zombie pid=%d", pid)
            # Brief pause to let the OS release the mutex
            time.sleep(0.5)

    mutex = platform.acquire_single_instance_lock(_single_instance_name())
    if mutex is None:
        logger.error("ContextPulse is already running. Exiting.")
        print("ContextPulse is already running.", file=sys.stderr)
        sys.exit(1)
    return mutex


AUTO_CONTEXT_MODULE = "contextpulse_core.auto_context"
CONSOLIDATOR_MODULE = fact_schedule.CONSOLIDATOR_MODULE
# installer.iss runs `-m contextpulse_sight.setup install|uninstall claude-code`.
MCP_SETUP_MODULE = "contextpulse_sight.setup"
TRANSCRIBE_FLAG = "--transcribe"  # contextpulse_voice.transcribe_cli.FLAG


def _auto_context_argv(argv: list[str]) -> list[str] | None:
    """The auto-context arguments if ``argv`` is ``-m contextpulse_core.auto_context ...``."""
    if len(argv) >= 2 and argv[0] == "-m" and argv[1] == AUTO_CONTEXT_MODULE:
        return argv[2:]
    return None


def _run_setup(argv: list[str]) -> None:
    """``contextpulse --setup [client] [--force] [--no-auto-context]``."""
    from contextpulse_sight import setup as sight_setup

    idx = argv.index("--setup")
    target = argv[idx + 1].lower() if idx + 1 < len(argv) else ""
    if target == "print":
        sight_setup.print_config()
        return

    if target in sight_setup.KNOWN_CLIENTS:
        # `--setup claude-code` configures claude-code and NOTHING else.
        # It used to fall through to setup_all(), which also configured
        # Cursor -- whose path was cwd-relative, so running this from a
        # checkout wrote the live token into the working tree of a public
        # repo. Naming a client now means that client only.
        sight_setup.setup_client(target)
    elif target and not target.startswith("-"):
        print(f"Unknown client: {target}")
        print(f"Supported: {', '.join(sight_setup.KNOWN_CLIENTS)}, print")
        return
    else:
        target = ""
        sight_setup.setup_all()

    # Auto-context is on by default wherever Claude Code is configured; the step
    # prints what it sends and how to opt out (--no-auto-context, off, uninstall).
    from contextpulse_core import auto_context

    auto_context.setup_step(target, argv)

    # Install companion skills (both the all-clients and single-client paths)
    print("\n--- Companion Skills ---")
    from contextpulse_core import skill_setup

    force = "--force" in argv
    skill_setup.install_skills("claude-code", force=force)
    skill_setup.install_skills("gemini", force=force)
    skill_setup.print_ecosystem_status()


def main() -> None:
    """Entry point for contextpulse CLI command."""
    # Licence commands: no daemon, no mutex, no log file. Same code path as the
    # tray's "Enter License Key" dialog (license.save_license).
    from contextpulse_core import license_cli

    if license_cli.handles(sys.argv[1:]):
        sys.exit(license_cli.main(sys.argv[1:]))

    # Auto-context from the installed build: the hook `install` registers is
    # ``ContextPulseCLI.exe -m contextpulse_core.auto_context hook``, because a
    # frozen build has no Python to run the module. No daemon, no lock, no log.
    ac_argv = _auto_context_argv(sys.argv[1:])
    if ac_argv is not None:
        from contextpulse_core import auto_context

        sys.exit(auto_context.main(ac_argv))

    # `-m contextpulse_core.probe_consolidator ...`: distil facts from the
    # installed build. Any other `-m` is refused rather than falling through to
    # start a daemon, which would never return to the caller.
    mod_argv = sys.argv[1:]
    if mod_argv and mod_argv[0] == "-m":
        module = mod_argv[1] if len(mod_argv) > 1 else ""
        if module == CONSOLIDATOR_MODULE:
            from contextpulse_core import probe_consolidator

            sys.exit(probe_consolidator.main(mod_argv[2:]))
        if module == MCP_SETUP_MODULE:
            from contextpulse_sight import setup as sight_setup

            sys.exit(sight_setup.main(mod_argv[2:]))
        print(
            f"Unknown module for -m: {module or '(none)'}. Supported: "
            f"{AUTO_CONTEXT_MODULE}, {CONSOLIDATOR_MODULE}, {MCP_SETUP_MODULE}",
            file=sys.stderr,
        )
        sys.exit(2)

    # `--transcribe FILE`: check the voice model without a microphone. Matched
    # here, not by importing the voice package first, so a source install
    # without it gets an error instead of a daemon.
    if any(a.split("=", 1)[0] == TRANSCRIBE_FLAG for a in sys.argv[1:]):
        try:
            transcribe_cli = importlib.import_module("contextpulse_voice.transcribe_cli")
        except ImportError:
            print("--transcribe needs the ContextPulse voice package.", file=sys.stderr)
            sys.exit(2)
        sys.exit(transcribe_cli.main(sys.argv[1:]))

    # Installed build: the same executable runs the MCP server when the daemon
    # re-launches it with --mcp-server (see _start_bundled_mcp_server). Before
    # the Session 0 guard on purpose: the server captures nothing.
    if "--mcp-server" in sys.argv:
        _ensure_std_streams(OUTPUT_DIR / "mcp_server.log")
        sys.argv = [sys.argv[0], *[a for a in sys.argv[1:] if a != "--mcp-server"]]
        from contextpulse_core import mcp_unified

        mcp_unified.main()
        return

    _setup_logging()

    # Handle --setup flag for MCP config + companion skills + auto-context
    if "--setup" in sys.argv:
        _run_setup(sys.argv[1:])
        return

    # Handle --status flag
    if "--status" in sys.argv:
        from contextpulse_core.skill_setup import print_ecosystem_status
        print_ecosystem_status()
        return

    # Refuse to run in Windows Session 0 BEFORE anything else that assumes a
    # real desktop exists -- see _refuse_if_session_0's docstring. Checked
    # here (the actual daemon-run path), not above the --setup/--status
    # flags, which are inert CLI utilities that don't touch capture.
    _refuse_if_session_0()

    # Acquire the single-instance guard BEFORE constructing ContextPulseDaemon()
    # -- module init (Sight/Voice/Touch/knowledge) does real work, and checking
    # the mutex first means a losing launch attempt exits immediately instead
    # of paying that cost only to discover it lost the race.
    mutex = _acquire_single_instance_or_exit()

    try:
        logger.info("ContextPulse daemon starting (pid=%d)", os.getpid())
        daemon = ContextPulseDaemon()
        daemon._mutex = mutex
        daemon.run()
    except MemoryError:
        logger.error("Fatal MemoryError — forcing GC and writing crash log")
        import gc
        gc.collect()
        _write_fatal_crash_log("FATAL MemoryError")
        raise
    except Exception:
        logger.exception("Fatal error — daemon crashed")
        # Write crash to separate file for easy discovery
        _write_fatal_crash_log("FATAL DAEMON CRASH")
        raise


if __name__ == "__main__":
    main()
