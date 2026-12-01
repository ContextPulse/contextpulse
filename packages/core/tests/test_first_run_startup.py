"""First-run defects that blocked a stranger's first install.

1. cp-first-run-dialog-blocks-capture: the welcome dialog is modal and ran
   before any module or the MCP server started, so nothing captured and port
   8420 stayed closed until the user clicked Get Started.
2. The Whisper model download on first voice start had no on-screen notice
   that ever reached the user: the tray notice fired before the tray icon
   existed (and was frozen-build only), so the first dictation looked dead.

conftest.py mocks tkinter, pystray and windll before any import.
"""

import sys
import time
from unittest.mock import MagicMock, patch

import pytest
from contextpulse_core.daemon import ContextPulseDaemon


def make_daemon(tmp_path):
    """A daemon whose three modules are mocks (same shape as test_daemon._make_daemon)."""
    sight, voice, touch = MagicMock(), MagicMock(), MagicMock()
    sight._sight_module.is_alive.return_value = True
    voice.is_alive.return_value = True
    touch.is_alive.return_value = True

    def _sight(self):
        self._sight_app = sight
        self._modules.append(("sight", sight))

    def _voice(self):
        self._voice_module = voice
        self._modules.append(("voice", voice))

    def _touch(self):
        self._touch_module = touch
        self._modules.append(("touch", touch))

    with patch("contextpulse_core.daemon.EventBus", return_value=MagicMock()), \
         patch.object(ContextPulseDaemon, "_init_sight", _sight), \
         patch.object(ContextPulseDaemon, "_init_voice", _voice), \
         patch.object(ContextPulseDaemon, "_init_touch", _touch):
        daemon = ContextPulseDaemon()
    return daemon, {"sight": sight, "voice": voice, "touch": touch}


pytestmark = pytest.mark.skipif(
    sys.platform == "darwin", reason="drives the pystray (non-macOS) branch of run()",
)


class _InlineWelcomeThread:
    """threading.Thread stand-in: the cp-welcome thread runs its target on start(); others do nothing."""

    started: list = []

    def __init__(self, target=None, name=None, daemon=None, args=(), kwargs=None):
        self._target, self.name = target, name

    def start(self):
        if self.name == "cp-welcome":
            _InlineWelcomeThread.started.append(self.name)
            self._target()


def _run_once(daemon, *, first_run: bool, dialog=None, tray_runs: int = 1):
    """Drive daemon.run() through *tray_runs* tray iterations with every OS seam mocked.

    The mock tray behaves like pystray: run(setup=cb) calls cb(icon) on start
    (pystray does it on its setup thread; here inline), and the icon starts
    invisible until setup sets ``visible``.
    """
    mock_platform = MagicMock()
    mock_platform.find_contextpulse_processes.return_value = []
    mock_platform.acquire_single_instance_lock.return_value = object()
    mock_tray = MagicMock()
    mock_tray.visible = False
    runs = {"n": 0}

    def _run(*args, setup=None, **kwargs):
        runs["n"] += 1
        if setup is not None:
            setup(mock_tray)
        if runs["n"] >= tray_runs:
            daemon._running = False
        else:
            mock_tray.visible = False  # tray exited unexpectedly; recreated next

    mock_tray.run.side_effect = _run
    _InlineWelcomeThread.started = []
    with patch("contextpulse_core.daemon.get_windows_session_id", return_value=1), \
         patch("contextpulse_core.daemon.get_platform_provider", return_value=mock_platform), \
         patch("contextpulse_core.daemon.is_first_run", return_value=first_run), \
         patch("contextpulse_core.daemon.show_welcome_dialog", side_effect=dialog), \
         patch("contextpulse_core.daemon.start_secret_migration"), \
         patch.object(ContextPulseDaemon, "_create_tray_menu", return_value=MagicMock()), \
         patch("contextpulse_core.daemon.threading.Thread", _InlineWelcomeThread), \
         patch("contextpulse_core.daemon.pystray.Icon", return_value=mock_tray), \
         patch("contextpulse_sight.icon.create_icon", return_value=MagicMock()):
        daemon.run()
    return mock_tray


