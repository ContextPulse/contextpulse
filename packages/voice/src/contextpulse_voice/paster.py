# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""Text injection module — pastes transcribed text into the active window.

Clipboard paste automation.
"""

import hashlib
import logging
import re
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pyautogui
import pyperclip
from contextpulse_core.clipboard_lock import (
    CLIPBOARD_LOCK_TIMEOUT,
    breadcrumbs_enabled,
    clipboard_lock,
    write_breadcrumb,
)
from contextpulse_core.redact import redacted_text_digest

# Disable pyautogui's failsafe — it raises FailSafeException if mouse is at
# (0,0) during hotkey(), which can crash the dictation pipeline.
pyautogui.FAILSAFE = False

logger = logging.getLogger(__name__)

# Paste-path breadcrumbs default ON, one os.write() per phase — they are the
# crash forensics for cp-daemon-heap-corruption-after-paste, and a defect that
# fired twice in two weeks needs the instrument running continuously to catch a
# third. daemon_stderr.log.1 ends at "Pasted 100 characters" (12:32:14) and the
# watchdog records 0xC0000374 at 12:32:19 — a five-second hole covering the
# hotkey, a 0.5s sleep and the trailing pyperclip.copy(""). These turn that
# hole into a named phase.
#
# Per-phase has to be the DEFAULT, not a mode someone switches on after the
# fact. A __fastfail abort delivers no exception, runs no finally and leaves
# only bytes already handed to the OS (see clipboard_lock.write_breadcrumb), so
# a design that buffers the phase name in memory and emits one summary line at
# the END of the paste writes NOTHING for the paste that crashed — the only
# paste whose phase anyone wants. "The current one named by its absence" says
# no more than the watchdog's own 0xC0000374 already does.
#
# The volume argument that motivated buffering was real but aimed at the wrong
# thing: 8 lines per dictation is bounded by how often a human speaks, while
# daemon_stderr.log was unbounded because nothing rotated it by size. That is
# fixed where it lives, in scripts/daemon-watchdog.ps1.
#
# CONTEXTPULSE_PASTE_BREADCRUMBS=0 silences the paste trace. It is the ONLY
# switch this module reads: the clipboard reader's per-poll trace has its own,
# CONTEXTPULSE_CLIPBOARD_READ_BREADCRUMBS (platform/windows.py), and sharing
# one variable meant that turning on the paste trace while hunting a
# reproduction also turned on ~86k lines a day of 1 Hz read tracing, into the
# same file.
_BREADCRUMBS = breadcrumbs_enabled("CONTEXTPULSE_PASTE_BREADCRUMBS")


def _phase(name: str) -> None:
    """Mark the native call now in flight. One os.write syscall, immediately.

    Crash-survivable by construction: the bytes are with the OS before the
    call they describe is made.
    """
    if not _BREADCRUMBS:
        return
    write_breadcrumb(name)


def _flush_phases(outcome: str) -> None:
    """Close the paste out with its outcome.

    Kept alongside the per-phase lines rather than replaced by them: a paste
    DROPPED on a lock timeout enters no phase at all, so this is the only line
    that ever names it. One more line on a path that already writes eight.
    """
    if not _BREADCRUMBS:
        return
    write_breadcrumb(f"paste_done outcome={outcome}")

# Terminal emulators do NOT treat Ctrl+V as paste (there it is a literal /
# no-op); their paste chord is Ctrl+Shift+V. Dictating into a terminal — e.g. a
# Claude Code prompt — therefore silently drops the text unless we send the
# terminal chord. We detect the focused window by its Win32 class name.
_TERMINAL_WINDOW_CLASSES = frozenset({
    "ConsoleWindowClass",             # legacy conhost: cmd.exe, powershell.exe
    "CASCADIA_HOSTING_WINDOW_CLASS",  # Windows Terminal
    "PseudoConsoleWindow",            # ConPTY host
    "mintty",                         # Git Bash / MSYS2 (see note in paste_text)
    "org.wezfurlong.wezterm",         # WezTerm
    "Alacritty",                      # Alacritty
})


def _foreground_window_class() -> str | None:
    """Win32 class name of the focused window, or None (non-Windows / failure)."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, buf, 256)
        return buf.value or None
    except Exception:  # never let focus detection crash the paste path
        logger.debug("Foreground window class lookup failed", exc_info=True)
        return None


