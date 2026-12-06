# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""Saving Settings must not undo a change made elsewhere while it was open.

The defect (0.1.5 review pass 3, action cp-settings-save-overwrites-fact-schedule):
save_and_close started from the dict load_config() returned when the dialog
OPENED and wrote the whole of it back. The tray's "Distil facts" toggle writes
facts_schedule_hours straight into config.json. So: open Settings with the
schedule on, turn it off in the tray, press Save -- and the stale "on" was
written back, which re-enables sending captured text to Claude without the
user asking for it.

These tests drive the real sequence through the real closure: the dialog is
built by _build_and_run() (tkinter is a MagicMock in this package's conftest,
so the Vars and the Save button are replaced by small stubs that hold values
and record the command), the tray toggle is the real fact_schedule.set_hours(),
and Save is the real save_and_close the button was wired to.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from contextpulse_core import config as cfg
from contextpulse_core import fact_schedule as fs
from contextpulse_core import settings


class _Var:
    """A tk Var that holds what it was seeded with, like the real one."""

    def __init__(self, master=None, value=None):
        self._value = value

    def get(self):
        return self._value

    def set(self, value):
        self._value = value

    def trace_add(self, *args, **kwargs):
        pass


class _RecordingButton:
    instances: list[_RecordingButton] = []

    def __init__(self, parent=None, text="", command=None, **kwargs):
        self.text = text
        self.command = command
        _RecordingButton.instances.append(self)

    def pack(self, *args, **kwargs):
        pass

    def grid(self, *args, **kwargs):
        pass

    def configure(self, *args, **kwargs):
        pass

    config = configure


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config.json"
    monkeypatch.setattr(cfg, "CONFIG_FILE", path)
    monkeypatch.setattr(cfg, "APPDATA_DIR", tmp_path)
    # Replace the module REFERENCES settings holds, with fresh fakes per test.
    # Never setattr on the shared tkinter mock from conftest: since pytest
    # 9.2.0, monkeypatch's undo deletes an attribute that was not in the
    # target's own __dict__, and deleting from a MagicMock marks the name
    # deleted for every later test (reproduced: 9.0.2 passes, 9.2.0 raises
    # "has no attribute 'Button'" in the next test). And conftest binds widget
    # names to the MagicMock CLASS, so tk.Canvas(dlg) would spec a Mock on a
    # Mock; plain factories returning a fresh MagicMock build the dialog.
    fake_tk = MagicMock()
    for name in ("Tk", "Toplevel", "Frame", "Label", "Button", "Entry", "Text",
                 "Scale", "OptionMenu", "Canvas", "Scrollbar", "Spinbox"):
        setattr(fake_tk, name, lambda *a, **k: MagicMock())
    for name in ("StringVar", "IntVar", "BooleanVar"):
        setattr(fake_tk, name, _Var)
    fake_ttk = MagicMock()
    fake_ttk.Button = _RecordingButton
    _RecordingButton.instances = []
    monkeypatch.setattr(settings, "tk", fake_tk)
    monkeypatch.setattr(settings, "ttk", fake_ttk)
    monkeypatch.setattr(settings, "messagebox", MagicMock())
    # The dialog also builds a theme, reads the MCP token and the clipboard
    # lock; none of that is under test, and the token read must not touch the
    # real per-user token file.
    monkeypatch.setattr(settings, "gui_theme", MagicMock())
    monkeypatch.setattr(settings, "mcp_auth", MagicMock())
    monkeypatch.setattr(settings, "clipboard_lock", MagicMock())
    cfg.clear_config_cache()
    yield path
    cfg.clear_config_cache()


def _open_settings_and_get_save():
    """Build the dialog the way show_settings() does; return its Save command."""
    settings._build_and_run()
    saves = [b.command for b in _RecordingButton.instances if b.text == "Save & Close"]
    assert len(saves) == 1, [b.text for b in _RecordingButton.instances]
    return saves[0]


def _on_disk(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_tray_turning_facts_off_survives_a_settings_save(config_file: Path) -> None:
    config_file.write_text(json.dumps({fs.CONFIG_KEY: 6}), encoding="utf-8")
    cfg.clear_config_cache()

    save = _open_settings_and_get_save()  # Settings opens, sees 6
    assert fs.set_hours(0) is True  # tray: turn distilling off
    save()  # Settings: Save & Close

    assert _on_disk(config_file).get(fs.CONFIG_KEY, 0) == 0
    cfg.clear_config_cache()
    assert cfg.load_config()[fs.CONFIG_KEY] == 0


def test_tray_turning_facts_on_survives_a_settings_save(config_file: Path) -> None:
    """The other direction: Save must not silently switch it back off either."""
    config_file.write_text(json.dumps({}), encoding="utf-8")
    cfg.clear_config_cache()

    save = _open_settings_and_get_save()
    assert fs.set_hours(fs.TRAY_HOURS) is True
    save()

    assert _on_disk(config_file)[fs.CONFIG_KEY] == fs.TRAY_HOURS


def test_save_still_writes_the_dialogs_own_fields(config_file: Path) -> None:
    """Positive control: the merge must not make Save a no-op."""
    config_file.write_text(json.dumps({fs.CONFIG_KEY: 6}), encoding="utf-8")
    cfg.clear_config_cache()

    settings_vars: list[_Var] = []
    original = settings.tk.IntVar

    def capture(master=None, value=None):
        var = original(master=master, value=value)
        settings_vars.append(var)
        return var

    settings.tk.IntVar = capture
    try:
        save = _open_settings_and_get_save()
    finally:
        settings.tk.IntVar = original
    quality = [v for v in settings_vars if v.get() == cfg._DEFAULTS["jpeg_quality"]]
    assert quality, "jpeg_quality IntVar not found"
    quality[0].set(55)
    fs.set_hours(0)
    save()

    on_disk = _on_disk(config_file)
    assert on_disk["jpeg_quality"] == 55
    assert on_disk.get(fs.CONFIG_KEY, 0) == 0


def test_save_keeps_unknown_keys_written_after_open(config_file: Path) -> None:
    """Any key another writer adds while the dialog is open must survive Save."""
    config_file.write_text(json.dumps({}), encoding="utf-8")
    cfg.clear_config_cache()

    save = _open_settings_and_get_save()
    config_file.write_text(json.dumps({"some_future_key": "kept"}), encoding="utf-8")
    save()

    assert _on_disk(config_file)["some_future_key"] == "kept"


def test_env_override_is_not_copied_into_the_file(
    config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A schedule supplied for one run by CONTEXTPULSE_FACTS_SCHEDULE_HOURS must
    not become a permanent setting just because the user pressed Save."""
    monkeypatch.setenv(cfg._ENV_MAP[fs.CONFIG_KEY], "6")
    config_file.write_text(json.dumps({}), encoding="utf-8")
    cfg.clear_config_cache()
    assert cfg.load_config()[fs.CONFIG_KEY] == 6  # the env var is in effect

    save = _open_settings_and_get_save()
    save()

    assert fs.CONFIG_KEY not in _on_disk(config_file)


def test_unreadable_config_is_left_alone_and_the_dialog_stays_open(config_file: Path) -> None:
    """Save must not replace a file it could not parse with a partial copy."""
    config_file.write_text(json.dumps({}), encoding="utf-8")
    cfg.clear_config_cache()
    save = _open_settings_and_get_save()
    config_file.write_text("[1, 2", encoding="utf-8")
    settings.messagebox.showerror.reset_mock()

    save()

    assert config_file.read_text(encoding="utf-8") == "[1, 2"
    assert settings.messagebox.showerror.called
