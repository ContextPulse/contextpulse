# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""The fact consolidator ships inside the package, so an installed build can run it.

Before 2026-12-01 it lived only in scripts/, which the Windows installer does not
carry: a stranger's install could never write a distilled fact, and every
facts_about/context_at answer was raw capture (cp-first-answer-has-no-facts).
contextpulse.spec collects every contextpulse_core submodule, so living in the
package is what puts it in ContextPulseCLI.exe.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]


def test_consolidator_is_a_core_submodule_with_main() -> None:
    mod = importlib.import_module("contextpulse_core.probe_consolidator")
    assert callable(mod.main)
    assert Path(mod.__file__).resolve() == (
        _ROOT / "packages" / "core" / "src" / "contextpulse_core" / "probe_consolidator.py"
    )


def test_spec_collects_core_submodules() -> None:
    spec = (_ROOT / "contextpulse.spec").read_text(encoding="utf-8")
    assert '"contextpulse_core",' in spec
    assert "collect_submodules(_pkg)" in spec


def test_script_path_delegates_to_package_main() -> None:
    shim = (_ROOT / "scripts" / "probe_consolidator.py").read_text(encoding="utf-8")
    assert "from contextpulse_core.probe_consolidator import main" in shim
    assert "def main" not in shim  # one implementation, not two


def test_module_runs_with_dash_m(tmp_path: Path) -> None:
    """The installed CLI runs modules as `ContextPulseCLI.exe -m <module>`."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        str(_ROOT / "packages" / p / "src") for p in ("core", "voice", "screen")
    )
    out = subprocess.run(
        [sys.executable, "-m", "contextpulse_core.probe_consolidator", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=tmp_path,
        timeout=60,
    )
    assert out.returncode == 0, out.stderr[-400:]
    assert "--hours" in out.stdout
