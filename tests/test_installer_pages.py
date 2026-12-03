# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""The Windows installer shows only pages that ask the user something.

Target fn-cooper-setup-steps counts clicks from running the installer to a
first useful answer (scripts/install_smoke_test.ps1, Count-SetupSteps reads
installer.iss). Select Destination and Ready to Install asked nothing a
stranger needs: the install is per-user under %LOCALAPPDATA%, and the Ready
page only repeated the choices. The Information page (what is captured) and
the Tasks page (auto-context opt-out) carry consent and must stay.

Inno Setup help, DisableReadyPage: "Setting this to yes does not
automatically change the caption of the Next button on the new last
pre-installation wizard page to Install. You must do so manually instead."
"""

from __future__ import annotations

import re
from pathlib import Path

ISS = Path(__file__).resolve().parents[1] / "installer.iss"


def _text() -> str:
    return ISS.read_text(encoding="utf-8")


def _directive(name: str) -> str | None:
    m = re.search(rf"(?im)^\s*{name}\s*=\s*(\S+)", _text())
    return m.group(1).lower() if m else None


def test_installer_skips_the_destination_page() -> None:
    assert _directive("DisableDirPage") == "yes"


def test_installer_skips_the_ready_page() -> None:
    assert _directive("DisableReadyPage") == "yes"


def test_installer_keeps_the_capture_disclosure_page() -> None:
    assert _directive("InfoBeforeFile") == r"assets\installer-info-before.txt".lower()


def test_installer_keeps_the_auto_context_opt_out_task() -> None:
    text = _text()
    assert re.search(r"(?im)^\[Tasks\]", text)
    assert re.search(r'(?im)^\s*Name:\s*"autocontext"', text)


def test_tasks_page_button_reads_install() -> None:
    """With the Ready page gone, Tasks is the last page before installing."""
    text = _text()
    m = re.search(r"(?is)procedure\s+CurPageChanged\s*\(.*?\)\s*;(.*?)\nend;", text)
    assert m, "installer.iss has no CurPageChanged procedure"
    body = m.group(1)
    assert "wpSelectTasks" in body
    assert "msgButtonInstall" in body
    assert "wpFinished" in body and "msgButtonFinish" in body
