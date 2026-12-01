# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""Floating recording overlay — animated icon + status text."""

import logging
import math
import threading
import tkinter as tk

from PIL import Image, ImageDraw, ImageTk

logger = logging.getLogger(__name__)

# Animation settings
FRAME_COUNT = 16
FRAME_DELAY_MS = 80  # ~12.5 fps
ICON_SIZE = 28

# Live preview box (voice_live_preview): fixed size, so it never jumps about.
PREVIEW_WIDTH = 460
PREVIEW_LINES = 3
PREVIEW_MAX_CHARS = 320   # older text scrolls off the front
PREVIEW_GAP = 4           # pixels between the box and the pill below it


def _create_recording_frame(size: int, phase: float) -> Image.Image:
    """Create one frame of the animated recording icon."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    cx, cy = size // 2, size // 2

    # Microphone body
    mic_w = int(size * 0.16)
    mic_h = int(size * 0.30)
    mic_top = cy - int(size * 0.18)
    mic_radius = mic_w // 2

    # Pulsing glow behind mic
    glow_alpha = int(40 + 30 * math.sin(phase * 2))
    glow_size = int(size * 0.04)
    draw.rounded_rectangle(
        [cx - mic_w - glow_size, mic_top - glow_size,
         cx + mic_w + glow_size, mic_top + mic_h + glow_size],
        radius=mic_radius + glow_size,
        fill=(239, 68, 68, glow_alpha),  # Red glow
    )

    draw.rounded_rectangle(
        [cx - mic_w, mic_top, cx + mic_w, mic_top + mic_h],
        radius=mic_radius,
        fill=(239, 68, 68, 255),  # Red mic when recording
    )

    # Arc
    arc_w = int(size * 0.24)
    arc_top = mic_top + int(mic_h * 0.3)
    arc_bottom = mic_top + mic_h + int(size * 0.08)
    lw = max(int(size * 0.04), 2)

    draw.arc(
        [cx - arc_w, arc_top, cx + arc_w, arc_bottom + int(size * 0.04)],
        start=0, end=180,
        fill=(239, 68, 68, 255),
        width=lw,
    )

    # Stand
    stand_top = arc_bottom + int(size * 0.01)
    stand_bottom = stand_top + int(size * 0.08)
    draw.line([(cx, stand_top), (cx, stand_bottom)], fill=(239, 68, 68, 255), width=lw)
    base_w = int(size * 0.12)
    draw.line([(cx - base_w, stand_bottom), (cx + base_w, stand_bottom)],
              fill=(239, 68, 68, 255), width=lw)

    # Animated sound waves
    wave_cx = cx + int(size * 0.20)
    wave_cy = mic_top + mic_h // 2
    for i in range(3):
        wave_offset = (phase + i * 0.8) % (math.pi * 2)
        progress = (math.sin(wave_offset) + 1) / 2
        alpha = int(220 * (1 - progress * 0.7))
        r = int(size * (0.06 + 0.10 * progress))
        if alpha > 30:
            draw.arc(
                [wave_cx - r, wave_cy - r, wave_cx + r, wave_cy + r],
                start=-40, end=40,
                fill=(239, 68, 68, alpha),
                width=max(int(size * 0.03), 2),
            )

    return img


def _create_ready_frame(size: int) -> Image.Image:
    """Create the static ready icon (green mic)."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    cx, cy = size // 2, size // 2
    mic_w = int(size * 0.16)
    mic_h = int(size * 0.30)
    mic_top = cy - int(size * 0.18)
    mic_radius = mic_w // 2

    draw.rounded_rectangle(
        [cx - mic_w, mic_top, cx + mic_w, mic_top + mic_h],
        radius=mic_radius,
        fill=(74, 222, 128, 255),
    )

    arc_w = int(size * 0.24)
    arc_top = mic_top + int(mic_h * 0.3)
    arc_bottom = mic_top + mic_h + int(size * 0.08)
    lw = max(int(size * 0.04), 2)

    draw.arc(
        [cx - arc_w, arc_top, cx + arc_w, arc_bottom + int(size * 0.04)],
        start=0, end=180, fill=(74, 222, 128, 255), width=lw,
    )

    stand_top = arc_bottom + int(size * 0.01)
    stand_bottom = stand_top + int(size * 0.08)
    draw.line([(cx, stand_top), (cx, stand_bottom)], fill=(74, 222, 128, 255), width=lw)
    base_w = int(size * 0.12)
    draw.line([(cx - base_w, stand_bottom), (cx + base_w, stand_bottom)],
              fill=(74, 222, 128, 255), width=lw)

    return img


