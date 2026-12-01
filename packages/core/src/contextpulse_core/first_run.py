# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""First-run welcome dialog for ContextPulse.

Shows hotkey reference and quick-start info.
Writes .first_run_complete marker to %APPDATA%/ContextPulse/.
"""

import logging
import os
import tkinter as tk
from pathlib import Path
from tkinter import ttk

from contextpulse_core import gui_theme

logger = logging.getLogger(__name__)

APPDATA_DIR = Path(os.environ.get("APPDATA", "")) / "ContextPulse"
FIRST_RUN_MARKER = APPDATA_DIR / ".first_run_complete"


def is_first_run() -> bool:
    """Check if this is the first time running the app."""
    return not FIRST_RUN_MARKER.exists()


def mark_first_run_complete() -> None:
    """Mark first run as complete so the dialog doesn't show again."""
    APPDATA_DIR.mkdir(parents=True, exist_ok=True)
    FIRST_RUN_MARKER.touch()


def auto_context_notice(settings_path: Path | None = None) -> str:
    """Say whether the Claude Code auto-context hook is on and how to change it.

    The installer registers the hook by default, so the welcome dialog is where a
    new user learns it is on and how to turn it off. Returns "" if the status
    cannot be read, so a broken settings file never blocks the dialog.
    """
    try:
        from contextpulse_core import auto_context

        path = settings_path or auto_context.claude_settings_path()
        on = auto_context.installed(path)
        cli = auto_context.cli_invocation()
    except Exception:  # noqa: BLE001 - a status line must never stop first run
        logger.exception("Could not read the auto-context status for the welcome dialog")
        return ""
    if on:
        return (
            "Claude Code auto-context is on: with each prompt, a short redacted block\n"
            "of what you are working on goes to your AI provider. To turn it off, run\n"
            f"{cli} uninstall"
        )
    return f"Claude Code auto-context is off on this PC. To turn it on, run\n{cli} install"


def network_notice() -> str:
    """Say everything that leaves this PC, as README.md and SECURITY.md list it.

    Pinned by tests/test_what_leaves_this_pc.py, which also checks the brief
    and edit hotkeys named here against the shipped defaults.
    """
    return (
        "What leaves this PC: model downloads (the speech model, and the two files of\n"
        "the embedding model on first memory use), which carry no data of yours; and\n"
        "text sent to a Claude model by voice AI cleanup, Fix-last (Ctrl+Shift+Space),\n"
        "voice brief (Ctrl+Alt+Space)"
        " and voice edit (Ctrl+Alt+Shift+Space), all on by default, plus the vocabulary\n"
        "learner (only with an API key) and the fact consolidator (only when run or\n"
        "scheduled). When Claude Code's auto-context hook is on, Claude Code sends\n"
        "its short redacted block to Anthropic with each prompt."
    )


