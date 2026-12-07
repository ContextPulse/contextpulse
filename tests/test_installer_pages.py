# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""The Windows installer shows only pages that ask the user something.

Target fn-cooper-setup-steps counts clicks from running the installer to a
first useful answer (scripts/install_smoke_test.ps1, Count-SetupSteps reads
installer.iss). Select Destination and Ready to Install asked nothing a
stranger needs: the install is per-user under %LOCALAPPDATA%, and the Ready
page only repeated the choices. The disclosure (what is captured, what leaves
the PC) and the Tasks page (auto-context and recall-tool opt-outs) carry consent
and must stay; since 2026-12-07 the disclosure sits on the Tasks page above the
choices instead of on an Information page of its own, which cost one more Next.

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


def test_installer_has_no_separate_information_page() -> None:
    assert _directive("InfoBeforeFile") is None


def _initialize_wizard() -> str:
    m = re.search(r"(?is)procedure\s+InitializeWizard\s*\(\s*\)\s*;(.*?)\nend;", _text())
    assert m, "installer.iss has no InitializeWizard procedure"
    return m.group(1)


def test_installer_carries_the_disclosure_without_installing_it() -> None:
    files = re.search(r"(?ims)^\[Files\]\s*$(.*?)(?=^\[)", _text())
    assert files, "installer.iss has no [Files] section"
    lines = [ln for ln in files.group(1).splitlines() if "installer-info-before.txt" in ln]
    assert len(lines) == 1, lines
    assert "dontcopy" in re.search(r"Flags:\s*([^;]+)", lines[0]).group(1).split()


def test_disclosure_is_shown_on_the_tasks_page_or_setup_stops() -> None:
    """The consent text sits on the page where the choices are made, and an
    unreadable file stops setup rather than showing an empty box."""
    body = _initialize_wizard()
    assert "ExtractTemporaryFile('installer-info-before.txt')" in body
    assert "LoadStringFromFile" in body and "RaiseException" in body
    assert "Parent := WizardForm.SelectTasksPage" in body
    assert "ReadOnly := True" in body
    # The choices stay below the text and keep the space down to the old bottom edge.
    assert "WizardForm.TasksList.Top :=" in body and "WizardForm.TasksList.Height :=" in body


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


def _launch_entry() -> str:
    run = re.search(r"(?ims)^\[Run\]\s*$(.*?)(?=^\[)", _text())
    assert run, "installer.iss has no [Run] section"
    lines = [ln for ln in run.group(1).splitlines() if r'"{app}\{#MyAppExeName}"' in ln]
    assert len(lines) == 1, lines
    return lines[0]


def test_installer_closes_without_a_finished_page() -> None:
    assert _directive("DisableFinishedPage") == "yes"


def test_installer_still_launches_the_app_without_the_finished_page() -> None:
    """Inno help, [Run] postinstall: it creates a checkbox on the Setup
    Completed page. With that page disabled there is no checkbox, so a
    postinstall launch would never run. The launch must be a plain entry."""
    flags = re.search(r"Flags:\s*([^;]+)", _launch_entry()).group(1).split()
    assert "postinstall" not in flags
    assert {"nowait", "skipifsilent", "runasoriginaluser"} <= set(flags)


def test_consent_page_does_not_say_the_daemon_never_starts_the_consolidator() -> None:
    """0.1.5 added a schedule the daemon runs, so 'the daemon never starts it' became false.

    Found by the 0.1.5 release review (pass 1, I1): this page is shown before install and
    is not a claims-ledger surface, so the claims gate could not see it.
    """
    page = (ISS.parent / "assets" / "installer-info-before.txt").read_text(encoding="utf-8")
    flat = " ".join(page.split()).lower()
    assert "never starts it" not in flat
    assert "off by default and runs only when you run it or turn on its schedule" in flat