class RecordingOverlay:
    """Floating pill with animated mic icon during recording."""

    def __init__(self) -> None:
        self._root: tk.Tk | None = None
        self._visible = False
        self._animating = False
        self._frame_idx = 0
        self._recording_frames: list[ImageTk.PhotoImage] = []
        self._ready_frame: ImageTk.PhotoImage | None = None
        self._hide_after_id: str | None = None  # Track pending hide timer
        # Live preview: a second borderless window above the pill, built on
        # first use. _preview_shown is what is on screen, so an update that
        # only moves the unfinished tail rewrites the tail alone.
        self._preview_win = None
        self._preview_text = None
        self._preview_shown: tuple[str, str] = ("", "")
        self._ready_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready_event.wait(timeout=3)

    def _run(self) -> None:
        try:
            self._root = tk.Tk()
            self._root.overrideredirect(True)
            self._root.attributes("-topmost", True)
            self._root.attributes("-alpha", 0.65)
            self._root.configure(bg="#1a1a2e")

            screen_w = self._root.winfo_screenwidth()
            w, h = 160, 36
            x = (screen_w - w) // 2
            y = 18
            self._root.geometry(f"{w}x{h}+{x}+{y}")

            # Compact layout
            self._container = tk.Frame(self._root, bg="#1a1a2e", padx=4, pady=2)
            self._container.pack(fill="both", expand=True)

            # Icon label (will hold animated frames)
            self._icon_label = tk.Label(self._container, bg="#1a1a2e")
            self._icon_label.pack(side="left", padx=(2, 4))

            # Text label
            self._text_label = tk.Label(
                self._container, text="Recording...",
                font=("Segoe UI", 10, "bold"),
                fg="#ef4444", bg="#1a1a2e",
            )
            self._text_label.pack(side="left")

            # Pre-render animation frames
            bg_color = (26, 26, 46)
            for i in range(FRAME_COUNT):
                phase = (i / FRAME_COUNT) * math.pi * 2
                frame = _create_recording_frame(ICON_SIZE, phase)
                # Composite onto bg
                bg = Image.new("RGB", (ICON_SIZE, ICON_SIZE), bg_color)
                bg.paste(frame, mask=frame.split()[3])
                self._recording_frames.append(ImageTk.PhotoImage(bg))

            # Ready frame
            ready_img = _create_ready_frame(ICON_SIZE)
            bg = Image.new("RGB", (ICON_SIZE, ICON_SIZE), bg_color)
            bg.paste(ready_img, mask=ready_img.split()[3])
            self._ready_frame = ImageTk.PhotoImage(bg)

            self._root.withdraw()
            self._ready_event.set()
            self._root.mainloop()
        except Exception:
            logger.debug("Overlay failed to initialize")
            self._ready_event.set()

    def _set_text(self, text: str, fg: str) -> None:
        """Set the label and widen the pill to fit it, so a notice is never cut off."""
        self._text_label.configure(text=text, fg=fg)
        self._root.update_idletasks()
        w = max(160, int(self._container.winfo_reqwidth()) + 8)
        h = 36
        x = (int(self._root.winfo_screenwidth()) - w) // 2
        self._root.geometry(f"{w}x{h}+{x}+18")
        if getattr(self, "_preview_win", None) is not None and self._preview_shown != ("", ""):
            self._place_preview()

    def _animate(self) -> None:
        """Advance to next animation frame."""
        if not self._animating or not self._root:
            return
        self._frame_idx = (self._frame_idx + 1) % FRAME_COUNT
        self._icon_label.configure(image=self._recording_frames[self._frame_idx])
        self._root.after(FRAME_DELAY_MS, self._animate)

    @staticmethod
    def _get_caret_position() -> tuple[int, int] | None:
        """Get the text caret (blinking cursor) position via platform provider."""
        try:
            from contextpulse_core.platform import get_platform_provider
            return get_platform_provider().get_caret_position()
        except Exception:
            return None

    @staticmethod
    def _get_pointer_position() -> tuple[int, int] | None:
        """Get the mouse pointer position via platform provider.

        Uses Win32 GetCursorPos which returns true virtual-desktop
        coordinates spanning all monitors.  Tk's winfo_pointerxy() can
        return primary-monitor-relative coords on multi-monitor setups
        with mixed DPI scaling, which causes the overlay to appear on
        the wrong monitor (Bug: overlay on wrong monitor).
        """
        try:
            from contextpulse_core.platform import get_platform_provider
            return get_platform_provider().get_cursor_pos()
        except Exception:
            return None

    def _position_near_cursor(self) -> None:
        """Move overlay above the text caret, falling back to mouse pointer.

        Caret coords of (0, 0) usually mean the focused window does not
        expose a caret (e.g. browsers, Electron apps) — treat as missing
        and fall through to the mouse pointer, which is the user's actual
        focus on multi-monitor setups.
        """
        try:
            caret = self._get_caret_position()
            if caret and caret != (0, 0):
                cx, cy = caret
            else:
                pointer = self._get_pointer_position()
                if pointer is None:
                    # Last-resort fallback — winfo_pointerxy may be wrong
                    # monitor but is better than leaving the overlay at
                    # its initial primary-screen position.
                    cx, cy = self._root.winfo_pointerxy()
                else:
                    cx, cy = pointer
            w = 160
            x = cx - w // 2
            y = cy - 80
            self._root.geometry(f"+{x}+{y}")
        except Exception:
            logger.debug("Overlay positioning failed", exc_info=True)

    def show_recording(self) -> None:
        if self._root is None:
            return
        try:
            self._root.after(0, self._show_recording_ui)
        except Exception:
            pass

    def _cancel_pending_hide(self) -> None:
        """Cancel any scheduled hide so it doesn't fire during a new recording."""
        if self._hide_after_id is not None:
            self._root.after_cancel(self._hide_after_id)
            self._hide_after_id = None

    def _show_recording_ui(self) -> None:
        self._cancel_pending_hide()
        self._hide_preview()
        self._frame_idx = 0
        self._icon_label.configure(image=self._recording_frames[0])
        self._set_text("Recording...", "#ef4444")
        self._animating = True
        self._position_near_cursor()
        self._root.deiconify()
        self._visible = True
        self._animate()

    def show_transcribing(self) -> None:
        if self._root is None:
            return
        try:
            self._root.after(0, self._show_transcribing_ui)
        except Exception:
            pass

    def _show_transcribing_ui(self) -> None:
        self._animating = False
        self._icon_label.configure(image=self._ready_frame)
        self._set_text("Transcribing...", "#facc15")
        self._root.deiconify()
        self._visible = True

    def show_cleaning(self) -> None:
        if self._root is None:
            return
        try:
            self._root.after(0, self._show_cleaning_ui)
        except Exception:
            pass

    def _show_cleaning_ui(self) -> None:
        self._animating = False
        self._icon_label.configure(image=self._ready_frame)
        self._set_text("Cleaning up...", "#60a5fa")
        self._root.deiconify()
        self._visible = True

    def show_briefing(self) -> None:
        """Brief mode is waiting on the model (11-16 s); silence would read as broken."""
        if self._root is None:
            return
        try:
            self._root.after(0, self._show_briefing_ui)
        except Exception:
            pass

    def _show_briefing_ui(self) -> None:
        self._animating = False
        self._icon_label.configure(image=self._ready_frame)
        self._set_text("Briefing...", "#c084fc")
        self._root.deiconify()
        self._visible = True

    def show_editing(self) -> None:
        """Voice edit is waiting on the model to rewrite the selection."""
        if self._root is None:
            return
        try:
            self._root.after(0, self._show_editing_ui)
        except Exception:
            pass

    def _show_editing_ui(self) -> None:
        self._animating = False
        self._icon_label.configure(image=self._ready_frame)
        self._set_text("Editing...", "#f59e0b")
        self._root.deiconify()
        self._visible = True

    def show_notice(self, message: str) -> None:
        """A short message the user must read: why nothing was pasted."""
        if self._root is None:
            return
        try:
            self._root.after(0, self._show_notice_ui, message)
        except Exception:
            pass

    def _show_notice_ui(self, message: str) -> None:
        self._animating = False
        self._cancel_pending_hide()
        self._icon_label.configure(image=self._ready_frame)
        self._hide_preview()
        self._set_text(message, "#ef4444")
        self._root.deiconify()
        self._visible = True
        self._hide_after_id = self._root.after(4000, self.hide)

    def show_ready(self) -> None:
        if self._root is None:
            return
        try:
            self._root.after(0, self._show_ready_ui)
        except Exception:
            pass

    def _show_ready_ui(self) -> None:
        self._animating = False
        self._icon_label.configure(image=self._ready_frame)
        self._hide_preview()
        self._set_text("Ready", "#4ade80")
        self._root.deiconify()
        self._visible = True
        self._hide_after_id = self._root.after(1500, self.hide)

    def show_paste_failed(self) -> None:
        """The dictation was transcribed but could not be pasted.

        Same overlay, same pattern as every other state — only the message
        and the dwell time differ. Without it a dropped paste is invisible:
        the user speaks, waits, and sees nothing appear, while the only
        record is a line in a log file nobody watches
        (cp-daemon-heap-corruption-after-paste).
        """
        if self._root is None:
            return
        try:
            self._root.after(0, self._show_paste_failed_ui)
        except Exception:
            pass

    def _show_paste_failed_ui(self) -> None:
        self._animating = False
        self._cancel_pending_hide()
        self._icon_label.configure(image=self._ready_frame)
        # Says "saved" because it is true: the transcription event is emitted
        # before the paste, so the text is in the DB and reachable over MCP.
        self._hide_preview()
        self._set_text("Paste blocked - saved", "#ef4444")
        self._root.deiconify()
        self._visible = True
        # Longer than "Ready" (1.5s): this one the user has to actually read.
        self._hide_after_id = self._root.after(4000, self.hide)

    # ── Live preview ────────────────────────────────────────────────

    def show_preview(self, committed: str, tail: str) -> None:
        """Show the words so far: *committed* (final) then *tail* (may still change).

        Called from the streaming threads; the drawing happens on the Tk thread.
        Display only: nothing here reaches the target app.
        """
        if self._root is None:
            return
        try:
            self._root.after(0, self._show_preview_ui, committed, tail)
        except Exception:
            pass

    def _ensure_preview(self) -> None:
        if self._preview_win is not None:
            return
        win = tk.Toplevel(self._root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.attributes("-alpha", 0.85)
        win.configure(bg="#1a1a2e")
        text = tk.Text(
            win, width=1, height=PREVIEW_LINES, wrap="word", bd=0, highlightthickness=0,
            padx=8, pady=6, bg="#1a1a2e", fg="#f1f5f9", font=("Segoe UI", 10),
            cursor="arrow", takefocus=0,
        )
        text.tag_configure("tail", foreground="#94a3b8")
        text.pack(fill="both", expand=True)
        text.configure(state="disabled")
        win.withdraw()
        self._preview_win = win
        self._preview_text = text

    @staticmethod
    def _clip(committed: str, tail: str) -> tuple[str, str]:
        """Keep the last PREVIEW_MAX_CHARS, cutting the front at a word."""
        total = len(committed) + (1 if committed and tail else 0) + len(tail)
        over = total - PREVIEW_MAX_CHARS
        if over <= 0:
            return committed, tail
        if over < len(committed):
            cut = committed[over:]
            cut = cut[cut.find(" ") + 1:] if " " in cut else cut
            return "…" + cut, tail
        cut = tail[max(0, over - len(committed)):]
        return "", "…" + (cut[cut.find(" ") + 1:] if " " in cut else cut)

    def _show_preview_ui(self, committed: str, tail: str) -> None:
        committed, tail = self._clip(" ".join(committed.split()), " ".join(tail.split()))
        if (committed, tail) == self._preview_shown:
            return
        self._ensure_preview()
        t = self._preview_text
        t.configure(state="normal")
        if self._preview_shown != ("", "") and committed == self._preview_shown[0]:
            # Only the unfinished tail moved: rewrite it and nothing else.
            t.delete("tail_start", "end")
        else:
            t.delete("1.0", "end")
            t.insert("end", committed + (" " if committed else ""))
            t.mark_set("tail_start", "end-1c")
            t.mark_gravity("tail_start", "left")
        t.insert("end", tail, ("tail",))
        t.see("end")
        t.configure(state="disabled")
        self._preview_shown = (committed, tail)
        self._place_preview()
        self._preview_win.deiconify()

    def _place_preview(self) -> None:
        """Sit the box just above the pill, centred on it."""
        try:
            self._root.update_idletasks()
            px, py = int(self._root.winfo_x()), int(self._root.winfo_y())
            pw = int(self._root.winfo_width())
            self._preview_win.update_idletasks()
            h = int(self._preview_win.winfo_reqheight())
            x = px + pw // 2 - PREVIEW_WIDTH // 2
            y = max(0, py - h - PREVIEW_GAP)
            self._preview_win.geometry(f"{PREVIEW_WIDTH}x{h}+{x}+{y}")
        except Exception:
            logger.debug("Preview positioning failed", exc_info=True)

    def _hide_preview(self) -> None:
        self._preview_shown = ("", "")
        if getattr(self, "_preview_win", None) is not None:
            self._preview_win.withdraw()

    def hide(self) -> None:
        if self._root is None:
            return
        try:
            self._root.after(0, self._hide_ui)
        except Exception:
            pass

    def _hide_ui(self) -> None:
        self._animating = False
        self._hide_preview()
        self._root.withdraw()
        self._visible = False