class TestWelcomeDialogDoesNotBlockCapture:
    def test_modules_and_mcp_server_start_before_the_dialog_shows(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        seen = {}

        def _dialog():
            seen["modules_started"] = daemon._start_modules.called
            seen["mcp_started"] = daemon._start_bundled_mcp_server.called

        with patch.object(ContextPulseDaemon, "_start_modules") as sm, \
             patch.object(ContextPulseDaemon, "_start_bundled_mcp_server") as mcp:
            daemon._start_modules = sm
            daemon._start_bundled_mcp_server = mcp
            _run_once(daemon, first_run=True, dialog=_dialog)

        assert seen == {"modules_started": True, "mcp_started": True}, (
            "the welcome dialog is modal; anything started after it waits for Get Started"
        )

    def test_tray_icon_is_visible_before_the_dialog_opens(self, tmp_path):
        # Consent: a stranger must be able to see and stop capture (Pause
        # Capture, Quit) from the moment the dialog says capture is running.
        daemon, _ = make_daemon(tmp_path)
        seen = {}

        def _dialog():
            seen["tray_run_called"] = daemon.tray.run.called
            seen["tray_visible"] = daemon.tray.visible

        with patch.object(ContextPulseDaemon, "_start_modules"), \
             patch.object(ContextPulseDaemon, "_start_bundled_mcp_server"):
            _run_once(daemon, first_run=True, dialog=_dialog)
        assert seen == {"tray_run_called": True, "tray_visible": True}

    def test_dialog_runs_on_its_own_thread_not_the_setup_thread(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        with patch.object(ContextPulseDaemon, "_start_modules"), \
             patch.object(ContextPulseDaemon, "_start_bundled_mcp_server"):
            _run_once(daemon, first_run=True, dialog=lambda: None)
        assert _InlineWelcomeThread.started == ["cp-welcome"]

    def test_dialog_opens_once_when_the_tray_restarts(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        calls = []
        with patch.object(ContextPulseDaemon, "_start_modules"), \
             patch.object(ContextPulseDaemon, "_start_bundled_mcp_server"), \
             patch("contextpulse_sight.icon.create_icon", return_value=MagicMock()):
            tray = _run_once(daemon, first_run=True, dialog=lambda: calls.append(1), tray_runs=2)
        assert tray.run.call_count == 2
        assert calls == [1]

    def test_dialog_is_shown_on_first_run(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        calls = []
        with patch.object(ContextPulseDaemon, "_start_modules"), \
             patch.object(ContextPulseDaemon, "_start_bundled_mcp_server"):
            _run_once(daemon, first_run=True, dialog=lambda: calls.append(1))
        assert calls == [1]

    def test_dialog_is_not_shown_on_later_runs(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        calls = []
        with patch.object(ContextPulseDaemon, "_start_modules"), \
             patch.object(ContextPulseDaemon, "_start_bundled_mcp_server"):
            _run_once(daemon, first_run=False, dialog=lambda: calls.append(1))
        assert calls == []

    def test_a_dialog_that_raises_does_not_stop_the_tray(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)

        def _boom():
            raise RuntimeError("no display")

        with patch.object(ContextPulseDaemon, "_start_modules"), \
             patch.object(ContextPulseDaemon, "_start_bundled_mcp_server"):
            tray = _run_once(daemon, first_run=True, dialog=_boom)
        tray.run.assert_called_once()

    def test_tray_run_gets_the_ready_callback(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        with patch.object(ContextPulseDaemon, "_start_modules"), \
             patch.object(ContextPulseDaemon, "_start_bundled_mcp_server"):
            tray = _run_once(daemon, first_run=False)
        assert tray.run.call_args.kwargs.get("setup") == daemon._on_tray_ready


class TestNoticesWaitForTheTray:
    def test_notice_before_tray_exists_is_queued_then_shown(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        daemon._notify_tray("Downloading voice model", "msg", key="voice-model")
        icon = MagicMock()
        icon.visible = False
        daemon.tray = icon
        daemon._on_tray_ready(icon)
        assert icon.visible is True
        icon.notify.assert_called_once_with("msg", "Downloading voice model")

    def test_notice_while_tray_invisible_is_queued_not_lost(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        icon = MagicMock()
        icon.visible = False
        daemon.tray = icon
        daemon._notify_tray("Downloading voice model", "msg", key="voice-model")
        icon.notify.assert_not_called()
        daemon._on_tray_ready(icon)
        icon.notify.assert_called_once_with("msg", "Downloading voice model")

    def test_a_later_notice_with_the_same_key_replaces_the_queued_one(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        daemon._notify_tray("Downloading voice model", "a", key="voice-model")
        daemon._notify_tray("Voice dictation ready", "b", key="voice-model", force=True)
        icon = MagicMock()
        icon.visible = False
        daemon._on_tray_ready(icon)
        icon.notify.assert_called_once_with("b", "Voice dictation ready")

    def test_queued_notices_are_shown_once(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        daemon._notify_tray("T", "m", key="k")
        icon = MagicMock()
        icon.visible = False
        daemon._on_tray_ready(icon)
        daemon._on_tray_ready(icon)  # tray restarted
        assert icon.notify.call_count == 1

    def test_force_bypasses_the_debounce(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        daemon.tray = MagicMock()
        daemon._last_tray_notification = time.time()
        daemon._notify_tray("Voice dictation ready", "m", force=True)
        daemon.tray.notify.assert_called_once_with("m", "Voice dictation ready")

    def test_shown_notice_is_logged_by_title(self, tmp_path, caplog):
        daemon, _ = make_daemon(tmp_path)
        daemon.tray = MagicMock()
        with caplog.at_level("INFO", logger="contextpulse.daemon"):
            daemon._notify_tray("Downloading voice model", "m", force=True)
        assert "Tray notice shown: Downloading voice model" in caplog.text

    def test_queued_notice_is_logged_by_title(self, tmp_path, caplog):
        daemon, _ = make_daemon(tmp_path)
        with caplog.at_level("INFO", logger="contextpulse.daemon"):
            daemon._notify_tray("Downloading voice model", "m", key="voice-model")
        assert "Tray notice queued until the tray is visible: Downloading voice model" in caplog.text

    def test_a_notify_that_raises_does_not_break_ready(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        daemon._notify_tray("T", "m", key="k")
        icon = MagicMock()
        icon.visible = False
        icon.notify.side_effect = OSError("shell not ready")
        daemon._on_tray_ready(icon)  # must not raise
        assert icon.visible is True


class TestVoiceModelDownloadNotice:
    def _start(self, daemon, needs_download, start_side_effect=None):
        daemon._voice_module.start.side_effect = start_side_effect
        notices = []
        statuses = []

        def _rec(title, message, *, key=None, force=False):
            notices.append(title)
            statuses.append(daemon._get_status_text())

        with patch("contextpulse_core.daemon._voice_model_needs_download", return_value=needs_download), \
             patch.object(daemon, "_notify_tray", side_effect=_rec), \
             patch.object(daemon, "_update_tray"), \
             patch.object(daemon, "_log_crash"):
            daemon._start_voice_with_progress()
        return notices, statuses

    def test_download_shows_downloading_then_ready(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        notices, _ = self._start(daemon, needs_download=True)
        assert notices == ["Downloading voice model", "Voice dictation ready"]

    def test_tooltip_says_downloading_while_the_model_downloads(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        _, statuses = self._start(daemon, needs_download=True)
        assert "voice=DOWNLOADING" in statuses[0]
        assert "voice=DOWNLOADING" not in daemon._get_status_text()

    def test_no_notice_when_the_model_is_already_there(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        notices, _ = self._start(daemon, needs_download=False)
        assert notices == []

    def test_failed_download_says_so(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        notices, _ = self._start(daemon, needs_download=True,
                                 start_side_effect=RuntimeError("Could not download"))
        assert notices == ["Downloading voice model", "Voice dictation unavailable"]
        assert "voice" in daemon._module_errors
        assert "voice=DOWNLOADING" not in daemon._get_status_text()

    def test_check_that_raises_still_starts_voice(self, tmp_path):
        daemon, _ = make_daemon(tmp_path)
        with patch("contextpulse_core.daemon._voice_model_needs_download",
                   side_effect=OSError("disk")), \
             patch.object(daemon, "_notify_tray"), patch.object(daemon, "_update_tray"):
            daemon._start_voice_with_progress()
        daemon._voice_module.start.assert_called_once()