def show_welcome_dialog() -> None:
    """Show a welcome dialog for first-time users with hotkey reference."""
    dlg = gui_theme.create_dialog("ContextPulse — Welcome", width=520, height=820)

    frame = tk.Frame(dlg, bg=gui_theme.BG, padx=30, pady=20)
    frame.pack(fill="both", expand=True)

    # Title
    gui_theme.make_label(
        frame, "Welcome to ContextPulse",
        font=("Segoe UI", 18, "bold"), fg=gui_theme.ACCENT,
    ).pack(pady=(0, 5))

    gui_theme.make_label(
        frame, "Always-on screen capture for AI agents",
        font=("Segoe UI", 10), fg=gui_theme.TEXT_MUTED,
    ).pack(pady=(0, 15))

    # Hotkey reference table
    info_frame = tk.Frame(frame, bg=gui_theme.SURFACE, padx=15, pady=12)
    info_frame.pack(fill="x", pady=(0, 15))

    hotkeys = [
        ("Ctrl+Shift+S", "Quick capture (active monitor)"),
        ("Ctrl+Shift+A", "Capture all monitors"),
        ("Ctrl+Shift+Z", "Capture region around cursor"),
        ("Ctrl+Shift+P", "Pause / Resume capture"),
    ]
    for shortcut, desc in hotkeys:
        row = tk.Frame(info_frame, bg=gui_theme.SURFACE)
        row.pack(fill="x", pady=2)
        tk.Label(
            row, text=shortcut,
            font=("Consolas", 10, "bold"),
            fg=gui_theme.ACCENT, bg=gui_theme.SURFACE,
            width=18, anchor="w",
        ).pack(side="left")
        tk.Label(
            row, text=desc,
            font=("Segoe UI", 9),
            fg=gui_theme.TEXT, bg=gui_theme.SURFACE,
            anchor="w",
        ).pack(side="left")

    # Status info
    gui_theme.make_label(
        frame,
        "ContextPulse runs in your system tray. It captures your screen\n"
        "every 5 seconds and makes it available to any MCP-compatible AI agent.",
        font=("Segoe UI", 9), fg=gui_theme.TEXT_MUTED,
    ).pack(pady=(0, 5))

    gui_theme.make_label(
        frame,
        "Tray icon: green = active, yellow = paused",
        font=("Segoe UI", 9), fg=gui_theme.TEXT_MUTED,
    ).pack(pady=(0, 10))

    # MCP access — without this line a new user's agent just gets a 401 and
    # no explanation, because the endpoint now requires a bearer token.
    gui_theme.make_label(
        frame,
        "Your AI agent needs an access token: Settings -> MCP Access,\n"
        "or run  contextpulse --setup claude-code",
        font=("Segoe UI", 9), fg=gui_theme.TEXT,
    ).pack(pady=(0, 8))

    # Capture is already running behind this dialog. Voice dictation is not
    # until its speech model has downloaded, which can take minutes on the
    # first start; say so here, where a new user is looking, so the first
    # dictation does not look dead. The tray notice says when it is ready.
    # Plain disclosure, because capture started before this dialog opened and
    # the installer's pages do not mention it: what is captured, where it
    # stays, and the two ways to stop it, named as the tray menu names them.
    gui_theme.make_label(
        frame,
        "Capture is already running: your screen, clipboard and keyboard/mouse\n"
        "activity, stored on this PC. To pause screen capture: Ctrl+Shift+P, or\n"
        "the tray icon > Pause Capture. To stop everything: tray icon > Quit.",
        font=("Segoe UI", 9, "bold"), fg=gui_theme.TEXT,
    ).pack(pady=(0, 8))

    gui_theme.make_label(
        frame,
        "If voice dictation needs its speech model, it downloads now;\n"
        "a tray notice says when it is ready.",
        font=("Segoe UI", 9), fg=gui_theme.TEXT_MUTED,
    ).pack(pady=(0, 8))

    gui_theme.make_label(
        frame, network_notice(),
        font=("Segoe UI", 9), fg=gui_theme.TEXT,
        wraplength=460, justify="left",
    ).pack(pady=(0, 8))

    ac_notice = auto_context_notice()
    if ac_notice:
        gui_theme.make_label(
            frame, ac_notice,
            font=("Segoe UI", 9), fg=gui_theme.TEXT,
            wraplength=460, justify="left",
        ).pack(pady=(0, 8))

    def copy_mcp_config():
        """Put the Claude Code snippet on the clipboard, token included.

        Through clipboard_lock.copy_text, never pyperclip directly: this
        dialog can be open while the sight poller is reading the clipboard,
        and pyperclip.copy's EmptyClipboard frees handles the poller may be
        holding (0xC0000374, no traceback).
        """
        try:
            from contextpulse_core import mcp_auth
            from contextpulse_core.clipboard_lock import copy_text

            snippet = mcp_auth.config_snippet("claude-code")
        except Exception:
            logger.exception("Could not build the MCP config snippet")
            status_label.config(text="Could not read the token — see the log")
            return

        if copy_text(snippet, what="the MCP client config"):
            status_label.config(text="Copied — paste into ~/.claude.json")
        else:
            status_label.config(text="Clipboard busy — not copied. Try again.")

    status_label = gui_theme.make_label(
        frame, "", font=("Segoe UI", 8), fg=gui_theme.TEXT_MUTED,
    )

    btn_frame = tk.Frame(frame, bg=gui_theme.BG)
    btn_frame.pack(pady=(0, 5))

    # Get Started button
    def on_start():
        mark_first_run_complete()
        dlg.destroy()

    ttk.Button(
        btn_frame, text="Copy MCP config", style="Secondary.TButton",
        command=copy_mcp_config,
    ).pack(side="left", padx=(0, 10))

    ttk.Button(
        btn_frame, text="Get Started", style="Accent.TButton",
        command=on_start,
    ).pack(side="left")

    status_label.pack(pady=(5, 0))

    dlg.protocol("WM_DELETE_WINDOW", on_start)
    dlg.wait_window()