def foreground_window_id() -> int | None:
    """Handle of the focused window, or None (non-Windows / failure). Never raises."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        return int(ctypes.windll.user32.GetForegroundWindow()) or None
    except Exception:  # noqa: BLE001 -- focus lookup must never crash a caller
        logger.debug("Foreground window lookup failed", exc_info=True)
        return None


def focus_key() -> tuple[int, int] | None:
    """(foreground window, focused control) handles, or None. Never raises.

    The control tells two text boxes of one native window apart. A browser or
    Electron app has one control for all its fields, so there the window is
    all this can see.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _GuiThreadInfo(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("hwndActive", wintypes.HWND), ("hwndFocus", wintypes.HWND),
                        ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
                        ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND),
                        ("rcCaret", wintypes.RECT)]

        user32 = ctypes.windll.user32
        top = int(user32.GetForegroundWindow() or 0)
        if not top:
            return None
        info = _GuiThreadInfo(cbSize=ctypes.sizeof(_GuiThreadInfo))
        focus = int(info.hwndFocus or 0) if user32.GetGUIThreadInfo(0, ctypes.byref(info)) else 0
        return (top, focus)
    except Exception:  # noqa: BLE001 -- focus lookup must never crash a caller
        logger.debug("Focus lookup failed", exc_info=True)
        return None


# ── Joining consecutive dictations ─────────────────────────────────────
#
# Each dictation is pasted stripped, so two in a row ran together:
# "working.But", "passed.2,". The next one gets one leading space when it goes
# to the same window and control soon after the last, and nothing that moves
# the caret (Enter, Tab, arrows, Home/End) was pressed in between.

JOIN_WINDOW_S = 60.0
_NO_SPACE_BEFORE = frozenset(",.;:!?)]}%'\"")


@dataclass(frozen=True)
class _PasteEnd:
    focus: tuple[int, int]
    at: float
    last_char: str


_last_end: _PasteEnd | None = None


def needs_leading_space(prev: _PasteEnd | None, focus: tuple[int, int] | None,
                        now: float, text: str) -> bool:
    """Whether *text* continues the previous paste and so needs a space in front."""
    if prev is None or focus is None or not text or focus != prev.focus:
        return False
    if not 0 <= now - prev.at <= JOIN_WINDOW_S:
        return False
    if prev.last_char.isspace() or text[0].isspace() or text[0] in _NO_SPACE_BEFORE:
        return False
    return True


def note_caret_moved() -> None:
    """A key that moves the caret or ends the line was pressed: the next paste starts fresh."""
    global _last_end
    _last_end = None


# Virtual-key codes for Shift, Ctrl, Alt and both Windows keys.
_MODIFIER_VKS = (0x10, 0x11, 0x12, 0x5B, 0x5C)


