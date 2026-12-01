"""Tests for contextpulse_core.auto_context: the "agent already knows" Claude Code hook.

Each guarantee in the module docstring has a test here: current screen, project
scoping, redaction, blocklist (no fallback to the previous window), excluded and
self apps, the token cap, no repeats within a session, fail-open with one log row,
the deadline, the off switches, the tier switch and install/uninstall.

The store is built with the real schemas (ActivityDB for activity, the spine's
_SCHEMA_SQL for events), never a hand-written copy of them.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from contextpulse_core import auto_context as ac
from contextpulse_core.spine.bus import _SCHEMA_SQL
from contextpulse_core.testing import isolated_config  # noqa: F401

# A key shape redact.py removes; assembled so no scanner sees a literal key in source.
SECRET = "sk-ant-api03-" + "Q" * 24 + "x7" * 20
NOW = 1_800_000_000.0


class Store:
    def __init__(self, path: Path) -> None:
        from contextpulse_sight.activity import ActivityDB

        db = ActivityDB(path)
        db.close()
        conn = sqlite3.connect(path)
        conn.executescript(_SCHEMA_SQL)
        conn.commit()
        conn.close()
        self.path = path

    def window(self, ago: float, title: str, app: str, ocr: str | None = None) -> None:
        conn = sqlite3.connect(self.path)
        conn.execute(
            "INSERT INTO activity (timestamp, window_title, app_name, ocr_text) VALUES (?,?,?,?)",
            (NOW - ago, title, app, ocr),
        )
        conn.commit()
        conn.close()

    def event(
        self, ago: float, modality: str, etype: str, payload: dict, app: str = "", title: str = ""
    ) -> None:
        conn = sqlite3.connect(self.path)
        conn.execute(
            "INSERT INTO events (event_id, timestamp, modality, event_type, app_name, window_title, payload) "
            "VALUES (?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, NOW - ago, modality, etype, app, title, json.dumps(payload)),
        )
        conn.commit()
        conn.close()

    def dictation(self, ago: float, text: str, app: str = "Code.exe") -> None:
        self.event(ago, "voice", "transcription", {"transcript": text}, app=app)

    def copy(self, ago: float, text: str, source_app: str = "chrome.exe") -> None:
        self.event(ago, "clipboard", "clipboard_change", {"text": text, "source_app": source_app})


@pytest.fixture(autouse=True)
def _young_process(monkeypatch):
    """In-process tests run inside pytest, whose own age passes EMIT_BUDGET_S within
    seconds; the 'late' guard is about the hook's process, so pin it young here.
    test_late_process_emits_nothing overrides this; the subprocess tests use the real one."""
    monkeypatch.setattr(ac, "process_age_s", lambda: 0.1)


@pytest.fixture
def store(tmp_path, isolated_config) -> Store:  # noqa: F811
    return Store(tmp_path / "activity.db")


def settings(**kw) -> ac.Settings:
    base = dict(
        self_apps={"claude.exe", "windowsterminal.exe"},
        skip_entrypoints={"sdk-cli"},
        projects_root=None,
    )
    base.update(kw)
    return ac.Settings(**base)


def collect(store: Store, names=("ContextPulse",), **kw):
    return ac.collect(store.path, now=NOW, settings=settings(**kw), project_names=list(names))


# ── Screen now ───────────────────────────────────────────────────────────────
def test_screen_now_is_latest_non_self_window_with_its_ocr(store):
    store.window(300, "Old window", "notepad.exe", "old text")
    store.window(40, "Stripe Dashboard - Chrome", "chrome.exe", "Payments  overview\n balance 120")
    store.window(5, "claude", "claude.exe", "the session itself")
    screen, _ = collect(store)
    assert screen is not None
    assert "chrome.exe: Stripe Dashboard - Chrome" in screen.text
    assert "On screen: <<<Payments overview balance 120>>>" in screen.text
    assert "the session itself" not in screen.text and "Old window" not in screen.text


def test_screen_now_uses_newest_ocr_of_same_window_when_latest_row_has_none(store):
    store.window(60, "Spec.docx - Word", "WINWORD.EXE", "Section 3 rollout plan")
    store.window(10, "Spec.docx - Word", "WINWORD.EXE", None)
    screen, _ = collect(store)
    assert "Section 3 rollout plan" in screen.text


def test_screen_now_redacts_ocr_and_title(store):
    store.window(20, f"key {SECRET}", "chrome.exe", f"token is {SECRET} ok")
    screen, _ = collect(store)
    assert SECRET not in screen.text
    assert "token is" in screen.text


def test_blocked_current_window_suppresses_screen_and_does_not_fall_back(store):
    store.window(60, "Quarterly plan - Docs", "chrome.exe", "safe text")
    store.window(10, "1Password - Personal vault", "1Password.exe", "bank login 1234")
    screen, _ = collect(store)
    assert screen is None, "a private window must not be replaced by the one before it"


def test_ocr_matching_blocklist_is_withheld_but_window_line_stays(store):
    # A password manager in a browser tab titled after its vault: title passes, text must not.
    store.window(10, "PERSONAL", "chrome.exe", "my.1password.com  Search in Family vault  bank pin")
    screen, _ = collect(store)
    assert "chrome.exe: PERSONAL" in screen.text
    assert "bank pin" not in screen.text and "withheld" in screen.text


def test_dictation_or_copy_matching_blocklist_is_skipped(store):
    store.dictation(20, "ContextPulse open 1Password and read the code")
    store.copy(10, "ContextPulse Verification code 448812")
    _, recent = collect(store)
    assert recent == []


def test_event_without_text_is_not_rendered_as_none(store):
    store.event(10, "voice", "transcription", {"transcript": None, "text": "ContextPulse"})
    _, recent = collect(store)
    assert recent == []


def test_excluded_app_suppresses_screen(store):
    store.window(10, "Inbox", "outlook.exe", "mail text")
    screen, _ = collect(store, exclude_apps={"outlook.exe"})
    assert screen is None


def test_stale_screen_is_not_now(store):
    store.window(4000, "Long ago", "chrome.exe", "text")
    screen, _ = collect(store, screen_max_age_s=600)
    assert screen is None


def test_ocr_excerpt_is_clipped(store):
    store.window(10, "Doc", "chrome.exe", "word " * 1000)
    screen, _ = collect(store, ocr_chars=100)
    excerpt = screen.text.split("On screen: <<<", 1)[1].rsplit(">>>", 1)[0]
    assert len(excerpt) <= 100 and excerpt.endswith("...")


# ── Recent activity scoped to the project ────────────────────────────────────
def test_recent_keeps_only_items_naming_the_project(store):
    store.window(120, "auto_context.py - ContextPulse - Visual Studio Code", "Code.exe")
    store.window(100, "budget.xlsx - Excel", "EXCEL.EXE")
    store.window(90, "OtherProject - notes", "notepad.exe")
    store.dictation(80, "the contextpulse hook should cap tokens")
    store.dictation(70, "buy milk on the way home")
    store.copy(60, "https://github.com/ContextPulse/contextpulse/pull/41")
    _, recent = collect(store)
    texts = "\n".join(i.text for i in recent)
    assert "auto_context.py - ContextPulse" in texts
    assert "contextpulse hook should cap tokens" in texts
    assert "ContextPulse/contextpulse/pull/41" in texts
    assert "budget.xlsx" not in texts and "OtherProject" not in texts and "milk" not in texts
    assert [i.ts for i in recent] == sorted((i.ts for i in recent), reverse=True)


def test_project_match_is_whole_word(store):
    store.window(30, "ContextPulseExtras - README", "Code.exe")
    _, recent = collect(store)
    assert recent == []


def test_recent_skips_self_apps_blocked_and_excluded(store):
    store.dictation(50, "ContextPulse prompt dictated into the agent", app="claude.exe")
    store.window(40, "ContextPulse - 1Password", "chrome.exe")
    store.copy(30, "ContextPulse pricing notes", source_app="secretapp.exe")
    store.window(20, "ContextPulse - wiki", "notion.exe")
    _, recent = collect(store, exclude_apps={"secretapp.exe", "notion.exe"})
    assert recent == []


def test_recent_redacts_clipboard_and_dictation(store):
    store.copy(30, f"ContextPulse deploy key {SECRET}")
    store.dictation(20, f"ContextPulse use {SECRET} for the test")
    _, recent = collect(store)
    assert len(recent) == 2
    assert all(SECRET not in i.text for i in recent)


def test_recent_window_older_than_minutes_is_dropped(store):
    store.window(20 * 60, "ContextPulse - old", "Code.exe")
    store.window(60, "ContextPulse - new", "Code.exe")
    _, recent = collect(store, minutes=15)
    assert [i.text.split("window: ")[1] for i in recent] == ["Code.exe: ContextPulse - new"]


def test_repeated_window_rows_collapse_to_one_line(store):
    for ago in (100, 95, 90, 85):
        store.window(ago, "ContextPulse - spec.md", "Code.exe")
    _, recent = collect(store)
    assert len(recent) == 1


def test_no_project_means_no_recent_section(store):
    store.window(60, "ContextPulse - x", "Code.exe")
    _, recent = collect(store, names=())
    assert recent == []


# ── Block: cap and no repeats ────────────────────────────────────────────────
def _many(store: Store, n: int = 40) -> None:
    store.window(5, "Doc", "chrome.exe", "lorem ipsum " * 200)
    for k in range(n):
        store.dictation(10 + k, f"ContextPulse note number {k} " + "detail " * 20)


@pytest.mark.parametrize("cap", [80, 150, 600])
def test_block_never_exceeds_token_cap(store, cap):
    _many(store)
    screen, recent = collect(store)
    block = ac.build_block(screen, recent, project="ContextPulse", token_cap=cap, max_lines=50)
    assert block is not None
    assert block.tokens <= cap
    assert block.text.startswith(ac.HEADER)


def test_block_drops_ocr_excerpt_before_dropping_the_screen_line(store):
    store.window(5, "Doc title", "chrome.exe", "lorem " * 500)
    screen, _ = collect(store, ocr_chars=2000)
    block = ac.build_block(screen, [], project=None, token_cap=120, max_lines=10)
    assert "Screen now" in block.text and "On screen" not in block.text


def test_block_respects_max_lines(store):
    _many(store, 12)
    screen, recent = collect(store)
    block = ac.build_block(None, recent, project="ContextPulse", token_cap=5000, max_lines=3)
    assert block.sources == {"dictation": 3}


def test_block_skips_already_injected_and_none_when_nothing_new(store):
    store.window(5, "Doc", "chrome.exe", "text")
    store.dictation(30, "ContextPulse first note")
    screen, recent = collect(store)
    first = ac.build_block(screen, recent, project="ContextPulse", token_cap=600, max_lines=10)
    assert (
        ac.build_block(
            screen,
            recent,
            project="ContextPulse",
            token_cap=600,
            max_lines=10,
            exclude_keys=first.keys,
        )
        is None
    )
    store.dictation(1, "ContextPulse second note")
    screen, recent = collect(store)
    again = ac.build_block(
        screen, recent, project="ContextPulse", token_cap=600, max_lines=10, exclude_keys=first.keys
    )
    assert (
        "second note" in again.text
        and "first note" not in again.text
        and "Screen now" not in again.text
    )


def test_empty_store_gives_no_block(store):
    screen, recent = collect(store)
    assert (
        ac.build_block(screen, recent, project="ContextPulse", token_cap=600, max_lines=10) is None
    )


# ── Project from cwd ─────────────────────────────────────────────────────────
def test_project_is_first_folder_under_root_and_ignores_prose_aliases(tmp_path):
    proj = tmp_path / "Projects" / "Voicey"
    (proj / "src").mkdir(parents=True)
    # The registry's alias regex would read "was the" here as an alias "the".
    (proj / "PROJECT_CONTEXT.md").write_text("# Voicey\n\n## Overview\nIt was the dictation app.\n")
    assert ac.project_for_cwd(str(proj / "src"), tmp_path / "Projects") == ("Voicey", ["Voicey"])


def test_project_hub_is_none(tmp_path):
    (tmp_path / "Projects").mkdir()
    assert ac.project_for_cwd(str(tmp_path / "Projects"), tmp_path / "Projects") == (None, [])


def test_project_falls_back_to_folder_under_root_then_git_root(tmp_path):
    root = tmp_path / "Projects"
    (root / "NoContext" / "a").mkdir(parents=True)
    assert ac.project_for_cwd(str(root / "NoContext" / "a"), root)[0] == "NoContext"
    repo = tmp_path / "elsewhere" / "myrepo"
    (repo / ".git").mkdir(parents=True)
    (repo / "pkg").mkdir()
    assert ac.project_for_cwd(str(repo / "pkg"), root)[0] == "myrepo"


def test_project_empty_cwd():
    assert ac.project_for_cwd("", None) == (None, [])


# ── The hook: outcomes, logging, fail-open ───────────────────────────────────
def _payload(event="UserPromptSubmit", prompt="fix the cap", cwd="", sid="s1"):
    return {"hook_event_name": event, "session_id": sid, "cwd": cwd, "prompt": prompt}


def _rows(base: Path) -> list[dict]:
    path = base / "injections.jsonl"
    return (
        [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
        if path.exists()
        else []
    )


def _hook(store, base, payload, env=None, **kw):
    out = io.StringIO()
    kw.setdefault("settings", settings())
    kw.setdefault("clock", lambda: NOW)
    outcome = ac.run_hook(
        payload, env or {"CLAUDE_CODE_ENTRYPOINT": "cli"}, db=store.path, base=base, out=out, **kw
    )
    return outcome, out.getvalue()


def test_hook_injects_logs_and_then_does_not_repeat(store, tmp_path):
    root = tmp_path / "Projects"
    (root / "ContextPulse").mkdir(parents=True)
    store.window(10, "Doc - Chrome", "chrome.exe", "hello world")
    store.dictation(30, "ContextPulse token cap idea")
    base = tmp_path / "state"
    st = settings(projects_root=root)
    payload = _payload(cwd=str(root / "ContextPulse"))
    outcome, out = _hook(store, base, payload, settings=st)
    assert outcome == "injected"
    emitted = json.loads(out)
    ctx = emitted["hookSpecificOutput"]["additionalContext"]
    assert emitted["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "hello world" in ctx and "token cap idea" in ctx
    row = _rows(base)[-1]
    assert row["outcome"] == "injected" and row["text"] == ctx
    assert row["tokens"] == ac.estimate_tokens(ctx) and row["chars"] == len(ctx)
    assert row["sources"] == {"screen": 1, "dictation": 1}
    assert row["project"] == "ContextPulse" and len(row["prompt_sha"]) == 16
    assert "fix the cap" not in json.dumps(row), "the prompt itself is never logged"
    outcome2, out2 = _hook(store, base, payload, settings=st)
    assert (outcome2, out2) == ("none", "")
    outcome3, _ = _hook(
        store, base, _payload(sid="other", cwd=str(root / "ContextPulse")), settings=st
    )
    assert outcome3 == "injected", "another session starts fresh"


def test_session_state_prunes_old_sessions_only(tmp_path):
    base = tmp_path / "s"
    ac.remember_keys(base, "old", ["a"], time.time())
    old_file = base / "sessions" / "old.json"
    stale = time.time() - ac.SESSION_STATE_MAX_AGE_S - 60
    os.utime(old_file, (stale, stale))
    ac.remember_keys(base, "new", ["b"], time.time())
    assert not old_file.exists()
    assert ac.seen_keys(base, "new") == {"b"}
    ac.remember_keys(base, "new", ["c"], time.time())
    assert ac.seen_keys(base, "new") == {"b", "c"}


def test_session_start_event_is_handled(store, tmp_path):
    store.window(10, "Doc", "chrome.exe", "x")
    outcome, out = _hook(store, tmp_path / "s", _payload(event="SessionStart", prompt=""))
    assert outcome == "injected"
    assert json.loads(out)["hookSpecificOutput"]["hookEventName"] == "SessionStart"


def test_wrapper_prompt_and_unknown_event_inject_nothing(store, tmp_path):
    store.window(10, "Doc", "chrome.exe", "x")
    assert _hook(store, tmp_path / "s", _payload(prompt="<command-name>/clear</command-name>")) == (
        "none",
        "",
    )
    assert _hook(store, tmp_path / "s", _payload(event="Stop")) == ("ignored", "")


def test_corrupt_store_fails_open_with_one_log_row(store, tmp_path):
    store.path.write_bytes(b"this is not sqlite" * 100)
    for side in ("-wal", "-shm"):
        Path(str(store.path) + side).unlink(missing_ok=True)
    base = tmp_path / "s"
    outcome, out = _hook(store, base, _payload())
    assert (outcome, out) == ("none", "")
    rows = _rows(base)
    assert len(rows) == 1 and rows[0]["outcome"] == "none"
    assert "DatabaseError" in rows[0]["activity_error"]


def test_missing_store_fails_open(tmp_path):
    out = io.StringIO()
    outcome = ac.run_hook(
        _payload(), {}, settings=settings(), db=tmp_path / "nope.db", base=tmp_path / "s", out=out
    )
    assert outcome == "none" and out.getvalue() == ""
    rows = _rows(tmp_path / "s")
    assert "FileNotFoundError" in rows[-1]["activity_error"]


def test_deadline_fails_open(store, tmp_path, monkeypatch):
    def slow(*a, **k):
        time.sleep(2)

    monkeypatch.setattr(ac, "evaluate", slow)
    started = time.perf_counter()
    outcome, out = _hook(store, tmp_path / "s", _payload(), settings=settings(deadline_s=0.1))
    assert (outcome, out) == ("timeout", "")
    assert time.perf_counter() - started < 1.0


def test_late_process_emits_nothing(store, tmp_path, monkeypatch):
    store.window(10, "Doc", "chrome.exe", "x")
    monkeypatch.setattr(ac, "process_age_s", lambda: ac.EMIT_BUDGET_S + 1)
    assert _hook(store, tmp_path / "s", _payload()) == ("late", "")


@pytest.mark.parametrize(
    ("env", "st", "expected"),
    [
        ({"CONTEXTPULSE_AUTO_CONTEXT": "0"}, {}, "off"),
        ({}, {"enabled": False}, "off"),
        ({"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}, {}, "skip:headless"),
    ],
)
def test_off_switches_and_headless(store, tmp_path, env, st, expected):
    store.window(10, "Doc", "chrome.exe", "x")
    assert _hook(store, tmp_path / "s", _payload(), env=env, settings=settings(**st)) == (
        expected,
        "",
    )


def test_headless_force_override(store, tmp_path):
    store.window(10, "Doc", "chrome.exe", "x")
    env = {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli", "CONTEXTPULSE_AUTO_CONTEXT_FORCE": "1"}
    assert _hook(store, tmp_path / "s", _payload(), env=env)[0] == "injected"


def test_free_tier_by_default_and_tier_switch(store, tmp_path, monkeypatch):
    store.window(10, "Doc", "chrome.exe", "x")
    assert ac.REQUIRES_PRO is False, "the tier decision: works on the free tier"
    monkeypatch.setattr(ac, "REQUIRES_PRO", True)
    assert _hook(store, tmp_path / "s", _payload(), pro_check=lambda: False) == ("skip:tier", "")
    assert _hook(store, tmp_path / "s2", _payload(), pro_check=lambda: True)[0] == "injected"


def test_store_is_opened_read_only(store, tmp_path):
    store.window(10, "Doc", "chrome.exe", "x")
    before = store.path.read_bytes()
    _hook(store, tmp_path / "s", _payload())
    assert store.path.read_bytes() == before
    conn = ac._connect_ro(store.path)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM activity")
    conn.close()


def test_settings_read_from_config_json(isolated_config):  # noqa: F811
    appdata, cfg_file = isolated_config
    appdata.mkdir(parents=True)
    cfg_file.write_text(
        json.dumps({"auto_context_token_cap": 300, "auto_context_exclude_apps": ["Slack.exe"]})
    )
    st = ac.load_settings()
    assert st.token_cap == 300 and st.exclude_apps == {"slack.exe"} and st.enabled is True


def test_settings_bad_values_fall_back(isolated_config):  # noqa: F811
    appdata, cfg_file = isolated_config
    appdata.mkdir(parents=True)
    cfg_file.write_text(
        json.dumps({"auto_context_token_cap": "lots", "auto_context_self_apps": "x"})
    )
    st = ac.load_settings()
    assert st.token_cap == 600 and "claude.exe" in st.self_apps


# ── Install / uninstall ──────────────────────────────────────────────────────
def test_install_preserves_other_hooks_and_is_idempotent(tmp_path):
    path = tmp_path / "settings.json"
    other = {"type": "command", "command": "python other.py"}
    path.write_text(json.dumps({"model": "x", "hooks": {"UserPromptSubmit": [{"hooks": [other]}]}}))
    assert ac.install(path, python="C:/py/python.exe") is True
    data = json.loads(path.read_text())
    assert data["model"] == "x"
    ups = data["hooks"]["UserPromptSubmit"]
    assert ups[0]["hooks"] == [other]
    assert (
        ups[1]["hooks"][0]["command"] == '"C:/py/python.exe" -m contextpulse_core.auto_context hook'
    )
    assert ups[1]["hooks"][0]["timeout"] == ac.HOOK_TIMEOUT_S
    assert len(data["hooks"]["SessionStart"]) == 1
    assert ac.installed(path)
    assert ac.install(path, python="C:/py/python.exe") is False
    assert len(json.loads(path.read_text())["hooks"]["UserPromptSubmit"]) == 2


def test_uninstall_removes_only_ours(tmp_path):
    path = tmp_path / "settings.json"
    other = {"type": "command", "command": "python other.py"}
    path.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [other]}]}}))
    ac.install(path)
    assert ac.uninstall(path) is True
    data = json.loads(path.read_text())
    assert data["hooks"] == {"UserPromptSubmit": [{"hooks": [other]}]}
    assert not ac.installed(path)
    assert ac.uninstall(path) is False


def test_install_refuses_unparseable_settings(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{ not json")
    with pytest.raises(ValueError):
        ac.install(path)
    assert path.read_text() == "{ not json"


def test_install_cli_needs_consent(tmp_path, monkeypatch, capsys):
    path = tmp_path / "settings.json"
    monkeypatch.setattr("builtins.input", lambda _: "no")
    assert ac.main(["install", "--settings", str(path)]) == 1
    assert not path.exists()
    assert "SENT TO YOUR AI PROVIDER" in capsys.readouterr().out
    monkeypatch.setattr(ac, "state_dir", lambda: tmp_path / "state")
    assert ac.main(["install", "--settings", str(path), "--yes"]) == 0
    assert ac.installed(path)


# ── Integration: the real hook process ───────────────────────────────────────
def _hook_process(tmp_path: Path, payload: dict, db_dir: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update(
        {
            "APPDATA": str(tmp_path / "appdata"),
            "CONTEXTPULSE_OUTPUT_DIR": str(db_dir),
            "CLAUDE_CODE_ENTRYPOINT": "cli",
            # The fact store resolves on its own variable; without this a
            # SessionStart in the real process could read the live probe.db.
            "CONTEXTPULSE_PROBE_DB": str(db_dir / "probe.db"),
        }
    )
    for key in ("CONTEXTPULSE_AUTO_CONTEXT", "CONTEXTPULSE_BLOCKLIST", "CONTEXTPULSE_DOTENV"):
        env.pop(key, None)
    return subprocess.run(
        [sys.executable, "-m", "contextpulse_core.auto_context", "hook"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
        cwd=str(tmp_path),
    )


@pytest.mark.skipif(sys.platform != "win32", reason="runs the hook the way the Windows install does")
def test_real_hook_process_injects_current_screen(tmp_path, isolated_config):  # noqa: F811
    db_dir = tmp_path / "shots"
    db_dir.mkdir()
    real = Store(db_dir / "activity.db")
    conn = sqlite3.connect(real.path)
    conn.execute(
        "INSERT INTO activity (timestamp, window_title, app_name, ocr_text) VALUES (?,?,?,?)",
        (time.time() - 5, "Release checklist - Chrome", "chrome.exe", f"step two {SECRET}"),
    )
    conn.commit()
    conn.close()
    proc = _hook_process(tmp_path, _payload(event="SessionStart", prompt=""), db_dir)
    assert proc.returncode == 0, proc.stderr
    ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "Release checklist - Chrome" in ctx and "step two" in ctx and SECRET not in ctx
    log = tmp_path / "appdata" / "ContextPulse" / "auto_context" / "injections.jsonl"
    assert json.loads(log.read_text(encoding="utf-8").splitlines()[-1])["outcome"] == "injected"


@pytest.mark.skipif(sys.platform != "win32", reason="runs the hook the way the Windows install does")
def test_real_hook_process_fails_open_on_garbage(tmp_path, isolated_config):  # noqa: F811
    db_dir = tmp_path / "shots"
    db_dir.mkdir()
    (db_dir / "activity.db").write_bytes(b"garbage" * 50)
    env_payload = _payload()
    proc = _hook_process(tmp_path, env_payload, db_dir)
    assert proc.returncode == 0 and proc.stdout == ""
    log = tmp_path / "appdata" / "ContextPulse" / "auto_context" / "injections.jsonl"
    rows = log.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1 and json.loads(rows[0])["outcome"] == "none"
    assert "DatabaseError" in json.loads(rows[0])["activity_error"]
    # Malformed stdin must not break it either.
    proc = subprocess.run(
        [sys.executable, "-m", "contextpulse_core.auto_context", "hook"],
        input="{not json",
        capture_output=True,
        text=True,
        env={**os.environ, "APPDATA": str(tmp_path / "appdata")},
        timeout=60,
    )
    assert proc.returncode == 0 and proc.stdout == ""
