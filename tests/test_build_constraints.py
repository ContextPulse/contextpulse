# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Jerard Ventures LLC
"""scripts/build_constraints.py pins the Windows build to known-good versions.

Two of the three install-breaking bugs found on 2026-11-29 came from a fresh
build resolving newer packages than the venv the release was built from (PyAV
19.0.2 vs 17.0.0). The constraints file freezes the known-good set; --check
refuses a build venv that has drifted from it.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "scripts" / "build_constraints.py"
_spec = importlib.util.spec_from_file_location("build_constraints_under_test", _SCRIPT)
bc = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = bc
_spec.loader.exec_module(bc)

REAL_FILE = _ROOT / "constraints-windows-build.txt"


def test_canonicalize_matches_pep503() -> None:
    assert bc.canonicalize("Huggingface_Hub") == "huggingface-hub"
    assert bc.canonicalize("pyinstaller.hooks__contrib") == "pyinstaller-hooks-contrib"


def test_render_skips_local_and_tooling_and_sorts() -> None:
    dists = [
        ("numpy", "2.5.4", False),
        ("av", "17.0.0", False),
        ("contextpulse-core", "0.1.2", True),
        ("pip", "26.1.1", False),
        ("some-local-thing", "1.0", True),
    ]
    text = bc.render(dists, header="# hdr")
    lines = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
    assert lines == ["av==17.0.0", "numpy==2.5.4"]


def test_parse_reads_pins_and_ignores_comments() -> None:
    pins = bc.parse("# c\n\nAv==17.0.0  # known good\nhuggingface_hub==1.7.2\n")
    assert pins == {"av": "17.0.0", "huggingface-hub": "1.7.2"}


def test_parse_refuses_a_line_that_is_not_an_exact_pin() -> None:
    with pytest.raises(ValueError, match="av>=17"):
        bc.parse("av>=17\n")


def test_check_reports_drift_and_ignores_uninstalled_pins() -> None:
    pins = {"av": "17.0.0", "numpy": "2.5.4", "torch": "2.0"}
    installed = {"av": "19.0.2", "numpy": "2.5.4"}
    assert bc.check(pins, installed) == ["av: installed 19.0.2, pinned 17.0.0"]


def test_check_passes_when_everything_matches() -> None:
    assert bc.check({"av": "17.0.0"}, {"av": "17.0.0", "extra": "1"}) == []


def test_check_refuses_an_empty_pin_file() -> None:
    with pytest.raises(ValueError, match="no pins"):
        bc.check({}, {"av": "17.0.0"})


def test_real_constraints_file_pins_the_known_good_versions() -> None:
    """The shipped file, not a fixture: the versions the 0.1.2 installer used."""
    pins = bc.parse(REAL_FILE.read_text(encoding="utf-8"))
    assert pins["av"] == "17.0.0"
    assert pins["ctranslate2"] == "4.7.1"
    assert pins["onnxruntime"] == "1.31.0"
    assert pins["pyinstaller"] == "6.19.0"
    assert not any(name.startswith("contextpulse") for name in pins)
    assert "pip" not in pins
