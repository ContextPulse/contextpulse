# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""The welcome dialog says whether the Claude Code auto-context hook is on and how to change it.

The installer registers the hook by default, so a first-run user must be told it
is on and how to turn it off; one who unticked it must not be told it is on.
"""

from pathlib import Path
from unittest.mock import patch

from contextpulse_core import first_run


def _notice(installed: bool) -> str:
    with patch("contextpulse_core.auto_context.installed", return_value=installed), \
         patch("contextpulse_core.auto_context.cli_invocation", return_value='"C:/CP/ContextPulseCLI.exe" -m contextpulse_core.auto_context'):
        return first_run.auto_context_notice(Path("unused-settings.json"))


def test_notice_when_hook_installed_says_on_and_how_to_turn_off():
    text = _notice(True)
    assert "auto-context is on" in text
    assert '"C:/CP/ContextPulseCLI.exe" -m contextpulse_core.auto_context uninstall' in text
    assert "install\n" not in text and not text.rstrip().endswith(" install")


def test_notice_when_hook_absent_says_off_and_how_to_turn_on():
    text = _notice(False)
    assert "auto-context is off" in text
    assert "auto-context is on" not in text
    assert text.rstrip().endswith("-m contextpulse_core.auto_context install")


def test_notice_survives_status_check_failure():
    with patch("contextpulse_core.auto_context.installed", side_effect=OSError("locked")):
        text = first_run.auto_context_notice(Path("unused-settings.json"))
    assert text == ""