def modifiers_held() -> bool | None:
    """True while a physical Shift, Ctrl, Alt or Win key is down; None if unknown.

    A synthetic Ctrl+C sent while the user still holds the voice-edit hotkey's
    Alt and Shift reaches the app as Ctrl+Alt+Shift+C, which is not a copy.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        state = ctypes.windll.user32.GetAsyncKeyState
        state.restype = ctypes.c_short
        state.argtypes = (ctypes.c_int,)
        return any(state(vk) & 0x8000 for vk in _MODIFIER_VKS)
    except Exception:  # noqa: BLE001 -- unknown, never a crash
        logger.debug("Modifier state lookup failed", exc_info=True)
        return None


def _focused_is_terminal() -> bool:
    """True when the focused window is a known terminal emulator."""
    return _foreground_window_class() in _TERMINAL_WINDOW_CLASSES


def focused_is_terminal() -> bool:
    """Public form of the terminal check, for callers outside the paster."""
    return _focused_is_terminal()

_paste_lock = threading.Lock()
_last_paste_time = 0.0
# The hash this module EXPOSES (logs, return value, drop notifier, status) is
# the redacted digest: a sha256 prefix of raw dictation is a preimage oracle
# for a spoken SSN or card number (contextpulse_core.redact.redacted_text_digest).
# Duplicate detection keeps a private raw-text key, because two different
# secrets redact to the same text and must not be mistaken for a duplicate.
_last_paste_hash = ""
_last_paste_key = ""

# One retry, at a longer timeout, before a paste is given up on. The first
# 2s window can be lost to a single slow clipboard owner (a poll reading a
# large clip, another application holding the clipboard open); a second,
# longer wait costs the user a pause and saves the dictation.
CLIPBOARD_RETRY_TIMEOUT = 5.0

# Set by the voice module so a dropped paste reaches the user instead of only
# a log file nobody watches. Left as None everywhere else, which keeps the
# paster importable and testable with no UI at all.
_drop_notifier: Callable[[str], None] | None = None


def set_drop_notifier(notifier: Callable[[str], None] | None) -> None:
    """Register the callback that surfaces a dropped paste to the user.

    Takes the dropped text's hash. The paster deliberately does not know what
    the UI is: the voice module owns the recording overlay and wires it here.
    """
    global _drop_notifier
    _drop_notifier = notifier


def _acquire_clipboard_for_paste(text_hash: str) -> bool:
    """Take the clipboard lock, retrying once, or give up loudly.

    Dropping the paste is the right call — losing one dictation is
    recoverable, corrupting the heap takes the daemon down mid-session — but
    dropping it SILENTLY is not: the user speaks, waits, and sees nothing
    appear. The transcription itself survives (the voice module emits the
    TRANSCRIPTION event before pasting, so the text is in the DB and
    reachable over MCP); what is missing is any sign that it happened.
    """
    if clipboard_lock.acquire(timeout=CLIPBOARD_LOCK_TIMEOUT):
        return True

    logger.warning(
        "Clipboard busy after %.1fs (hash=%s) — retrying once at %.1fs",
        CLIPBOARD_LOCK_TIMEOUT,
        text_hash,
        CLIPBOARD_RETRY_TIMEOUT,
    )
    if clipboard_lock.acquire(timeout=CLIPBOARD_RETRY_TIMEOUT):
        logger.info("Clipboard lock acquired on retry (hash=%s)", text_hash)
        return True

    logger.error(
        "Could not acquire clipboard lock in %.1fs + %.1fs — dropping paste "
        "(hash=%s) rather than racing another clipboard user. The "
        "transcription is still recorded and searchable.",
        CLIPBOARD_LOCK_TIMEOUT,
        CLIPBOARD_RETRY_TIMEOUT,
        text_hash,
    )
    _flush_phases("dropped_lock_timeout")
    if _drop_notifier is not None:
        try:
            _drop_notifier(text_hash)
        except Exception:  # noqa: BLE001 — the UI must not break the paste path
            logger.debug("Drop notifier failed", exc_info=True)
    return False


def paste_text(text: str, *, join_previous: bool = False) -> tuple[float, str]:
    """Copy text to clipboard and paste into the currently focused window.

    Returns (paste_timestamp, text_hash) for correlation with Touch module.
    Uses clipboard + Ctrl+V rather than pyautogui.write() because:
    - write() is slow and doesn't handle unicode well
    - Ctrl+V works in virtually every app

    With *join_previous* (new dictations, not edits or fix-last, which
    replace text), a leading space is added when this continues the last
    paste: see needs_leading_space().
    """
    global _last_paste_time, _last_paste_hash, _last_paste_key, _last_end

    text = text.strip()
    if not text:
        logger.warning("Nothing to paste — empty transcription")
        return (0.0, "")

    if not _paste_lock.acquire(blocking=False):
        logger.warning("Paste already in progress — skipping duplicate")
        return (0.0, "")

    try:
        now = time.time()
        if now - _last_paste_time < 1.0:
            logger.warning("Paste too soon after last paste (%.2fs) — skipping", now - _last_paste_time)
            return (0.0, "")

        text_hash = redacted_text_digest(text)
        dedup_key = hashlib.sha256(text.encode()).hexdigest()  # never logged or returned

        # Content dedup: reject pasting the exact same text twice in a row.
        # Protects against duplicate transcribe threads pasting the same
        # result even when they finish more than 1s apart.
        if dedup_key == _last_paste_key and now - _last_paste_time < 10.0:
            logger.warning(
                "Duplicate paste content (hash=%s, %.1fs ago) — skipping",
                text_hash, now - _last_paste_time,
            )
            return (0.0, "")

        # The hash and dedup key stay on the dictation itself; only what goes
        # to the clipboard carries the joining space.
        focus = focus_key()
        clip_text = text
        if join_previous and needs_leading_space(_last_end, focus, now, text):
            clip_text = " " + text

        # Hold the process-wide clipboard lock across EVERY clipboard mutation
        # in this sequence. pyperclip.copy() calls EmptyClipboard, which frees
        # the handles currently on the clipboard; the sight module's 1s poller
        # may be holding a GlobalLock'd pointer into one of them, in this same
        # process. Freeing it under the reader is a heap-metadata write on a
        # dead block — 0xC0000374 in ntdll, raised via __fastfail, which is why
        # the crash leaves no Python traceback
        # (cp-daemon-heap-corruption-after-paste).
        #
        # Deliberately spans the hotkey and the trailing clear, not just the
        # copies: the 0.5s window before the final copy("") is when the target
        # application is reading the clipboard, and a poll landing in the
        # middle of it is the same race.
        if not _acquire_clipboard_for_paste(text_hash):
            return (0.0, "")
        try:
            _phase("paste_copy_clear_enter")
            pyperclip.copy("")
            _phase("paste_copy_clear_exit")
            time.sleep(0.05)

            _phase("paste_copy_text_enter")
            pyperclip.copy(clip_text)
            _phase("paste_copy_text_exit")
            time.sleep(0.15)
            # macOS paste is always Cmd+V, in terminals and normal apps alike --
            # Terminal.app/iTerm2 interpret Cmd+V as paste natively, unlike Windows
            # conhost where Ctrl+V is a legacy console control character in some
            # contexts. Checked first and unconditionally: the terminal-detection
            # branch below is Windows-only (_focused_is_terminal() always returns
            # False off win32, via _foreground_window_class()'s own platform guard).
            #
            # Ctrl+V pastes in normal Windows apps but is inert in terminals, where
            # paste is Ctrl+Shift+V. (mintty/Git Bash defaults to Shift+Insert and
            # needs the user to map Ctrl+Shift+V to paste; conhost/Windows
            # Terminal/WezTerm all accept Ctrl+Shift+V out of the box.)
            _phase("paste_hotkey_enter")
            if sys.platform == "darwin":
                pyautogui.hotkey("command", "v")
            elif _focused_is_terminal():
                pyautogui.hotkey("ctrl", "shift", "v")
            else:
                pyautogui.hotkey("ctrl", "v")
            _phase("paste_hotkey_exit")
            _last_paste_time = time.time()
            _last_paste_hash = text_hash
            _last_paste_key = dedup_key
            if focus is not None:
                _last_end = _PasteEnd(focus, _last_paste_time, text[-1])
            logger.info("Pasted %d characters (hash=%s%s)", len(clip_text), text_hash,
                        ", joined with a space" if clip_text is not text else "")

            time.sleep(0.5)
            _phase("paste_final_clear_enter")
            pyperclip.copy("")
            _phase("paste_final_clear_exit")
        finally:
            clipboard_lock.release()
            _flush_phases("completed")

        return (_last_paste_time, text_hash)
    finally:
        _paste_lock.release()


def copy_selection(wait_s: float = 0.8) -> str:
    """Copy the focused window's selection and return it, or "" if nothing is selected.

    Same clipboard discipline as paste_text: the clipboard lock, a cleared
    clipboard before the copy (so an old clipboard value is never mistaken for
    the selection), and a cleared clipboard after. Never raises.
    """
    if not clipboard_lock.acquire(timeout=CLIPBOARD_LOCK_TIMEOUT):
        logger.warning("Clipboard busy -- could not copy the selection")
        return ""
    try:
        pyperclip.copy("")
        time.sleep(0.05)
        if sys.platform == "darwin":
            pyautogui.hotkey("command", "c")
        elif _focused_is_terminal():
            pyautogui.hotkey("ctrl", "shift", "c")
        else:
            pyautogui.hotkey("ctrl", "c")
        deadline = time.monotonic() + wait_s
        text = ""
        while time.monotonic() < deadline:
            time.sleep(0.05)
            text = pyperclip.paste() or ""
            if text:
                break
        if text and _clipboard_marks_empty_selection():
            # VS Code copies the whole line on Ctrl+C with nothing selected, and
            # says so in its own clipboard data; that is not a selection.
            text = ""
        pyperclip.copy("")
        return text
    except Exception:  # noqa: BLE001 -- a failed copy means "no selection", never a crash
        logger.exception("Copying the selection failed")
        return ""
    finally:
        clipboard_lock.release()


def read_clipboard_text() -> str | None:
    """The clipboard's current text, under the clipboard lock; None if unreadable.

    Taken before a voice edit touches the clipboard, so it can be put back
    afterwards. Only text survives: an image or file list reads as "" and is not
    restored (the edit path has always cleared those). Never raises.
    """
    if not clipboard_lock.acquire(timeout=CLIPBOARD_LOCK_TIMEOUT):
        logger.warning("Clipboard busy -- could not save it before the edit")
        return None
    try:
        return pyperclip.paste() or ""
    except Exception:  # noqa: BLE001 -- an unreadable clipboard is not a crash
        logger.debug("Reading the clipboard failed", exc_info=True)
        return None
    finally:
        clipboard_lock.release()


def restore_clipboard_text(saved: str | None, ours: tuple[str, ...] = ()) -> bool:
    """Put back clipboard text saved by read_clipboard_text. True if written.

    Writes only when the clipboard holds nothing, or holds text this edit put
    there (`ours`: a paste that raised before its final clear leaves the rewrite
    behind). Anything else was copied by the user and is newer. Never raises.
    """
    if not saved:
        return False
    if not clipboard_lock.acquire(timeout=CLIPBOARD_LOCK_TIMEOUT):
        logger.warning("Clipboard busy -- the user's clipboard was not restored")
        return False
    try:
        current = pyperclip.paste() or ""
        if current and current not in ours:
            return False
        pyperclip.copy(saved)
        return True
    except Exception:  # noqa: BLE001 -- a failed restore must not break the edit path
        logger.warning("Restoring the clipboard failed", exc_info=True)
        return False
    finally:
        clipboard_lock.release()


def strip_trailing_newlines(text: str) -> str:
    """Drop every trailing CR and LF, so a shell never receives a line ending.

    All of them, not one: "cmd\\n\\n" with one stripped still ends in Enter.
    """
    return text.rstrip("\r\n")


# C0 and DEL, plus C1 (0x9b is a one-byte CSI to some terminals).
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def terminal_safe_text(text: str) -> str:
    """Text that typed at a prompt can never submit or drive the terminal.

    Line breaks are an Enter to any shell without bracketed paste, so they are
    stripped from the end and joined into spaces inside. Other control
    characters go too: an ESC could end a bracketed paste early or send an
    escape sequence. Tabs become spaces (a tab triggers shell completion).
    """
    text = strip_trailing_newlines(text)
    text = re.sub(r"[ \t]*(?:\r\n|\r|\n| | |\x85)[ \t]*", " ", text)
    text = text.replace("\t", " ")
    return _CONTROL_CHARS.sub("", text)


# Terminals whose selection UI Automation can read (Windows Terminal, conhost).
# mintty, WezTerm and Alacritty expose no text pattern, so voice edit refuses
# there at the press rather than after a recording.
_SELECTION_READABLE_TERMINALS = frozenset({
    "CASCADIA_HOSTING_WINDOW_CLASS",
    "ConsoleWindowClass",
    "PseudoConsoleWindow",
})


def terminal_selection_readable() -> bool:
    """True when the focused terminal is one whose selection can be read."""
    return _foreground_window_class() in _SELECTION_READABLE_TERMINALS


# UI Automation, read through ctypes vtables so nothing new is installed.
# Slots read from C:\Windows\System32\UIAutomationCore.dll's type library
# (2026-11-27): IUIAutomation.GetFocusedElement 8; IUIAutomationElement.
# GetCurrentPatternAs 14; IUIAutomationTextPattern.GetSelection 5;
# IUIAutomationTextRangeArray.Length 3, GetElement 4; IUIAutomationTextRange.GetText 12.
_CLSID_CUIAUTOMATION = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
_IID_IUIAUTOMATION = "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}"
_IID_IUIAUTOMATION_TEXT_PATTERN = "{32EBA289-3583-42C9-9C59-3B6D9A1E9B6A}"
_UIA_TEXT_PATTERN_ID = 10014
_RPC_E_CHANGED_MODE = -2147417850  # 0x80010106: COM already set up in another mode


def read_terminal_selection() -> str:
    """Text selected in the focused terminal pane, read with UI Automation; "" if none.

    Sends no keys and does not touch the clipboard. Windows Terminal and conhost
    expose their selection this way; a copy keystroke would be wrong at hotkey
    time (the held Alt makes Ctrl+Shift+C a different chord) and dangerous with
    nothing selected (the terminal passes it on as Ctrl+C). Terminals without a
    UIA text pattern read as "". Never raises.
    """
    if sys.platform != "win32":
        return ""
    try:
        return _uia_focused_selection()
    except Exception:  # noqa: BLE001 -- unreadable means "no selection", never a crash
        logger.debug("Reading the terminal selection failed", exc_info=True)
        return ""


def _uia_focused_selection() -> str:
    import ctypes
    from ctypes import POINTER, WINFUNCTYPE, byref, c_int, c_long, c_ulong, c_void_p

    ole32 = ctypes.windll.ole32
    oleaut32 = ctypes.windll.oleaut32

    class _GUID(ctypes.Structure):
        _fields_ = [("data", ctypes.c_byte * 16)]

    def guid(s: str) -> _GUID:
        g = _GUID()
        if ole32.CLSIDFromString(ctypes.c_wchar_p(s), byref(g)) != 0:
            raise OSError(f"bad GUID {s}")
        return g

    def method(obj: c_void_p, slot: int, *argtypes: Any) -> Callable[..., int]:
        vtable = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
        fn = WINFUNCTYPE(c_long, c_void_p, *argtypes)(vtable[slot])
        return lambda *args: fn(obj, *args)

    def release(obj: c_void_p) -> None:
        if obj:
            vtable = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
            WINFUNCTYPE(c_ulong, c_void_p)(vtable[2])(obj)

    ole32.CoInitializeEx.restype = c_long
    hr = ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
    initialised = hr in (0, 1)
    if not initialised and hr != _RPC_E_CHANGED_MODE:
        raise OSError(f"CoInitializeEx failed: {hr:#x}")
    held: list[c_void_p] = []

    def out() -> c_void_p:
        p = c_void_p()
        held.append(p)
        return p

    try:
        ole32.CoCreateInstance.restype = c_long
        automation = out()
        clsid, iid = guid(_CLSID_CUIAUTOMATION), guid(_IID_IUIAUTOMATION)
        if ole32.CoCreateInstance(byref(clsid), None, 1, byref(iid), byref(automation)) < 0:
            return ""
        element = out()
        if method(automation, 8, POINTER(c_void_p))(byref(element)) < 0 or not element:
            return ""
        pattern = out()
        text_iid = guid(_IID_IUIAUTOMATION_TEXT_PATTERN)
        get_pattern = method(element, 14, c_int, c_void_p, POINTER(c_void_p))
        if get_pattern(_UIA_TEXT_PATTERN_ID, ctypes.addressof(text_iid), byref(pattern)) < 0:
            return ""
        if not pattern:
            return ""  # this terminal exposes no text pattern
        ranges = out()
        if method(pattern, 5, POINTER(c_void_p))(byref(ranges)) < 0 or not ranges:
            return ""
        count = c_int()
        if method(ranges, 3, POINTER(c_int))(byref(count)) < 0:
            return ""
        oleaut32.SysStringLen.restype = ctypes.c_uint
        oleaut32.SysStringLen.argtypes = (c_void_p,)
        oleaut32.SysFreeString.argtypes = (c_void_p,)
        parts: list[str] = []
        for i in range(count.value):
            text_range = out()
            if method(ranges, 4, c_int, POINTER(c_void_p))(i, byref(text_range)) < 0:
                continue
            if not text_range:
                continue
            bstr = c_void_p()
            if method(text_range, 12, c_int, POINTER(c_void_p))(-1, byref(bstr)) < 0:
                continue
            if bstr:
                try:
                    parts.append(ctypes.wstring_at(bstr, oleaut32.SysStringLen(bstr)))
                finally:
                    oleaut32.SysFreeString(bstr)
        # A caret with nothing selected comes back as one empty range.
        return "\n".join(p for p in parts if p)
    finally:
        for p in reversed(held):
            release(p)
        if initialised:
            ole32.CoUninitialize()


_EMPTY_SELECTION_MARK = re.compile(r'"isFromEmptySelection"\s*:\s*true')
_CHROMIUM_CUSTOM_FORMAT = "Chromium Web Custom MIME Data Format"


def vscode_metadata_says_empty_selection(blob: bytes | None) -> bool:
    """True when VS Code's clipboard metadata says the copy came from an empty selection.

    VS Code (and its Electron forks) put a ``vscode-editor-data`` entry on the
    clipboard in Chromium's custom-MIME format, as UTF-16 text holding JSON with
    ``isFromEmptySelection``. The pickle framing is not parsed: the blob is
    decoded and the JSON key searched for, so a framing change cannot turn a
    real selection into "empty". Anything unreadable is "not marked".
    """
    if not blob or not isinstance(blob, (bytes, bytearray)):
        return False
    text = bytes(blob).decode("utf-16-le", errors="ignore")
    return "vscode-editor-data" in text and bool(_EMPTY_SELECTION_MARK.search(text))


def _read_clipboard_custom_formats() -> bytes | None:
    """The raw Chromium custom-MIME clipboard data, or None (not Windows, or absent)."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterClipboardFormatW.restype = wintypes.UINT
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t

    fmt = user32.RegisterClipboardFormatW(_CHROMIUM_CUSTOM_FORMAT)
    if not fmt or not user32.IsClipboardFormatAvailable(fmt):
        return None
    for _ in range(5):  # another process may hold the clipboard for a moment
        if user32.OpenClipboard(None):
            break
        time.sleep(0.02)
    else:
        return None
    try:
        handle = user32.GetClipboardData(fmt)
        if not handle:
            return None
        size = kernel32.GlobalSize(handle)
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.string_at(ptr, min(size, 1 << 20))
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _clipboard_marks_empty_selection() -> bool:
    """Does the clipboard's editor metadata say nothing was selected? Never raises."""
    try:
        return vscode_metadata_says_empty_selection(_read_clipboard_custom_formats())
    except Exception:  # noqa: BLE001 -- unreadable metadata means "not marked"
        logger.debug("Could not read the clipboard's editor metadata", exc_info=True)
        return False


def get_last_paste_info() -> tuple[float, str]:
    """Return (timestamp, hash) of the most recent paste. Used by Touch module."""
    return (_last_paste_time, _last_paste_hash)
