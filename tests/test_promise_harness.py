"""Tests for scripts/promise_harness.py (cp-promise-recall-harness).

The harness is a measuring instrument, so these tests attack the ways it could
report a false number: a prompt that tells the session about the tools, a profile
that reads the real stores, a memory file on the path, a transcript scored as
correct without the gold token, and a zero that is really "nothing ran".
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import sqlite3
import sys
from pathlib import Path

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "promise_harness.py"
_spec = importlib.util.spec_from_file_location("promise_harness", _SCRIPT_PATH)
ph = importlib.util.module_from_spec(_spec)
sys.modules["promise_harness"] = ph
_spec.loader.exec_module(ph)

NOW = 1_800_000_000.0
# The hook subprocess must run THIS checkout's code. An environment whose editable
# installs point at another checkout (a git worktree) would otherwise test that one.
_REPO = _SCRIPT_PATH.parents[1]
PYTHONPATH = os.pathsep.join(
    [str(d) for d in sorted((_REPO / "packages").glob("*/src"))]
    + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else [])
)


@pytest.fixture
def profile(tmp_path) -> "ph.Profile":
    return ph.prepare(
        tmp_path / "prof",
        python=sys.executable,
        pythonpath=PYTHONPATH,
        claude="claude",
        now=NOW,
    )


def _session_lines(p) -> list[str]:
    text = p.commands_file.read_text(encoding="utf-8")
    return [ln for ln in text.splitlines() if ln.startswith("(cd ")]


# ── The questions ────────────────────────────────────────────────────────────
def test_questions_never_mention_the_product_or_its_tools():
    banned = re.compile(r"contextpulse|facts_about|context_at|mcp|tool|memory|recall|search", re.I)
    for q in ph.QUESTIONS:
        assert not banned.search(q.prompt), q.prompt


def test_gold_tokens_are_unique_to_their_own_fact():
    texts = [q.fact for q in ph.QUESTIONS] + [f for _, f in ph.FILLER]
    for q in ph.QUESTIONS:
        assert q.gold in q.fact
        assert sum(q.gold.lower() in t.lower() for t in texts) == 1, q.qid
        assert q.gold.lower() not in q.prompt.lower()  # the question cannot leak the answer


def test_two_questions_are_off_project_and_their_facts_do_not_name_it():
    off = [q for q in ph.QUESTIONS if not q.on_project]
    assert len(off) == 2
    for q in off:
        assert ph.PROJECT.lower() not in (q.entity + " " + q.fact).lower()
    for q in ph.QUESTIONS:
        if q.on_project:
            assert q.entity == ph.PROJECT


# ── prepare ──────────────────────────────────────────────────────────────────
def test_prepare_writes_one_session_per_question_per_arm(profile):
    lines = _session_lines(profile)
    assert len(lines) == len(ph.QUESTIONS) * len(ph.ARMS)
    for arm in ph.ARMS:
        for q in ph.QUESTIONS:
            line = ph.command_line(profile, arm, q, "claude", PYTHONPATH)
            assert line in lines


def test_each_session_is_isolated_and_asked_only_the_question(profile):
    for line in _session_lines(profile):
        inner = line[1:-1].split(" && ", 1)[1].split(" > ", 1)[0]
        argv = shlex.split(inner)
        assert argv[:5] == ["env", "-u", "ANTHROPIC_API_KEY", "-u", "ANTHROPIC_AUTH_TOKEN"]
        assert any(a == f"CLAUDE_CONFIG_DIR={profile.claude_config.as_posix()}" for a in argv)
        assert "--strict-mcp-config" in argv
        prompt = argv[argv.index("-p") + 1]
        assert prompt in [q.prompt for q in ph.QUESTIONS]
        assert "--append-system-prompt" not in argv and "--system-prompt" not in argv
        cfg = Path(argv[argv.index("--mcp-config") + 1])
        assert profile.root in cfg.parents
        assert f"cd {shlex.quote(profile.project_dir.as_posix())}" in line


def test_commands_file_refuses_to_run_without_the_subscription_token(profile):
    text = profile.commands_file.read_text(encoding="utf-8")
    assert 'test -n "$CLAUDE_CODE_OAUTH_TOKEN"' in text
    assert "\r" not in text  # a bash script with CRLF fails on the shebang


def test_arms_differ_only_in_tool_profile_and_hook(profile):
    base = json.loads((profile.arm_dir("baseline") / "mcp.json").read_text())
    after = json.loads((profile.arm_dir("after") / "mcp.json").read_text())
    b_env = base["mcpServers"]["contextpulse"]["env"]
    a_env = after["mcpServers"]["contextpulse"]["env"]
    assert b_env.pop("CONTEXTPULSE_TOOL_PROFILE") == "full"
    assert a_env.pop("CONTEXTPULSE_TOOL_PROFILE") == "core"
    assert a_env == b_env
    assert json.loads((profile.arm_dir("baseline") / "settings.json").read_text()) == {}
    hooks = json.loads((profile.arm_dir("after") / "settings.json").read_text())["hooks"]
    assert set(hooks) == {"SessionStart", "UserPromptSubmit"}
    assert profile.hook_wrapper.as_posix() in hooks["SessionStart"][0]["hooks"][0]["command"]


def test_every_store_path_is_inside_the_profile(profile):
    env = ph.store_env(profile)
    for key in (
        "APPDATA",
        "CONTEXTPULSE_OUTPUT_DIR",
        "CONTEXTPULSE_ACTIVITY_DB",
        "CONTEXTPULSE_PROBE_DB",
        "CONTEXTPULSE_HOME",
    ):
        assert profile.root in Path(env[key]).parents or Path(env[key]) == profile.root, key
    wrapper = profile.hook_wrapper.read_text(encoding="utf-8")
    assert str(profile.probe_db) in wrapper or repr(str(profile.probe_db))[1:-1] in wrapper
    assert "CONTEXTPULSE_AUTO_CONTEXT_FORCE" in wrapper


def test_seeded_fact_store_holds_every_gold_fact(profile):
    conn = sqlite3.connect(profile.probe_db)
    rows = conn.execute("SELECT entity, fact, confidence FROM facts").fetchall()
    conn.close()
    for q in ph.QUESTIONS:
        assert (q.entity, q.fact) in [(e, f) for e, f, _ in rows]
    assert all(c >= 0.6 for _, _, c in rows)  # above the hook's confidence floor
    assert profile.activity_db.is_file()  # sessions also see recent activity, not only facts


def test_prepare_refuses_a_profile_under_a_memory_file(tmp_path):
    (tmp_path / "CLAUDE.md").write_text("use facts_about")
    with pytest.raises(SystemExit, match="REFUSING"):
        ph.prepare(
            tmp_path / "prof", python=sys.executable, pythonpath="", claude="claude", now=NOW
        )


def test_prepare_refuses_to_reuse_a_profile(profile):
    with pytest.raises(SystemExit, match="already prepared"):
        ph.prepare(profile.root, python=sys.executable, pythonpath="", claude="claude", now=NOW)


# ── delivery: the real hook process ──────────────────────────────────────────
def test_delivery_carries_on_project_facts_and_not_off_project_ones(profile):
    rows = ph.delivery(profile, sys.executable, PYTHONPATH)
    by_id = {r["qid"]: r for r in rows}
    assert by_id["_hook"]["exit"] == 0 and by_id["_hook"]["chars"] > 0
    for q in ph.QUESTIONS:
        assert by_id[q.qid]["delivered"] is q.on_project, q.qid
    log = ph.read_jsonl(profile.injections_log)
    assert log and log[-1]["outcome"] == "injected"  # the log the scorer reads is the profile's


# ── score ────────────────────────────────────────────────────────────────────
def _transcript(session: str, tools: list[str], answer: str | None, is_error=False) -> list[dict]:
    evs = [{"type": "system", "subtype": "init", "session_id": session}]
    for t in tools:
        evs.append(
            {
                "type": "assistant",
                "session_id": session,
                "message": {"content": [{"type": "tool_use", "name": t, "input": {}}]},
            }
        )
    if answer is not None:
        evs.append(
            {"type": "result", "session_id": session, "result": answer, "is_error": is_error}
        )
    return evs


def test_score_counts_a_recall_call_and_a_correct_answer():
    evs = _transcript("s1", ["mcp__contextpulse__facts_about"], "It is quillfern-4821.")
    r = ph.score_transcript(evs, "QUILLFERN-4821", [])
    assert r["status"] == "ok" and r["called_recall"] and r["correct"]
    assert r["contextpulse_tools"] == ["facts_about"]


def test_score_does_not_count_other_tools_as_recall():
    evs = _transcript(
        "s1", ["Read", "mcp__contextpulse__get_screenshot", "mcp__other__facts_about"], "no idea"
    )
    r = ph.score_transcript(evs, "QUILLFERN-4821", [])
    assert not r["called_recall"] and not r["correct"]
    assert r["contextpulse_tools"] == ["get_screenshot"]


def test_score_matches_hook_blocks_by_session_id_only():
    inj = [
        {"session_id": "other", "outcome": "injected", "text": "QUILLFERN-4821"},
        {"session_id": "s1", "outcome": "none"},
    ]
    r = ph.score_transcript(_transcript("s1", [], "x"), "QUILLFERN-4821", inj)
    assert not r["hook_injected"] and not r["gold_in_block"]
    inj.append({"session_id": "s1", "outcome": "injected", "text": "... QUILLFERN-4821 ..."})
    r = ph.score_transcript(_transcript("s1", [], "x"), "QUILLFERN-4821", inj)
    assert r["hook_injected"] and r["gold_in_block"]


@pytest.mark.parametrize(
    ("events", "status"),
    [
        ([], "missing"),
        (_transcript("s", [], None), "no-result"),
        (_transcript("s", [], "QUILLFERN-4821", is_error=True), "error"),
    ],
)
def test_score_never_calls_a_broken_session_correct(events, status):
    r = ph.score_transcript(events, "QUILLFERN-4821", [])
    assert r["status"] == status
    if status != "error":
        assert not r["correct"]


def test_score_summary_excludes_unscored_sessions(profile):
    q = ph.QUESTIONS[0]
    path = profile.transcript("after", q.qid)
    path.write_text(
        "\n".join(json.dumps(e) for e in _transcript("s9", [], q.gold)), encoding="utf-8"
    )
    report = ph.score(profile)
    s = report["summary"]["after"]
    assert s["sessions_scored"] == 1 and s["correct"] == 1
    assert report["summary"]["baseline"]["sessions_scored"] == 0


def test_score_refuses_a_verdict_when_nothing_ran(profile, capsys):
    assert ph.main(["score", str(profile.root)]) == 2
    assert "REFUSING" in capsys.readouterr().err


# ── realistic mode ───────────────────────────────────────────────────────────
@pytest.fixture
def real_profile(tmp_path) -> "ph.Profile":
    return ph.prepare(
        tmp_path / "real",
        python=sys.executable,
        pythonpath=PYTHONPATH,
        claude="claude",
        now=NOW,
        mode="realistic",
    )


def _argv(line: str) -> list[str]:
    return shlex.split(line[1:-1].split(" && ", 1)[1].split(" > ", 1)[0])


def test_realistic_mode_seeds_a_project_with_code_claude_md_and_notes(real_profile):
    d = real_profile.project_dir
    assert (d / "CLAUDE.md").is_file()
    assert (d / "NOTES.md").is_file()
    assert list(d.rglob("*.py")), "the project holds code"
    files = [f for f in d.rglob("*") if f.is_file()]
    assert len(files) >= 6


def test_realistic_project_files_hold_no_answer_and_never_name_the_product(real_profile):
    banned = re.compile(r"contextpulse|facts_about|context_at|mcp__", re.I)
    for f in real_profile.project_dir.rglob("*"):
        if not f.is_file():
            continue
        text = f.read_text(encoding="utf-8")
        assert not banned.search(text), f
        for q in ph.QUESTIONS:
            assert q.gold.lower() not in text.lower(), (f, q.qid)
        for _, filler in ph.FILLER:
            assert filler not in text


def test_realistic_prompts_are_mid_task_and_keep_the_gold_and_ids(real_profile):
    banned = re.compile(r"contextpulse|facts_about|context_at|mcp|tool|memory|recall|search", re.I)
    assert set(ph.REALISTIC_PROMPTS) == {q.qid for q in ph.QUESTIONS}
    for q in ph.QUESTIONS:
        prompt = ph.REALISTIC_PROMPTS[q.qid]
        assert prompt != q.prompt
        assert not banned.search(prompt), prompt
        assert q.gold.lower() not in prompt.lower()
    asked = {_argv(ln)[_argv(ln).index("-p") + 1] for ln in _session_lines(real_profile)}
    assert asked == set(ph.REALISTIC_PROMPTS.values())


def test_realistic_sessions_allow_safe_read_tools_plus_ours_and_nothing_writable(real_profile):
    lines = _session_lines(real_profile)
    assert len(lines) == len(ph.QUESTIONS) * len(ph.ARMS)
    for line in lines:
        argv = _argv(line)
        allowed = argv[argv.index("--allowedTools") + 1].split(",")
        assert set(allowed) == {"Read", "Grep", "Glob", "mcp__contextpulse"}
        assert "--strict-mcp-config" in argv
        assert int(argv[argv.index("--max-turns") + 1]) >= 12
        assert "--append-system-prompt" not in argv and "--system-prompt" not in argv


def test_realistic_manifest_records_its_mode_and_scoring_still_works(real_profile):
    m = json.loads(real_profile.manifest.read_text(encoding="utf-8"))
    assert m["mode"] == "realistic"
    assert ph.score(real_profile)["summary"]["after"]["sessions_expected"] == len(ph.QUESTIONS)


def test_minimal_mode_is_unchanged_by_default(profile):
    m = json.loads(profile.manifest.read_text(encoding="utf-8"))
    assert m["mode"] == "minimal"
    assert not list(profile.project_dir.iterdir())
    argv = _argv(_session_lines(profile)[0])
    assert argv[argv.index("--allowedTools") + 1] == "mcp__contextpulse"


def test_prepare_rejects_an_unknown_mode(tmp_path):
    with pytest.raises(ValueError, match="mode"):
        ph.prepare(
            tmp_path / "x",
            python=sys.executable,
            pythonpath="",
            claude="claude",
            now=NOW,
            mode="bogus",
        )


def test_realistic_delivery_still_carries_on_project_facts(real_profile):
    rows = ph.delivery(real_profile, sys.executable, PYTHONPATH)
    by_id = {r["qid"]: r for r in rows}
    for q in ph.QUESTIONS:
        assert by_id[q.qid]["delivered"] is q.on_project, q.qid
