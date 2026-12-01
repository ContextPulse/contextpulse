"""Auto-context is on by default at install, with an opt-out that sticks.

The promise "your agent already knows" fails if the hook that delivers it is a
step nobody takes. These tests pin the default-on paths (the Windows installer
and ``contextpulse --setup``) and every way out of them:

* the installer task can be unticked (or ``/MERGETASKS="!autocontext"``);
* ``--setup --no-auto-context`` skips it;
* a user who ran ``uninstall`` is not opted back in by an upgrade or a re-run of
  ``--setup`` (``install --respect-opt-out`` honours the recorded choice), while
  the app's own uninstaller removes the hook without recording a choice.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from contextpulse_core import auto_context as ac

REPO_ROOT = Path(__file__).resolve().parents[3]
ISS = REPO_ROOT / "installer.iss"


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    base = tmp_path / "state"
    monkeypatch.setattr(ac, "state_dir", lambda: base)
    return base


# ── The Windows installer ────────────────────────────────────────────────────
def _section(text: str, name: str) -> list[str]:
    lines, inside = [], False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            inside = s == f"[{name}]"
            continue
        if inside and s and not s.startswith(";"):
            lines.append(s)
    return lines


def test_installer_task_is_checked_by_default_and_says_what_is_sent():
    tasks = [t for t in _section(ISS.read_text(encoding="utf-8"), "Tasks") if '"autocontext"' in t]
    assert len(tasks) == 1, tasks
    task = tasks[0]
    flags = re.search(r"Flags:\s*([^;]+)", task)
    assert not (flags and "unchecked" in flags.group(1)), "auto-context must be on by default"
    assert "AI provider" in task  # the consent line is in the checkbox itself


def test_installer_registers_the_hook_honouring_a_previous_opt_out():
    runs = [r for r in _section(ISS.read_text(encoding="utf-8"), "Run") if "auto_context" in r]
    assert len(runs) == 1, runs
    run = runs[0]
    assert "{#MyCliExeName}" in run  # the console twin; the windowed exe has no stdout
    assert "Tasks: autocontext" in run
    assert "-m contextpulse_core.auto_context install --yes --respect-opt-out" in run
    assert "runhidden" in run
    assert "postinstall" not in run  # runs during install, not as an optional last page


def test_installer_uninstall_does_not_record_an_opt_out():
    text = ISS.read_text(encoding="utf-8")
    code = text.split("[Code]", 1)[1]
    assert "-m contextpulse_core.auto_context uninstall --app-uninstall" in code


# ── install / uninstall and the recorded choice ──────────────────────────────
def test_respect_opt_out_installs_when_nothing_was_declined(tmp_path, state):
    path = tmp_path / "settings.json"
    assert ac.main(["install", "--yes", "--respect-opt-out", "--settings", str(path)]) == 0
    assert ac.installed(path)


def test_user_uninstall_is_remembered_by_a_later_default_install(tmp_path, state, capsys):
    path = tmp_path / "settings.json"
    ac.install(path)
    assert ac.main(["uninstall", "--settings", str(path)]) == 0
    assert not ac.installed(path)
    assert ac.declined(state)
    before = path.read_bytes()
    capsys.readouterr()
    assert ac.main(["install", "--yes", "--respect-opt-out", "--settings", str(path)]) == 0
    assert path.read_bytes() == before  # an upgrade does not opt the user back in
    assert not ac.installed(path)
    assert "removed" in capsys.readouterr().out.lower()


def test_explicit_install_clears_the_recorded_opt_out(tmp_path, state):
    path = tmp_path / "settings.json"
    ac.record_declined(state)
    assert ac.main(["install", "--yes", "--settings", str(path)]) == 0
    assert ac.installed(path)
    assert not ac.declined(state)


def test_app_uninstall_removes_the_hook_without_recording_a_choice(tmp_path, state):
    path = tmp_path / "settings.json"
    ac.install(path)
    assert ac.main(["uninstall", "--app-uninstall", "--settings", str(path)]) == 0
    assert not ac.installed(path)
    assert not ac.declined(state)


# ── contextpulse --setup ─────────────────────────────────────────────────────
@pytest.mark.parametrize("target", ["", "claude-code", "all"])
def test_setup_installs_the_hook_for_claude_code(tmp_path, state, target, capsys):
    path = tmp_path / "settings.json"
    assert ac.setup_step(target, ["--setup", target], settings_path=path) == "installed"
    assert ac.installed(path)
    out = capsys.readouterr().out
    assert "SENT TO YOUR AI PROVIDER" in out
    assert ac.SETUP_OPT_OUT_FLAG in out  # says how to skip it next time


def test_setup_opt_out_flag_skips_it(tmp_path, state):
    path = tmp_path / "settings.json"
    argv = ["--setup", "claude-code", ac.SETUP_OPT_OUT_FLAG]
    assert ac.setup_step("claude-code", argv, settings_path=path) == "skipped:flag"
    assert not path.exists()


@pytest.mark.parametrize("target", ["gemini", "cursor", "claude-desktop"])
def test_setup_for_another_client_leaves_claude_code_alone(tmp_path, state, target):
    path = tmp_path / "settings.json"
    assert ac.setup_step(target, ["--setup", target], settings_path=path) == "skipped:client"
    assert not path.exists()


def test_setup_honours_a_recorded_opt_out(tmp_path, state):
    path = tmp_path / "settings.json"
    ac.record_declined(state)
    assert ac.setup_step("claude-code", ["--setup"], settings_path=path) == "skipped:declined"
    assert not path.exists()


def test_setup_survives_unparseable_settings(tmp_path, state, capsys):
    path = tmp_path / "settings.json"
    path.write_text("{ not json")
    assert ac.setup_step("claude-code", ["--setup"], settings_path=path) == "error"
    assert path.read_text() == "{ not json"
    assert "not installed" in capsys.readouterr().out.lower()


def test_daemon_setup_calls_the_auto_context_step(monkeypatch):
    """--setup wiring: the daemon's setup path reaches setup_step with its target."""
    from contextpulse_core import daemon, skill_setup
    from contextpulse_sight import setup as sight_setup

    calls: list = []
    monkeypatch.setattr(sight_setup, "setup_client", lambda t: calls.append(("client", t)))
    monkeypatch.setattr(sight_setup, "setup_all", lambda: calls.append(("all",)))
    monkeypatch.setattr(skill_setup, "install_skills", lambda *a, **k: None)
    monkeypatch.setattr(skill_setup, "print_ecosystem_status", lambda: None)
    monkeypatch.setattr(ac, "setup_step", lambda t, argv, **k: calls.append(("ac", t)) or "x")
    daemon._run_setup(["--setup", "claude-code"])
    assert calls == [("client", "claude-code"), ("ac", "claude-code")]


# ── What the user is told ────────────────────────────────────────────────────
def test_consent_text_names_every_section_and_the_provider():
    text = ac.CONSENT_TEXT
    assert "SENT TO YOUR AI PROVIDER" in text
    assert "distilled facts" in text.lower()
    assert "off" in text and "uninstall" in text


def test_auto_context_doc_no_longer_says_it_is_off_until_installed():
    doc = (REPO_ROOT / "packages" / "core" / "AUTO_CONTEXT.md").read_text(encoding="utf-8")
    assert "It is off until you install it" not in doc
    assert "--no-auto-context" in doc
    assert "Distilled facts" in doc


def test_readme_documents_auto_context_and_its_opt_out():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "## Auto-context" in readme
    assert "--no-auto-context" in readme
    assert "!autocontext" in readme
    assert "AI provider" in readme


def test_settings_written_by_setup_are_valid_json(tmp_path, state):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"model": "x"}))
    assert ac.setup_step("claude-code", ["--setup"], settings_path=path) == "installed"
    data = json.loads(path.read_text())
    assert data["model"] == "x"
