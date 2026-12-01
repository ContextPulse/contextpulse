# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""Keep a voice hotkey's trigger key (Space) out of the focused app (Windows).

pynput's keyboard listener OBSERVES keys; it never stops one. So every
ContextPulse hotkey press also reached the focused window as a Space, plus one
more per auto-repeat while the key was held. Notepad ignores Space while Ctrl
is down, which hid the defect. A terminal does not: in Windows Terminal on
2026-11-27 the Space cleared the selection a voice edit was about to replace
and typed a run of spaces at the prompt.

This filter runs inside pynput's low-level keyboard hook. When a hotkey's
trigger key goes down with all of that hotkey's modifiers physically held, the
event is suppressed system-wide (no app sees it) and re-posted to pynput's own
message loop, so the listener's on_press/on_release still see it in order. The
matching key-up is suppressed too. Injected events (our own synthetic Ctrl+C and
Ctrl+V) are never touched, and a key with no hotkey modifiers held passes.

The re-post uses pynput internals (``_message_loop``, ``_WM_PROCESS``; pinned by
a test). If they are missing the filter passes every key -- the old behaviour,
logged once -- rather than swallowing keys the listener would then never see.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterable

from pynput import keyboard as kb

logger = logging.getLogger(__name__)

WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x100, 0x101, 0x104, 0x105
_DOWN = (WM_KEYDOWN, WM_SYSKEYDOWN)
_UP = (WM_KEYUP, WM_SYSKEYUP)
_LLKHF_INJECTED = 0x10
_LLKHF_LOWER_IL_INJECTED = 0x02

# Generic (side-agnostic) virtual-key codes for the hotkey modifiers.
_MODIFIER_VK = {
    kb.Key.ctrl: 0x11,
    kb.Key.ctrl_l: 0x11,
    kb.Key.ctrl_r: 0x11,
    kb.Key.shift: 0x10,
    kb.Key.shift_l: 0x10,
    kb.Key.shift_r: 0x10,
    kb.Key.alt: 0x12,
    kb.Key.alt_l: 0x12,
    kb.Key.alt_r: 0x12,
    kb.Key.alt_gr: 0x12,
    kb.Key.cmd: 0x5B,
    kb.Key.cmd_l: 0x5B,
    kb.Key.cmd_r: 0x5B,
}


# Non-modifier keys a hotkey may end on, by pynput name (looked up by identity, so
# this also works where tests replace pynput with a mock).
_SPECIAL_VK = {
    kb.Key.space: 0x20,
    kb.Key.enter: 0x0D,
    kb.Key.tab: 0x09,
    kb.Key.esc: 0x1B,
    **{getattr(kb.Key, f"f{n}"): 0x6F + n for n in range(1, 13)},
}


def _key_vk(key) -> int | None:
    """Virtual-key code of a non-modifier hotkey key, or None if unknown."""
    if key in _SPECIAL_VK:
        return _SPECIAL_VK[key]
    char = getattr(key, "char", None)
    if isinstance(char, str) and len(char) == 1 and char.isascii() and char.isalnum():
        return ord(char.upper())  # VK for A-Z and 0-9 is the uppercase ASCII code
    return None


def hotkey_triggers(hotkeys: Iterable[set]) -> dict[int, list[frozenset[int]]]:
    """{trigger vk: [modifier-vk sets]} for hotkeys with modifiers and one trigger key.

    A hotkey with no modifier (a bare key) is never suppressed: that would eat
    the key in every app."""
    out: dict[int, list[frozenset[int]]] = {}
    for keys in hotkeys:
        if not keys:
            continue
        mods = frozenset(_MODIFIER_VK[k] for k in keys if k in _MODIFIER_VK)
        others = [k for k in keys if k not in _MODIFIER_VK]
        if not mods or len(others) != 1:
            continue
        vk = _key_vk(others[0])
        if vk is not None:
            out.setdefault(vk, []).append(mods)
    return out


def should_suppress(
    msg: int,
    vk: int,
    flags: int,
    held_vks: set[int],
    triggers: dict[int, list[frozenset[int]]],
    suppressed: set[int],
) -> bool:
    """Decide one low-level key event; updates ``suppressed`` (vks whose down was eaten)."""
    if flags & (_LLKHF_INJECTED | _LLKHF_LOWER_IL_INJECTED):
        return False
    if msg in _UP:
        if vk in suppressed:
            suppressed.discard(vk)
            return True
        return False
    if msg not in _DOWN or vk not in triggers:
        return False
    if any(mods <= held_vks for mods in triggers[vk]):
        suppressed.add(vk)  # auto-repeat downs land here too, and are eaten
        return True
    return False


def _held_modifier_vks() -> set[int]:
    """Generic modifier vks physically down right now (Windows)."""
    import ctypes

    state = ctypes.windll.user32.GetAsyncKeyState
    state.restype = ctypes.c_short
    state.argtypes = (ctypes.c_int,)
    held = {vk for vk in (0x10, 0x11, 0x12) if state(vk) & 0x8000}
    if state(0x5B) & 0x8000 or state(0x5C) & 0x8000:
        held.add(0x5B)  # either Windows key counts as "cmd"
    return held


class HotkeyKeySuppressor:
    """pynput ``win32_event_filter``: eats a hotkey's trigger key, keeps the listener fed."""

    def __init__(self, hotkeys: Iterable[set]) -> None:
        self.triggers = hotkey_triggers(hotkeys)
        self.listener: kb.Listener | None = None
        self._suppressed: set[int] = set()
        self._disabled = False

    def __call__(self, msg: int, data) -> bool:
        if self._disabled or not self.triggers or data.vkCode not in self.triggers:
            return True
        listener = self.listener
        loop = getattr(listener, "_message_loop", None)
        wm_process = getattr(listener, "_WM_PROCESS", None)
        if loop is None or wm_process is None or not hasattr(listener, "suppress_event"):
            self._disabled = True
            logger.warning(
                "Hotkey key suppression unavailable (pynput internals changed); "
                "the hotkey's Space will also reach the focused app"
            )
            return True
        try:
            held = _held_modifier_vks() if msg in _DOWN else set()
        except (OSError, AttributeError):
            return True
        if not should_suppress(msg, data.vkCode, data.flags, held, self.triggers, self._suppressed):
            return True
        # Hand the event to the listener ourselves; suppress_event() below stops
        # pynput from posting it, and stops every app from receiving it.
        loop.post(wm_process, msg, data.vkCode)
        listener.suppress_event()  # raises; pynput's hook returns 1 (event eaten)
        return False  # not reached


def listener_kwargs(suppressor: HotkeyKeySuppressor) -> dict:
    """Extra kb.Listener kwargs: the filter on Windows, nothing elsewhere."""
    return {"win32_event_filter": suppressor} if sys.platform == "win32" else {}
