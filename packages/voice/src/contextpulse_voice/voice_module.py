# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Jerard Ventures LLC

"""VoiceModule — ModalityModule implementation for voice capture and transcription.

Wraps the recorder, transcriber, cleanup, vocabulary, and paster pipeline
to emit ContextEvents through the EventBus.
with a spine-compatible lifecycle.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from typing import Any, Callable

from contextpulse_core.license import has_pro_access
from contextpulse_core.redact import redact_payload, redacted_text_digest
from contextpulse_core.spine import (
    ContextEvent,
    EventType,
    Modality,
    ModalityModule,
)
from pynput import keyboard as kb

from contextpulse_voice.audio_samples import keep_sample
from contextpulse_voice.brief import BriefOutcome, make_brief
from contextpulse_voice.cleanup import (
    CleanupOutcome,
    clean,
    clean_basic,
    clean_dictation,
    strip_leading_filler,
)
from contextpulse_voice.config import AUDIO_SAMPLES_DIR, get_api_key, get_voice_config
from contextpulse_voice.edit import EditOutcome, is_empty_selection_line_copy, make_edit
from contextpulse_voice.hotkey_suppress import HotkeyKeySuppressor, listener_kwargs
from contextpulse_voice.llm_backend import resolve_backend
from contextpulse_voice.paster import (
    copy_selection,
    focused_is_terminal,
    foreground_window_id,
    modifiers_held,
    note_caret_moved,
    paste_text,
    read_clipboard_text,
    read_terminal_selection,
    restore_clipboard_text,
    set_drop_notifier,
    terminal_safe_text,
    terminal_selection_readable,
)
from contextpulse_voice.recorder import Recorder
from contextpulse_voice.routed_cleanup import RoutedSentenceCleaner
from contextpulse_voice.streaming import (
    StreamingFailed,
    StreamingSession,
    StreamResult,
    assemble,
    split_sentences,
)
from contextpulse_voice.vocabulary import apply_punctuation, apply_vocabulary

logger = logging.getLogger(__name__)

# Voice edit is free for everyone while dictation is in beta (launch terms,
# 2026-11-29: dictation free and labelled beta, Voice Pro off sale). Both Pro
# checks below -- the cached one at the hotkey press and the authoritative one
# before anything is copied -- read this one switch. Set True to put voice
# edit back behind the Pro licence or trial.
VOICE_EDIT_NEEDS_PRO = False

# Keys after which the next dictation must not be joined to the last one with
# a space: they end the line, leave the field or move the caret.
_CARET_KEYS = frozenset({
    kb.Key.enter, kb.Key.tab, kb.Key.esc, kb.Key.up, kb.Key.down, kb.Key.left,
    kb.Key.right, kb.Key.home, kb.Key.end, kb.Key.page_up, kb.Key.page_down,
})

# Focus reached a terminal only after a voice edit started elsewhere, so no
# terminal selection was captured at the press.
_TERMINAL_NOTICE = "Voice edit can't replace terminal text"
_TERMINAL_NO_SELECTION = "Select terminal text first"
_TERMINAL_TYPED = "Edited text typed at cursor"


# The streaming tail replaces the 0.7 s sleep + energy wait; it is capped at
# the same total the old tail could reach.
_STREAM_MAX_TAIL_S = 2.7


class _TerminalCapture:
    """The terminal selection, read on its own thread the moment the edit hotkey fires.

    Windows Terminal clears its selection on the next key it receives, so the
    selection is read at the press, not after the instruction. The window is
    recorded too: the rewrite is typed only into the window it came from.
    """

    WAIT_S = 2.0

    def __init__(self, window: int | None) -> None:
        self.window = window
        self.text = ""
        self.done = threading.Event()

    def run(self) -> None:
        try:
            self.text = read_terminal_selection()
        finally:
            self.done.set()

    def result(self) -> str:
        """The captured text, or "" if the read had not finished within WAIT_S."""
        return self.text if self.done.wait(self.WAIT_S) else ""

# Parse hotkey string into pynput keys
_HOTKEY_MAP = {
    "ctrl": kb.Key.ctrl_l,
    "shift": kb.Key.shift_l,
    "alt": kb.Key.alt_l,
    "space": kb.Key.space,
}


def _parse_hotkey(hotkey_str: str) -> set:
    """Parse 'ctrl+space' into a set of pynput keys."""
    keys = set()
    for part in hotkey_str.lower().split("+"):
        part = part.strip()
        if part in _HOTKEY_MAP:
            keys.add(_HOTKEY_MAP[part])
        else:
            keys.add(kb.KeyCode.from_char(part))
    return keys



def _warm_vocabulary() -> None:
    """Build the vocabulary patterns and term index before the first paste.

    The context filter scans ~/Projects and the skills (~0.2 s). On failure
    the first dictation loads them instead.
    """
    try:
        from contextpulse_voice import vocabulary
        vocabulary.apply_vocabulary("warm")
    except Exception:
        logger.warning("Vocabulary preload failed; it will load on the first dictation",
                       exc_info=True)

class VoiceModule(ModalityModule):
    """Voice capture and transcription module for ContextPulse.

    Usage:
        module = VoiceModule()
        module.register(event_bus.emit)
        module.start()
        # ... module runs in background, emitting events on hotkey press/release
        module.stop()
    """

    def __init__(self, model_size: str | None = None) -> None:
        self._callback: Callable[[ContextEvent], None] | None = None
        self._running = False
        # True from the top of start() until it returns or raises. start()
        # loads the Whisper model before _running goes True, which can take
        # longer than the daemon watchdog's 15 s tick; is_starting() is how
        # the watchdog tells "still loading" from "died".
        self._starting = False
        self._start_lock = threading.Lock()
        self._events_emitted = 0
        self._last_timestamp: float | None = None
        self._error: str | None = None

        # Lazy init — transcriber is heavy (loads model)
        self._recorder: Recorder | None = None
        self._transcriber = None
        self._listener: kb.Listener | None = None
        self._overlay = None  # Recording overlay (lazy init)
        # Hash of the most recent paste the paster had to drop. Compared
        # against the paste about to be reported so a dropped paste's overlay
        # message is not immediately overwritten by "Ready".
        self._last_dropped_hash: str | None = None

        self._recording = False
        # True from the moment we decide to open the recorder's stream
        # until the background stop/transcribe thread has actually closed
        # it (i.e. stop_after_silence() has returned) -- NOT just until key
        # release. _recording alone used to gate a new start(), but it goes
        # False on key release while the stream is still open (tail-buffer
        # sleep + silence detection can hold it open for up to
        # _TAIL_BUFFER_MS + _MAX_TAIL_S more). A hotkey re-press inside that
        # window passed the old guard and opened a second overlapping
        # PortAudio stream -- see Recorder.start()'s docstring for the
        # resulting crash. Recorder.start() now also defends against this
        # independently; this flag is what prevents it from ever having to.
        self._recorder_busy = False
        self._fixing = False
        # Brief mode. True from the brief hotkey press until the brief is
        # pasted (or the attempt is abandoned). While it is set, no dictation,
        # Fix-last or second brief may start: a brief takes 11-16 s, and a
        # dictation pasted in that window would interleave with it.
        self._briefing = False
        # Which hotkey the current recording belongs to, so its release is
        # judged against the right key set: "dictation" or "brief".
        self._record_mode = "dictation"
        self._last_brief: dict[str, Any] | None = None
        # Voice edit (free during the beta). True from the edit hotkey press until the
        # rewrite is pasted or abandoned; blocks every other hotkey meanwhile.
        self._editing = False
        self._last_edit: dict[str, Any] | None = None
        # Set when the edit hotkey fires in a terminal; taken (and cleared) by
        # the edit that recording produces.
        self._terminal_capture: _TerminalCapture | None = None
        # Last known answer of has_pro_access(), which reads licence files.
        # The hotkey press reads only this cache (None = not yet known, so the
        # recording starts and the release-time check decides); a refresh runs
        # on its own thread. Never call has_pro_access() on the listener thread.
        self._pro_access: bool | None = None
        self._pro_checked_at = 0.0
        self._pro_refreshing = False
        self._pressed_keys: set = set()
        self._last_wav_bytes: bytes | None = None
        # The streaming session of the dictation being recorded, if streaming
        # is on. Opened at the press, taken (and cleared) by the stop thread.
        self._stream: StreamingSession | None = None

        # Config
        cfg = get_voice_config()
        self._model_size = model_size or cfg["whisper_model"]
        self._hotkey_keys = _parse_hotkey(cfg["hotkey"])
        fix_hotkey = cfg.get("fix_hotkey") or ""
        self._fix_hotkey_keys = _parse_hotkey(fix_hotkey) if fix_hotkey.strip() else set()
        # An empty or absent brief hotkey switches brief mode off. .get() is
        # deliberate: the key is optional, and "off" is the correct reading of
        # its absence, not a silent zero.
        brief_hotkey = cfg.get("brief_hotkey") or ""
        self._brief_hotkey_keys = _parse_hotkey(brief_hotkey) if brief_hotkey.strip() else set()
        edit_hotkey = cfg.get("edit_hotkey") or ""
        self._edit_hotkey_keys = _parse_hotkey(edit_hotkey) if edit_hotkey.strip() else set()
        # always_use_llm is deliberately NOT cached here. Unlike the model
        # (loaded from disk) and the hotkeys (bound into a pynput listener),
        # it is a per-dictation branch, so caching it at construction made the
        # Settings checkbox a placebo for the life of the daemon -- ticked,
        # saved, and ignored until restart with nothing saying so. It is read
        # in _transcribe_and_paste instead, beside the backend check that
        # already goes to the same config file on every dictation.

    def get_modality(self) -> Modality:
        return Modality.VOICE

    def register(self, event_callback: Callable[[ContextEvent], None]) -> None:
        self._callback = event_callback

    def start(self) -> None:
        """Initialize recorder and transcriber, start hotkey listener.

        A call that lands while another start() is still loading returns at
        once, so one module never starts two keyboard listeners.
        """
        with self._start_lock:
            if self._running or self._starting:
                return
            self._starting = True
        try:
            self._start_inner()
        finally:
            self._starting = False

    def _start_inner(self) -> None:
        self._recorder = Recorder()
        # Warm up PortAudio device so the first hotkey press isn't delayed
        # by 100-500ms of WASAPI initialization (which would happen on the
        # keyboard hook thread and prevent the recording overlay from
        # appearing until the user releases the hotkey).
        self._recorder.warm_start()

        # Lazy-load transcriber (downloads model on first use)
        from contextpulse_voice.transcriber import LocalTranscriber
        self._transcriber = LocalTranscriber(
            model_size=self._model_size, language=get_voice_config().get("language", "")
        )

        # Load the streaming VAD now, not on the first dictation's tail.
        try:
            from faster_whisper.vad import get_vad_model
            get_vad_model()
        except Exception:
            logger.debug("VAD preload failed (streaming falls back per dictation)", exc_info=True)

        # Build the vocabulary patterns and the term index now (the context
        # filter scans ~/Projects and the skills, ~0.2 s), not on the first paste.
        threading.Thread(target=_warm_vocabulary, name="cp-vocab-warm", daemon=True).start()

        # Initialize recording overlay (visual feedback)
        try:
            from contextpulse_voice.overlay import RecordingOverlay
            self._overlay = RecordingOverlay()
            logger.info("Recording overlay initialized")
        except Exception:
            logger.debug("Overlay failed to initialize — running headless")
            self._overlay = None

        # A paste the paster has to drop (clipboard lock contention) is
        # otherwise invisible to the user. The paster owns no UI, so it calls
        # back here and this module puts it on the overlay it already owns.
        set_drop_notifier(self._on_paste_dropped)

        self._running = True
        self._error = None

        # Start keyboard listener in a thread. pynput only observes keys, so
        # each hotkey's Space also reached the focused app (and auto-repeated
        # while held): in a terminal it cleared the selection a voice edit was
        # about to replace. The suppressor eats a hotkey's trigger key in the
        # low-level hook and re-posts it to this listener (hotkey_suppress.py).
        suppressor = HotkeyKeySuppressor([
            self._hotkey_keys, self._fix_hotkey_keys,
            self._brief_hotkey_keys, self._edit_hotkey_keys,
        ])
        self._listener = kb.Listener(
            on_press=self._on_press,
            on_release=self._on_release,
            **listener_kwargs(suppressor),
        )
        suppressor.listener = self._listener
        self._listener.daemon = True
        self._listener.start()

        logger.info("VoiceModule started (model=%s)", self._model_size)

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        set_drop_notifier(None)
        if self._listener:
            self._listener.stop()
            self._listener = None
        logger.info("VoiceModule stopped")

    def _on_paste_dropped(self, text_hash: str) -> None:
        """Surface a dropped paste on the surfaces this module already has.

        The transcription is NOT lost — it is emitted before the paste, so it
        is in the DB and reachable over MCP — but the user speaks, waits and
        sees nothing appear. `_error` puts it in get_status(); the overlay is
        the part they actually see.
        """
        self._last_dropped_hash = text_hash
        self._error = f"Paste dropped (hash={text_hash}) — transcription saved"
        if self._overlay:
            self._overlay.show_paste_failed()

    def is_alive(self) -> bool:
        # On Windows, pynput's keyboard Listener thread can report is_alive()=False
        # even while the OS-level hook is still installed and processing events.
        # Using _listener.is_alive() here causes false negatives and a permanent
        # voice=OFF tray status. _running is set True by start() and False only
        # by stop() or a genuine exception, so it is the reliable source of truth.
        return self._running

    def is_starting(self) -> bool:
        """True while start() is still running (model load in progress)."""
        return self._starting

    def get_status(self) -> dict[str, Any]:
        return {
            "modality": "voice",
            "running": self._running,
            "events_emitted": self._events_emitted,
            "last_event_timestamp": self._last_timestamp,
            "error": self._error,
            "last_brief": self._last_brief,
            "last_edit": self._last_edit,
        }

    def _emit(self, event: ContextEvent) -> None:
        """Emit event via registered callback. Swallows errors."""
        if not self._callback or not self._running:
            return
        try:
            self._callback(event)
            self._events_emitted += 1
            self._last_timestamp = event.timestamp
        except Exception as exc:
            self._error = str(exc)
            logger.exception("VoiceModule emit error: %s", exc)

    def _get_foreground_info(self) -> tuple[str, str]:
        """Get current foreground app and window title."""
        try:
            from contextpulse_core.platform import get_platform_provider
            platform = get_platform_provider()
            return (platform.get_foreground_process_name(),
                    platform.get_foreground_window_title())
        except Exception:
            return ("", "")

    # ── Hotkey Handling ──────────────────────────────────────────────

    def _on_press(self, key: kb.Key | kb.KeyCode | None) -> None:
        try:
            self._on_press_inner(key)
        except Exception:
            # Catch ALL exceptions to prevent pynput listener thread from dying.
            # Common culprits: PortAudioError when audio device disconnects,
            # OSError on transient system issues. Log and continue.
            logger.exception("Error in voice _on_press handler (swallowed to keep listener alive)")

    def _on_press_inner(self, key: kb.Key | kb.KeyCode | None) -> None:
        if key in _CARET_KEYS:
            note_caret_moved()
        self._pressed_keys.add(key)
        if key in (kb.Key.ctrl_l, kb.Key.ctrl_r):
            self._pressed_keys.add(kb.Key.ctrl_l)
        if key in (kb.Key.shift_l, kb.Key.shift_r):
            self._pressed_keys.add(kb.Key.shift_l)
        if key in (kb.Key.alt_l, kb.Key.alt_r):
            self._pressed_keys.add(kb.Key.alt_l)

        # Voice-edit hotkey (hold). Checked FIRST: ctrl+alt+shift+space
        # contains the fix, brief and dictation hotkeys, which match by subset.
        edit_held = bool(self._edit_hotkey_keys) and self._edit_hotkey_keys.issubset(
            self._pressed_keys
        )
        if edit_held:
            if self._recording and self._record_mode in ("dictation", "brief") and not self._editing:
                # Pressed in another order: a dictation (or, with alt before
                # shift, a brief) started first. Same audio either way, so it
                # becomes an edit instruction. _briefing is released here
                # because only the edit path's finally will run for it now.
                self._record_mode = "edit"
                self._briefing = False
                self._editing = True
                logger.info("Recording upgraded to a voice edit")
                self._terminal_capture = None
                # In a terminal whose selection cannot be read, no capture is
                # made and _edit_selection refuses when the recording ends.
                if focused_is_terminal() and terminal_selection_readable():
                    self._begin_terminal_capture()
            elif (not self._recording and not self._recorder_busy
                  and not self._briefing and not self._editing):
                if VOICE_EDIT_NEEDS_PRO and not self._pro_access_for_hotkey():
                    logger.info("Voice edit needs ContextPulse Pro -- not recording")
                    if self._overlay:
                        self._overlay.show_notice("Voice edit needs Pro")
                    return
                self._terminal_capture = None
                if focused_is_terminal():
                    if not terminal_selection_readable():
                        # mintty, WezTerm, Alacritty: no UI Automation text, so
                        # the selection cannot be read. Say so now, not after
                        # a recording.
                        logger.info("Voice edit refused: this terminal's selection is unreadable")
                        if self._overlay:
                            self._overlay.show_notice(_TERMINAL_NOTICE)
                        return
                    # A terminal's output cannot be replaced in place, so the
                    # rewrite is typed at the cursor instead. Its selection is
                    # read now, before the recorder opens and before any key
                    # can reach the terminal and clear it.
                    self._begin_terminal_capture()
                self._start_recording("edit")
            return

        # Fix-last hotkey (press, not hold). The edit check above returns
        # first when space lands last. Known gap: pressing ctrl, shift, space
        # and only THEN alt fires Fix-last, because at the space press nothing
        # yet says an edit is coming.
        if (
            bool(self._fix_hotkey_keys) and self._fix_hotkey_keys.issubset(self._pressed_keys)
            and not self._recording
            and not self._fixing
            and not self._briefing
            and not self._editing
        ):
            self._fixing = True
            threading.Thread(target=self._fix_last, daemon=True).start()
            return

        # Brief hotkey (hold). Checked BEFORE dictation: ctrl+alt+space
        # contains ctrl+space, and hotkeys match by subset, so the dictation
        # branch below would also fire on it.
        brief_held = bool(self._brief_hotkey_keys) and self._brief_hotkey_keys.issubset(
            self._pressed_keys
        )
        if brief_held:
            if (not self._recording and not self._recorder_busy and not self._briefing
                    and not self._editing):
                self._start_recording("brief")
            elif self._recording and self._record_mode == "dictation" and not self._briefing:
                # Pressed in the other order (ctrl, space, then alt): the
                # dictation hotkey matched first and a dictation recording is
                # already running. The audio is the same either way, so the
                # recording becomes a brief rather than ignoring the hotkey.
                self._record_mode = "brief"
                self._briefing = True
                logger.info("Recording upgraded to a brief")
            return

        # Main dictation hotkey (hold)
        if (
            self._hotkey_keys.issubset(self._pressed_keys)
            and not (self._fix_hotkey_keys and self._fix_hotkey_keys.issubset(self._pressed_keys))
            and not self._recording
            and not self._recorder_busy
            and not self._briefing
            and not self._editing
        ):
            self._start_recording("dictation")

    def _begin_terminal_capture(self) -> None:
        """Start reading the terminal selection on its own thread. Listener-thread safe.

        Only a thread start runs here: the UI Automation read is a cross-process
        call and must not block key handling. A failure to start leaves no
        capture, and the edit then says no selection was found.
        """
        capture = _TerminalCapture(foreground_window_id())
        self._terminal_capture = capture
        try:
            threading.Thread(target=capture.run, daemon=True).start()
        except Exception:  # noqa: BLE001 -- must not break the listener
            logger.exception("Could not start the terminal selection read")
            capture.done.set()
        logger.info("Voice edit in a terminal: reading the selection")

    _PRO_CACHE_TTL_S = 300.0

    def _pro_access_for_hotkey(self) -> bool:
        """Pro gate for a hotkey press: cached, no disk work. Runs on the listener thread.

        A stale cache starts a refresh on its own thread. Unknown counts as
        allowed here, because _transcribe_and_edit checks again, authoritatively,
        before anything is copied or sent.
        """
        stale = time.monotonic() - self._pro_checked_at > self._PRO_CACHE_TTL_S
        if (stale or self._pro_access is None) and not self._pro_refreshing:
            self._pro_refreshing = True
            try:
                threading.Thread(target=self._refresh_pro_access, daemon=True).start()
            except Exception:  # noqa: BLE001 -- the gate must not break the listener
                self._pro_refreshing = False
                logger.exception("Could not start the licence refresh")
        return self._pro_access is not False

    def _refresh_pro_access(self) -> bool:
        """Read the licence (disk work) and cache the answer. Fails closed."""
        try:
            ok = bool(has_pro_access())
        except Exception:  # noqa: BLE001 -- an unreadable licence is no licence
            logger.exception("Licence check failed -- treating as no Pro access")
            ok = False
        finally:
            self._pro_refreshing = False
        self._pro_access = ok
        self._pro_checked_at = time.monotonic()
        return ok

    _MODIFIER_RELEASE_TIMEOUT_S = 3.0

    def _wait_for_modifiers_released(self) -> bool:
        """Wait until no Shift/Ctrl/Alt/Win is physically held. False on timeout.

        The release that ends a voice edit is the FIRST key let go, so Alt and
        Shift may still be down; a synthetic Ctrl+C or Ctrl+V sent then reaches
        the app with them added. Physical state comes from the OS where known,
        else from the keys this module has seen pressed.
        """
        mods = (kb.Key.ctrl_l, kb.Key.alt_l, kb.Key.shift_l)
        deadline = time.monotonic() + self._MODIFIER_RELEASE_TIMEOUT_S
        while True:
            held = modifiers_held()
            if held is None:
                held = any(k in self._pressed_keys for k in mods)
            if not held:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    @staticmethod
    def _pasted(result: Any) -> bool:
        """Whether paste_text really pasted: it returns (0.0, "") when it skipped."""
        try:
            return bool(result[0])
        except (TypeError, IndexError, KeyError):
            return False

    def _start_recording(self, mode: str) -> None:
        """Open the recorder for a dictation or a brief. Runs on the listener thread."""
        self._recording = True
        self._recorder_busy = True
        self._record_mode = mode
        if mode == "brief":
            self._briefing = True
        if mode == "edit":
            self._editing = True
        app_name, window_title = self._get_foreground_info()
        try:
            self._recorder.start()
        except Exception:
            # Roll back every flag so a start() failure (e.g. audio
            # device disconnected) doesn't permanently lock out future
            # dictation attempts.
            self._recording = False
            self._recorder_busy = False
            self._briefing = False
            self._editing = False
            self._terminal_capture = None
            self._record_mode = "dictation"
            logger.exception("Recorder.start() failed — aborting recording")
            return
        if self._overlay:
            self._overlay.show_recording()
        if mode == "dictation":
            stale, self._stream = self._stream, None
            if stale is not None:
                stale.abort()
            self._stream = self._open_stream(app_name, window_title)
        self._emit(ContextEvent(
            modality=Modality.VOICE,
            event_type=EventType.SPEECH_START,
            app_name=app_name,
            window_title=window_title,
        ))
        logger.info("Recording...")

    def _open_stream(self, app_name: str, window_title: str) -> StreamingSession | None:
        """Start transcribing this dictation while it is recorded, if streaming is on.

        Runs on the listener thread, so it only reads config and starts two
        threads; the prompt, model and VAD load on those threads. Any failure
        here leaves the dictation on the whole-clip path.
        """
        try:
            cfg = get_voice_config()
            # .get: the key is always present in a real config (a test pins
            # that); test doubles that predate streaming leave it off.
            if not cfg.get("streaming", False):
                return None
            if getattr(self._transcriber, "supports_streaming", False) is not True:
                return None
            cleaner = None
            if cfg.get("always_use_llm"):
                # Only sentences the rules flag reach the model, and only
                # while the key is held (see routed_cleanup).
                cleaner = RoutedSentenceCleaner(
                    api_key_fn=get_api_key,
                    backend_fn=lambda: get_voice_config()["llm_backend"],
                )
            on_preview = None
            if cfg.get("live_preview") and self._overlay is not None:
                on_preview = self._overlay.show_preview
            session = StreamingSession(
                self._recorder.frames_since,
                self._transcriber.transcribe_samples,
                prompt_fn=self._build_whisper_prompt,
                prepare=apply_punctuation,
                cleaner=cleaner,
                display=lambda s: apply_vocabulary(clean_basic(s, strip_lead=False)),
                on_preview=on_preview,
            )
            session.start()
            return session
        except Exception:
            logger.exception("Could not start streaming; this dictation will be transcribed whole")
            return None

    def _on_release(self, key: kb.Key | kb.KeyCode | None) -> None:
        try:
            self._on_release_inner(key)
        except Exception:
            logger.exception("Error in voice _on_release handler (swallowed to keep listener alive)")

    def _on_release_inner(self, key: kb.Key | kb.KeyCode | None) -> None:
        self._pressed_keys.discard(key)
        if key in (kb.Key.ctrl_l, kb.Key.ctrl_r):
            self._pressed_keys.discard(kb.Key.ctrl_l)
        if key in (kb.Key.shift_l, kb.Key.shift_r):
            self._pressed_keys.discard(kb.Key.shift_l)
        if key in (kb.Key.alt_l, kb.Key.alt_r):
            self._pressed_keys.discard(kb.Key.alt_l)

        if self._fixing and not (self._fix_hotkey_keys and self._fix_hotkey_keys.issubset(self._pressed_keys)):
            self._fixing = False

        active_keys = {
            "brief": self._brief_hotkey_keys,
            "edit": self._edit_hotkey_keys,
        }.get(self._record_mode, self._hotkey_keys)
        if self._recording and not active_keys.issubset(self._pressed_keys):
            # A duplicate delivery of the SAME physical key-up (a documented
            # Windows/pynput low-level-hook quirk) is naturally absorbed by
            # this `if self._recording` check alone: pynput serializes calls
            # to a single Listener's callback on one thread, so the first
            # delivery already sets self._recording = False (below) and
            # returns before a second delivery of the same event can be
            # processed -- the second call finds self._recording False and
            # the whole block is skipped.
            #
            # A wall-clock debounce used to sit here instead ("ignore a
            # second release within 1s"). It was WRONG: it also fires on a
            # genuine new press+release inside that 1s window -- David's
            # normal rapid burst-dictation pattern -- and since only this
            # block spawns the background thread that clears
            # self._recorder_busy (see _stop_and_transcribe), a debounced
            # release permanently stranded the recorder's stream open and
            # locked out every future hotkey press until the daemon was
            # restarted. Removed rather than patched: the state this block
            # already tracks (_recording during the key-hold, _recorder_busy
            # during stream teardown) is a precise signal: a 1-second wall
            # clock was an imprecise proxy for it.
            self._recording = False
            # The moment the user starts waiting: release-to-paste is measured
            # from here on every dictation (cp-voice-cleanup-latency).
            released_at = time.time()
            # Stop new preview passes and model cleanups now, not after the
            # overlay and window calls below (release() only sets an event).
            if self._stream is not None:
                self._stream.release()
            # Nothing between here and the thread spawn below may raise past
            # it: the spawned thread is what releases _recorder_busy and
            # _briefing, so an exception here (an overlay call failing, say)
            # would refuse every hotkey until the daemon restarted.
            app_name, window_title = "", ""
            try:
                if self._overlay:
                    self._overlay.show_transcribing()
                app_name, window_title = self._get_foreground_info()
                self._emit(ContextEvent(
                    modality=Modality.VOICE,
                    event_type=EventType.SPEECH_END,
                    app_name=app_name,
                    window_title=window_title,
                ))
            except Exception:
                logger.exception("Release bookkeeping failed — still stopping the recorder")

            # Stop recording and transcribe in a background thread.
            # The thread adds a brief tail delay before stopping the
            # stream so trailing speech is captured — this MUST NOT
            # happen on the pynput listener thread or it blocks key
            # event processing and causes runaway recording loops.
            mode = self._record_mode
            try:
                threading.Thread(
                    target=self._stop_and_transcribe,
                    args=(app_name, window_title, mode),
                    kwargs={"released_at": released_at},
                    daemon=True,
                ).start()
            except Exception:
                # _stop_and_transcribe is the only thing that clears
                # _recorder_busy (and _briefing) and closes the stream. If
                # the thread itself never started, do it directly here so a
                # failure to spawn can't strand the recorder open and
                # lock out every future hotkey press.
                logger.exception(
                    "Failed to spawn stop/transcribe thread — closing "
                    "recorder directly"
                )
                self._recorder_busy = False
                self._briefing = False
                self._terminal_capture = None
                self._editing = False
                stale, self._stream = self._stream, None
                if stale is not None:
                    stale.abort()
                try:
                    self._recorder.stop()
                except Exception:
                    logger.exception(
                        "Recorder.stop() also failed during thread-spawn "
                        "failure recovery"
                    )

    # ── Transcription Pipeline ───────────────────────────────────────

    _TAIL_BUFFER_MS = 700  # minimum tail before silence detection kicks in

    def _stop_and_transcribe(
        self, app_name: str, window_title: str, mode: str = "dictation",
        released_at: float | None = None,
    ) -> None:
        """Stop recorder with energy-based tail extension.

        Called in a background thread so the tail delay doesn't block
        the pynput listener.  Records until silence is detected (up to
        2s) so trailing words are never cut off.

        For a brief, this is also the ONE place _briefing is released once the
        recording has started: every path below -- no audio, empty text, the
        brief pasted, any exception -- passes through the finally.
        """
        try:
            self._stop_and_transcribe_inner(app_name, window_title, mode, released_at)
        finally:
            if mode == "brief":
                self._briefing = False
            if mode == "edit":
                # Capture first: once _editing is False a new press may set a
                # fresh capture, which must not be cleared here.
                self._terminal_capture = None
                self._editing = False

    def _stop_and_transcribe_inner(
        self, app_name: str, window_title: str, mode: str,
        released_at: float | None = None,
    ) -> None:
        stream, self._stream = (self._stream, None) if mode == "dictation" else (None, self._stream)
        if stream is None and self._stream is not None:
            # A dictation turned into a brief or edit mid-hold: its session
            # stays for the next press to abort, but starts nothing new.
            self._stream.release()
        try:
            try:
                if stream is not None:
                    # Nothing new that the paste could wait on starts after
                    # the key comes up: no preview pass, no model call.
                    stream.release()
                if stream is not None and not stream.failed:
                    # The VAD already knows when speech ended, including a
                    # pause that began before the key came up.
                    wav_bytes = self._recorder.stop_when(
                        stream.speech_ended, max_tail_s=_STREAM_MAX_TAIL_S,
                    )
                else:
                    # Brief minimum delay, then let silence detection decide when to stop
                    if self._TAIL_BUFFER_MS > 0:
                        time.sleep(self._TAIL_BUFFER_MS / 1000)
                    wav_bytes = self._recorder.stop_after_silence()
            finally:
                # The recorder's stream is now closed (or was never opened).
                # This MUST be released here -- not on key release -- or a
                # hotkey re-press during the tail-buffer sleep / silence
                # wait above would pass _on_press_inner's not-busy guard
                # while this stream is still open, opening a second
                # overlapping PortAudio stream (see Recorder.start()'s
                # docstring for the crash this caused).
                self._recorder_busy = False

            if not wav_bytes:
                logger.warning("No audio captured")
                if stream is not None:
                    stream.abort()
                if self._overlay:
                    self._overlay.hide()
                return

            if mode == "brief":
                self._transcribe_and_brief(wav_bytes, app_name, window_title)
            elif mode == "edit":
                self._transcribe_and_edit(wav_bytes, app_name, window_title)
            else:
                # _transcribe_and_paste owns the session from here.
                handed, stream = stream, None
                self._transcribe_and_paste(wav_bytes, app_name, window_title, stream=handed,
                                           released_at=released_at)
        except Exception:
            if stream is not None:
                stream.abort()
            logger.exception("stop_and_transcribe failed")
            if self._overlay:
                self._overlay.hide()
            self._recorder_busy = False  # defensive — should already be cleared above

    def _finish_stream(self, stream: StreamingSession, wav_bytes: bytes) -> StreamResult | None:
        """The streamed transcript, or None to transcribe the whole clip instead."""
        try:
            return stream.finish(wav_bytes)
        except StreamingFailed:
            logger.warning("Streaming failed; transcribing the whole clip", exc_info=True)
        except Exception:
            logger.exception("Streaming finish crashed; transcribing the whole clip")
        return None

    def _streamed_cleanup(
        self, result: StreamResult, raw_text: str, app_name: str, window_title: str,
    ) -> CleanupOutcome:
        """Cleanup for a streamed dictation. Never waits on the model.

        With the model cleanup on, each sentence the cleaner finished during
        recording uses its cleaned text and every other sentence its
        rule-cleaned text. With it off this is the same rule pass as the
        whole-clip path.
        """
        if not get_voice_config()["always_use_llm"]:
            return self._cleanup(raw_text, app_name, window_title)
        sentences = split_sentences(raw_text)
        text, used = assemble(sentences, result.cleaned,
                              lambda s: clean_basic(s, strip_lead=False))
        text = strip_leading_filler(text)
        all_clean = bool(sentences) and used == len(sentences)
        return CleanupOutcome(
            text=text, llm_ok=all_clean,
            reason="" if all_clean else (
                f"{used} of {len(sentences)} sentence(s) cleaned before release; "
                "the rest pasted rule-cleaned"
            ),
        )

    def _transcribe_and_paste(
        self, wav_bytes: bytes, app_name: str, window_title: str,
        stream: StreamingSession | None = None,
        released_at: float | None = None,
    ) -> None:
        """Run full pipeline: transcribe → cleanup → vocabulary → paste → emit.

        With a streaming *stream*, most of the transcript already exists and
        only the part after the last pause is transcribed here.
        """
        try:
            # Guard: skip if this exact audio was already transcribed (duplicate
            # thread spawn from keyboard hook re-delivery on Windows).
            audio_hash = hashlib.sha256(wav_bytes).hexdigest()[:16]
            if audio_hash == getattr(self, "_last_audio_hash", None):
                logger.warning(
                    "Duplicate audio hash %s — skipping transcription", audio_hash
                )
                if stream is not None:
                    stream.abort()
                return
            self._last_audio_hash = audio_hash
            keep_sample(wav_bytes, int(get_voice_config().get("keep_audio", 0) or 0), AUDIO_SAMPLES_DIR)

            streamed = self._finish_stream(stream, wav_bytes) if stream is not None else None
            if streamed is not None:
                raw_text = streamed.raw_text
            else:
                # Whisper initial_prompt from screen OCR hot-words
                raw_text = self._transcriber.transcribe(
                    wav_bytes, initial_prompt=self._build_whisper_prompt(),
                )
            if not raw_text or len(raw_text.strip()) < 2:
                logger.warning("Empty or too-short transcription — skipping")
                if self._overlay:
                    self._overlay.hide()
                return

            raw_text = apply_punctuation(raw_text)
            if streamed is not None:
                cleanup = self._streamed_cleanup(streamed, raw_text, app_name, window_title)
            else:
                cleanup = self._cleanup(raw_text, app_name, window_title)
            text = apply_vocabulary(cleanup.text)

            if not text:
                logger.warning("Empty transcription — silence?")
                if self._overlay:
                    self._overlay.hide()
                return

            self._last_wav_bytes = wav_bytes

            # Emit the TRANSCRIPTION event BEFORE pasting. paste_text() fires a
            # synthetic Ctrl+V that triggers the Touch CorrectionDetector, which
            # queries activity.db for this event ~0.1s later. Emitting after
            # paste_text() returns (~0.5s later) means the detector always
            # queries before the row exists, so no correction is ever matched.
            # Hashed on the REDACTED rendering. This used to hash the raw text
            # to keep the correlation working, which made the stored digest a
            # preimage oracle: a dictated SSN has a search space of 10^9 and
            # redact_payload leaves a digest alone because it is not a text
            # field, so a 64-bit prefix inverted in seconds (review S-3).
            # Touch's CorrectionDetector now derives its digest the same way
            # through the same helper, so the correlation is unchanged -- and
            # it is unchanged for secret-bearing dictations specifically, which
            # is where hashing the raw text would have been "needed".
            paste_hash = redacted_text_digest(text)
            self._emit(ContextEvent(
                modality=Modality.VOICE,
                event_type=EventType.TRANSCRIPTION,
                app_name=app_name,
                window_title=window_title,
                # Redacted on the way into the event, never on the way into the
                # paste: what the user dictated still reaches their cursor
                # verbatim. Only the stored copy is scrubbed, and it is scrubbed
                # before the EventBus rather than at each of the four readers
                # (voice MCP, session learner, probe consolidator, knowledge
                # bridge) that would otherwise each have to remember.
                payload=redact_payload({
                    "transcript": text,
                    "raw_transcript": raw_text,
                    "confidence": 0.85,  # TODO: get from Whisper segments
                    "language": "en",
                    "duration_seconds": len(wav_bytes) / (16000 * 2),
                    # True only when the model's text is what pasted.
                    "cleanup_applied": cleanup.llm_ok,
                    "paste_text_hash": paste_hash,
                    "paste_timestamp": time.time(),
                    "streamed_chunks": streamed.chunks if streamed is not None else 0,
                }),
            ))

            paste_result = paste_text(text, join_previous=True)
            pasted = self._pasted(paste_result)
            # "Ready" would overwrite the drop message _on_paste_dropped just
            # put on the overlay, and would be a lie: nothing was pasted. The
            # paster also skips (returns 0.0) a duplicate or too-quick paste.
            if self._overlay and self._last_dropped_hash != paste_hash:
                if pasted:
                    self._overlay.show_ready()
                else:
                    self._overlay.show_notice("Not pasted")
            # Lengths, not content: this lands in a rotating log file on disk.
            # The real wait, key-up to the paste keystroke. The TRANSCRIPTION
            # event above is emitted before the paste on purpose, so this one
            # lives in the log (cp-voice-cleanup-latency).
            waited = ""
            if pasted and released_at is not None:
                waited = f", release to paste {paste_result[0] - released_at:.2f} s"
            logger.info("Dictated %d chars (%d raw)%s", len(text), len(raw_text), waited)

            # Schedule background screen correction harvesting.
            # Wait a few seconds for Claude to respond, then check if
            # screen OCR contains corrected versions of what was dictated.
            def _delayed_harvest(rt: str = raw_text) -> None:
                time.sleep(8)
                self._harvest_screen_corrections(rt)

            threading.Thread(target=_delayed_harvest, daemon=True).start()
        except Exception:
            self._error = "Transcription failed"
            logger.exception("Transcription failed")
            if self._overlay:
                self._overlay.hide()

    def _transcribe_and_brief(
        self, wav_bytes: bytes, app_name: str, window_title: str
    ) -> None:
        """Brief mode: transcribe, store the dictation, turn it into a brief, paste.

        The dictation is stored in the event store BEFORE the model call, so a
        timeout, crash or kill during the 11-16 s call cannot lose what was
        said. The stored event carries no paste hash: what gets pasted is
        model-written, and the Touch correction detector must not learn
        vocabulary from it. _last_wav_bytes is left alone, so Fix-last still
        re-does the last ordinary dictation rather than overwriting a brief --
        except when transcription itself fails, when the audio is kept there
        because nothing else holds it.
        """
        try:
            raw_text = self._transcriber.transcribe(
                wav_bytes, initial_prompt=self._build_whisper_prompt(),
            )
        except Exception:
            # Nothing was stored yet, so keep the audio where Fix-last can
            # retry it; otherwise what was said exists nowhere.
            self._last_wav_bytes = wav_bytes
            raise
        if not raw_text or len(raw_text.strip()) < 2:
            logger.warning("Brief: empty or too-short transcription — skipping")
            if self._overlay:
                self._overlay.hide()
            return
        raw_text = apply_punctuation(raw_text)
        text = apply_vocabulary(clean(raw_text, use_llm=False))
        if not text:
            if self._overlay:
                self._overlay.hide()
            return

        cfg = get_voice_config()
        template = cfg["brief_template"]
        self._emit(ContextEvent(
            modality=Modality.VOICE,
            event_type=EventType.TRANSCRIPTION,
            app_name=app_name,
            window_title=window_title,
            payload=redact_payload({
                "transcript": text,
                "raw_transcript": raw_text,
                "confidence": 0.85,
                "language": "en",
                "duration_seconds": len(wav_bytes) / (16000 * 2),
                "cleanup_applied": False,
                "brief_template": template,
            }),
        ))

        if self._overlay and template != "verbatim":
            self._overlay.show_briefing()
        try:
            outcome = make_brief(
                text, template,
                backend=cfg["llm_backend"], model="haiku", timeout=30.0,
                api_key=get_api_key(),
            )
        except Exception as exc:
            # make_brief is written never to raise; if it does, that is a bug,
            # and the user still gets what they said.
            logger.exception("Brief crashed — pasting the dictation")
            outcome = BriefOutcome(text=text, template=template, llm_ok=False,
                                   reason=f"brief crashed: {type(exc).__name__}")
        self._last_brief = {
            "template": outcome.template,
            "llm_ok": outcome.llm_ok,
            "not_ready": outcome.not_ready,
            "reason": outcome.reason,
            "timestamp": time.time(),
        }
        # Lengths and flags, not content: this lands in a rotating log file.
        logger.info(
            "Brief: template=%s llm_ok=%s not_ready=%s reason=%s chars=%d->%d",
            outcome.template, outcome.llm_ok, outcome.not_ready, outcome.reason or "-",
            len(text), len(outcome.text),
        )
        pasted = self._pasted(paste_text(outcome.text))
        if self._overlay:
            if pasted:
                self._overlay.show_ready()
            else:
                self._overlay.show_notice("Not pasted")

    def _transcribe_and_edit(
        self, wav_bytes: bytes, app_name: str, window_title: str
    ) -> None:
        """Voice edit: transcribe the instruction, copy the selection, paste the rewrite.

        Pastes ONLY when the model's rewrite came back; every other path leaves
        the selection untouched and says why on the overlay. The stored event
        carries the instruction and lengths, never the selected text, and no
        paste hash: the pasted text is model-written, so the Touch correction
        detector must not learn vocabulary from it.

        In a terminal the selection was read at the press (_TerminalCapture) and
        the rewrite is typed at the cursor instead of over the selection. Either
        way the user's clipboard text is put back afterwards.
        """
        capture, self._terminal_capture = self._terminal_capture, None

        if VOICE_EDIT_NEEDS_PRO and not self._refresh_pro_access():
            # The authoritative check, off the listener thread: the press only
            # read a cache, and a licence can lapse between press and release.
            self._edit_give_up("no Pro licence", "Voice edit needs Pro")
            return
        raw = self._transcriber.transcribe(wav_bytes, initial_prompt=self._build_whisper_prompt())
        instruction = clean_dictation(apply_punctuation(raw or ""), use_llm=False).text
        if len(instruction.strip()) < 2:
            self._edit_give_up("empty instruction", "No instruction heard")
            return
        if not self._wait_for_modifiers_released():
            self._edit_give_up("hotkey keys still held; nothing copied",
                               "Release the keys, then try again")
            return
        # "saved" is what goes back on the clipboard; "ours" is the text this
        # edit itself puts there, which restore may overwrite.
        clip: dict[str, Any] = {"saved": read_clipboard_text(), "ours": ()}
        try:
            if capture is not None:
                self._edit_in_terminal(capture, instruction, raw, wav_bytes,
                                       app_name, window_title, clip)
            else:
                self._edit_selection(instruction, raw, wav_bytes, app_name, window_title, clip)
        finally:
            restore_clipboard_text(clip["saved"], clip["ours"])

    @staticmethod
    def _adopt_newer_clipboard(clip: dict[str, Any]) -> None:
        """Before the paste steps empty the clipboard, keep a copy the user made meanwhile.

        The model call takes seconds. Anything on the clipboard now was put
        there by the user (the copy step leaves it empty), so it, not the
        older snapshot, is what restore puts back.
        """
        current = read_clipboard_text()
        if current:
            clip["saved"] = current

    def _edit_give_up(self, reason: str, notice: str) -> None:
        self._last_edit = {"ok": False, "reason": reason, "timestamp": time.time()}
        logger.info("Voice edit not applied: %s", reason)
        if self._overlay:
            self._overlay.show_notice(notice)

    def _run_edit_model(
        self, instruction: str, raw: str, selection: str, wav_bytes: bytes,
        app_name: str, window_title: str, *, terminal: bool,
    ) -> EditOutcome | None:
        """Send the selection to the model and record the event. None = gave up."""
        cfg = get_voice_config()
        api_key = get_api_key()
        if resolve_backend(cfg["llm_backend"], api_key) is None:
            self._edit_give_up("no Claude Code CLI and no API key",
                               "Edit needs Claude Code or a key")
            return None
        if self._overlay:
            self._overlay.show_editing()
        try:
            outcome = make_edit(instruction, selection, backend=cfg["llm_backend"],
                                api_key=api_key)
        except Exception as exc:
            logger.exception("Voice edit crashed -- selection left as it was")
            outcome = EditOutcome(text="", ok=False, reason=f"edit crashed: {type(exc).__name__}")

        payload = {
            "transcript": instruction,
            "raw_transcript": raw,
            "confidence": 0.85,
            "language": "en",
            "duration_seconds": len(wav_bytes) / (16000 * 2),
            "cleanup_applied": False,
            "voice_edit": True,
            "edit_ok": outcome.ok,
            "selection_chars": len(selection),
            "result_chars": len(outcome.text),
        }
        if terminal:
            payload["terminal"] = True
        self._emit(ContextEvent(
            modality=Modality.VOICE,
            event_type=EventType.TRANSCRIPTION,
            app_name=app_name,
            window_title=window_title,
            payload=redact_payload(payload),
        ))
        if not outcome.ok:
            self._edit_give_up(outcome.reason, "Edit failed - text unchanged")
            return None
        return outcome

    def _edit_selection(
        self, instruction: str, raw: str, wav_bytes: bytes, app_name: str, window_title: str,
        clip: dict[str, Any],
    ) -> None:
        """Copy the selection, rewrite it, paste the rewrite over it."""
        give_up = self._edit_give_up
        if focused_is_terminal():
            # Focus moved to a terminal after a press elsewhere, so nothing was
            # captured. No copy keys are sent: in a terminal without a
            # selection, Ctrl+C interrupts the program.
            give_up("focused window is a terminal; nothing copied", _TERMINAL_NOTICE)
            return
        window = foreground_window_id()
        selection = copy_selection()
        if not selection.strip():
            give_up("no text selected", "Select text first")
            return
        if is_empty_selection_line_copy(selection, app_name):
            # The editor copied the line the caret is on, not a selection; pasting
            # a rewrite would insert a second copy of that line at the caret.
            give_up("editor copied the current line; nothing selected", "Select text first")
            return

        outcome = self._run_edit_model(instruction, raw, selection, wav_bytes,
                                       app_name, window_title, terminal=False)
        if outcome is None:
            return
        # The model call takes seconds. Replace only what was copied, where it
        # was copied: the same window, the same selection still selected.
        if not self._wait_for_modifiers_released():
            give_up("keys held at paste time; not pasted", "Edit not pasted - text unchanged")
            return
        if foreground_window_id() != window:
            give_up("focused window changed; not pasted", "Edit not pasted - window changed")
            return
        self._adopt_newer_clipboard(clip)
        if copy_selection() != selection:
            give_up("selection changed; not pasted", "Edit not pasted - selection changed")
            return
        clip["ours"] = (outcome.text, outcome.text.strip())
        if not self._pasted(paste_text(outcome.text)):
            give_up("paste skipped by the paster", "Edit not pasted - text unchanged")
            return
        self._last_edit = {"ok": True, "reason": "", "backend": outcome.backend,
                           "timestamp": time.time()}
        if self._overlay:
            self._overlay.show_ready()

    def _edit_in_terminal(
        self, capture: _TerminalCapture, instruction: str, raw: str, wav_bytes: bytes,
        app_name: str, window_title: str, clip: dict[str, Any],
    ) -> None:
        """Rewrite the selection captured at the press and type it at the terminal's cursor.

        Never sends Enter. Line breaks are removed (trailing ones dropped,
        inner ones joined with spaces) and control characters stripped, so a
        shell receives one unsubmitted command line.
        """
        give_up = self._edit_give_up
        selection = capture.result()
        if not selection.strip():
            give_up("no terminal selection captured", _TERMINAL_NO_SELECTION)
            return
        outcome = self._run_edit_model(instruction, raw, selection, wav_bytes,
                                       app_name, window_title, terminal=True)
        if outcome is None:
            return
        text = terminal_safe_text(outcome.text)
        if not text.strip():
            give_up("edit came back empty", "Edit failed - text unchanged")
            return
        if not self._wait_for_modifiers_released():
            give_up("keys held at paste time; not pasted", "Edit not pasted - text unchanged")
            return
        if foreground_window_id() != capture.window or not focused_is_terminal():
            give_up("focused window changed; not pasted", "Edit not pasted - window changed")
            return
        self._adopt_newer_clipboard(clip)
        clip["ours"] = (text, text.strip())
        if not self._pasted(paste_text(text)):
            give_up("paste skipped by the paster", "Edit not pasted - text unchanged")
            return
        self._last_edit = {"ok": True, "reason": "", "backend": outcome.backend,
                           "terminal": True, "timestamp": time.time()}
        if self._overlay:
            self._overlay.show_notice(_TERMINAL_TYPED)

    def _build_whisper_prompt(self) -> str:
        """Whisper initial_prompt from screen OCR hot-words; empty on any failure."""
        try:
            from contextpulse_voice.context_vocab import get_known_proper_nouns
            from contextpulse_voice.hot_words import (
                build_whisper_prompt,
                extract_hot_words,
            )
            return build_whisper_prompt(extract_hot_words(), get_known_proper_nouns())
        except Exception:
            logger.debug("Hot-word extraction failed (non-fatal)", exc_info=True)
            return ""

    def _fix_last(self) -> None:
        """Re-transcribe last audio with higher quality and LLM cleanup."""
        if self._last_wav_bytes is None:
            logger.warning("Fix-last: no previous dictation to fix")
            return

        try:
            logger.info("Fix-last: re-transcribing with beam_size=10 + LLM cleanup")
            import pyautogui as pag

            # Build Whisper initial_prompt from screen OCR hot-words
            whisper_prompt = ""
            try:
                from contextpulse_voice.context_vocab import get_known_proper_nouns
                from contextpulse_voice.hot_words import (
                    build_whisper_prompt,
                    extract_hot_words,
                )
                hot_words = extract_hot_words()
                whisper_prompt = build_whisper_prompt(
                    hot_words, get_known_proper_nouns(),
                )
            except Exception:
                logger.debug("Hot-word extraction failed in fix-last (non-fatal)", exc_info=True)

            raw_text = self._transcriber.transcribe(
                self._last_wav_bytes, beam_size=10, initial_prompt=whisper_prompt,
            )
            raw_text = apply_punctuation(raw_text)
            app_name_fl, window_title_fl = self._get_foreground_info()
            # Fix-last always asks for the polish, whatever the setting.
            cleanup = self._cleanup(raw_text, app_name_fl, window_title_fl, force_llm=True)
            text = apply_vocabulary(cleanup.text)

            if text:
                # Emit the TRANSCRIPTION event BEFORE pasting — paste_text()
                # fires a synthetic Ctrl+V that the Touch CorrectionDetector
                # picks up ~0.1s later and immediately queries activity.db for
                # this event. Emitting after paste_text() returns means the row
                # never exists at query time, so no correction is matched.
                # Over the redacted rendering, same as the main path above.
                paste_hash = redacted_text_digest(text)
                app_name, window_title = self._get_foreground_info()
                self._emit(ContextEvent(
                    modality=Modality.VOICE,
                    event_type=EventType.TRANSCRIPTION,
                    app_name=app_name,
                    window_title=window_title,
                    payload=redact_payload({
                        "transcript": text,
                        "raw_transcript": raw_text,
                        "confidence": 0.95,
                        "language": "en",
                        "duration_seconds": len(self._last_wav_bytes) / (16000 * 2),
                        "cleanup_applied": cleanup.llm_ok,
                        "paste_text_hash": paste_hash,
                        "paste_timestamp": time.time(),
                        "fix_last": True,
                    }),
                ))

                time.sleep(0.15)
                pag.hotkey("ctrl", "a")
                time.sleep(0.05)
                paste_text(text)
                logger.info("Fix-last replaced %d chars", len(text))
        except Exception:
            self._error = "Fix-last failed"
            logger.exception("Fix-last failed")

    def _cleanup(
        self, raw_text: str, app_name: str, window_title: str, *, force_llm: bool = False
    ) -> CleanupOutcome:
        """Rule-based cleanup, then the model polish when it is on and a route exists.

        AI cleanup is on by default. It runs through the signed-in Claude Code
        CLI when installed, so it needs no API key; with no CLI it uses the
        API key; with neither it does not run and the rule-based text pastes.
        The setting is read on every dictation, so the Settings checkbox takes
        effect without a restart.

        Never raises: whatever fails in here, the dictation still pastes, as
        rule-based text (or the raw transcript if even that fails).
        """
        try:
            return self._cleanup_inner(raw_text, app_name, window_title, force_llm=force_llm)
        except Exception as exc:  # noqa: BLE001 -- losing the dictation is the worse failure
            logger.exception("Cleanup crashed -- pasting the rule-based text")
            try:
                text = clean(raw_text) or raw_text
            except Exception:  # noqa: BLE001
                logger.exception("Rule-based cleanup crashed too -- pasting the raw transcript")
                text = raw_text
            return CleanupOutcome(text=text, llm_ok=False,
                                  reason=f"cleanup crashed: {type(exc).__name__}")

    def _cleanup_inner(
        self, raw_text: str, app_name: str, window_title: str, *, force_llm: bool = False
    ) -> CleanupOutcome:
        cfg = get_voice_config()
        wanted = force_llm or bool(cfg["always_use_llm"])
        if not wanted:
            return clean_dictation(raw_text, use_llm=False)
        api_key = get_api_key()
        if resolve_backend(cfg["llm_backend"], api_key) is None:
            return CleanupOutcome(text=clean(raw_text), llm_ok=False,
                                  reason="no Claude Code CLI and no API key")
        if self._overlay:
            self._overlay.show_cleaning()
        profile_context = self._build_profile_context(app_name, window_title)
        return clean_dictation(raw_text, use_llm=True, profile_context=profile_context,
                               backend=cfg["llm_backend"], api_key=api_key)

    # ── Context-aware helpers ────────────────────────────────────────

    def _build_profile_context(
        self, app_name: str = "", window_title: str = ""
    ) -> str:
        """Build a context string for LLM cleanup from screen context.

        Uses recent window titles from Sight events (last 60s) to identify
        what the user was working on. The active window during dictation
        is usually 'Claude', so recent windows are more informative.
        """
        parts: list[str] = []

        # Gather recent window titles from Sight events
        try:
            import sqlite3

            from contextpulse_core.config import ACTIVITY_DB_PATH

            if ACTIVITY_DB_PATH.exists():
                conn = sqlite3.connect(str(ACTIVITY_DB_PATH), timeout=1)
                conn.row_factory = sqlite3.Row
                cutoff = time.time() - 120  # last 2 minutes
                rows = conn.execute(
                    "SELECT DISTINCT window_title FROM events "
                    "WHERE modality = 'sight' AND window_title != '' "
                    "AND timestamp > ? ORDER BY timestamp DESC LIMIT 10",
                    (cutoff,),
                ).fetchall()
                conn.close()

                titles = [r["window_title"] for r in rows if r["window_title"]]
                # Filter out generic titles
                titles = [
                    t for t in titles
                    if t not in ("Claude", "Search", "")
                    and len(t) > 3
                ]
                if titles:
                    parts.append("Recent windows: " + ", ".join(titles[:5]))
        except Exception:
            pass

        # Add known proper nouns from context vocabulary
        try:
            from contextpulse_voice.context_vocab import get_known_proper_nouns
            nouns = get_known_proper_nouns()
            if nouns:
                parts.append("Known terms: " + ", ".join(nouns[:15]))
        except Exception:
            pass

        context = ". ".join(parts)
        # Truncate to keep the LLM prompt manageable
        return context[:300] if context else ""

    def _harvest_screen_corrections(self, raw_text: str) -> None:
        """Background: check screen OCR for corrected versions of dictated terms.

        When the user dictates into Claude Code, Claude's responses often
        contain properly-capitalized versions of what was said (e.g., Claude
        writes "ContextPulse" when the user said "context pulse"). This method
        harvests those corrections from screen OCR events.

        Runs in a background thread after a short delay to allow Claude
        to respond and Sight to capture the screen.
        """
        try:
            import json as _json
            import re as _re
            import sqlite3

            from contextpulse_core.config import ACTIVITY_DB_PATH
            from contextpulse_touch.correction_detector import VocabularyBridge

            if not ACTIVITY_DB_PATH.exists():
                return

            conn = sqlite3.connect(str(ACTIVITY_DB_PATH), timeout=2)
            conn.row_factory = sqlite3.Row
            cutoff = time.time() - 180  # last 3 minutes
            rows = conn.execute(
                "SELECT payload FROM events "
                "WHERE modality = 'sight' AND event_type = 'ocr_result' "
                "AND timestamp > ? ORDER BY timestamp DESC LIMIT 5",
                (cutoff,),
            ).fetchall()
            conn.close()

            if not rows:
                return

            # Combine OCR text from recent screens
            ocr_text = ""
            for r in rows:
                payload = _json.loads(r["payload"])
                confidence = payload.get("ocr_confidence", 0)
                if confidence >= 0.75:
                    ocr_text += " " + payload.get("ocr_text", "")

            if len(ocr_text) < 20:
                return

            # Find CamelCase words in OCR text
            camel_words = set(_re.findall(r"\b([A-Z][a-z]+(?:[A-Z][a-z]+)+)\b", ocr_text))
            if not camel_words:
                return

            bridge = VocabularyBridge()
            raw_lower = raw_text.lower()

            for word in camel_words:
                # Split CamelCase into space-separated phrase
                phrase = _re.sub(r"([a-z])([A-Z])", r"\1 \2", word)
                phrase = _re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", phrase)
                phrase_lower = phrase.lower()

                # Check if the raw dictation contains this phrase
                if phrase_lower in raw_lower and len(phrase_lower) >= 6:
                    added = bridge.add_correction(phrase_lower, word)
                    if added:
                        logger.info(
                            "Screen-learned correction: %r -> %r",
                            phrase_lower, word,
                        )
        except Exception:
            logger.debug("Screen correction harvesting failed", exc_info=True)
