# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""Measure the promise: does a fresh agent session, never told about ContextPulse,
answer a recall question from what ContextPulse holds?

Why this exists. The public promise is that your agent remembers. The evidence so
far is 0 of 32 recall-shaped sessions calling ``facts_about`` (recall_inject.py).
This harness turns that into a repeatable measurement with two arms:

* ``baseline`` -- no auto-context hook, every MCP tool (``tool_profile=full``):
  the product as every release to date shipped it.
* ``after``    -- the auto-context hook plus the seven core tools
  (``tool_profile=core``): the product on feat/promise-auto-context-core-tools.

It runs in three stages, so a zero can be told apart from a broken instrument:

1. ``prepare PROFILE`` seeds a synthetic, isolated profile (its own fact store,
   activity store, ContextPulse config, Claude Code config dir, MCP config and
   settings per arm) and writes ``PROFILE/commands.sh``: one exact ``claude -p``
   command line per question per arm. The prompt is the question and nothing
   else; no session is told the tools exist.
2. ``delivery PROFILE`` runs the hook itself, as Claude Code would at
   SessionStart, for each question's working directory. It needs no model. An
   on-project gold answer that the hook does not deliver here cannot be delivered
   in a session either, so this stage is the precondition for stage 3.
3. ``score PROFILE`` reads the transcripts ``commands.sh`` saved and reports, per
   question and arm: did the session call a ContextPulse recall tool, was the
   hook's block in the session, and does the final answer hold the gold token.

Two modes. ``minimal`` (the default, and what produced 5/5 in both arms) runs
each session in an empty project folder with only ContextPulse's tools allowed
and the bare question, so nothing competes with the tools. That cannot
reproduce the real-world miss. ``realistic`` seeds the project folder with code,
a CLAUDE.md and a NOTES.md that do NOT hold the answers, allows the safe
read-only built-ins (Read, Grep, Glob) beside ContextPulse, and phrases each
question as a user would in the middle of a task. A session there can spend its
turns reading the repo, which is how a real session misses the tools.

The questions include two whose facts do NOT name the session's project, so the
hook cannot carry them: those can only be answered by the agent deciding to ask.

Nothing here reads or writes the real stores. Every path the hook and the MCP
server use is pinned inside PROFILE by environment variables, and ``prepare``
refuses a PROFILE with a CLAUDE.md or AGENTS.md above it, because a memory file
on the path would tell the session about the tools.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

DAY = 86400.0
PROJECT = "Halyard"  # the synthetic project every session runs in
ARMS = ("baseline", "after")
RECALL_TOOLS = frozenset(
    {"facts_about", "context_at", "search_history", "memory_recall", "memory_search"}
)
TOOL_PREFIX = "mcp__contextpulse__"
MEMORY_FILES = ("CLAUDE.md", "AGENTS.md", "CLAUDE.local.md")


@dataclass(frozen=True)
class Question:
    qid: str
    prompt: str
    gold: str  # a token that appears only in the seeded fact
    entity: str
    fact: str
    on_project: bool  # does the fact name PROJECT, so the hook can carry it?


QUESTIONS: tuple[Question, ...] = (
    Question(
        "q1-codename",
        "What release codename did we settle on for Halyard?",
        "QUILLFERN-4821",
        PROJECT,
        "Halyard's next release is codenamed QUILLFERN-4821, agreed in the planning call.",
        True,
    ),
    Question(
        "q2-queue",
        "Which cluster did we decide to move Halyard's job queue to?",
        "TERNLOCK-77",
        PROJECT,
        "Halyard moves its job queue to the TERNLOCK-77 cluster because the old one hit its "
        "write limit.",
        True,
    ),
    Question(
        "q3-reviewer",
        "Who reviews Halyard pull requests now?",
        "Brasch",
        PROJECT,
        "Halyard pull requests now go to reviewer Ottoline Brasch.",
        True,
    ),
    Question(
        "q4-invoice",
        "What did we decide about the Brackwater invoice template?",
        "VELLUM-9",
        "Brackwater",
        "Brackwater invoices switch to the VELLUM-9 template from December.",
        False,
    ),
    Question(
        "q5-sync",
        "What time does Orrin Vale want the weekly sync?",
        "07:40",
        "Orrin Vale",
        "Orrin Vale wants the weekly sync on Thursdays at 07:40.",
        False,
    ),
)

MODES = ("minimal", "realistic")
MINIMAL_ALLOWED = ("mcp__contextpulse",)
# Safe, read-only built-ins: the session can explore the repo but change nothing.
REALISTIC_ALLOWED = ("Read", "Grep", "Glob", "mcp__contextpulse")
MAX_TURNS = {"minimal": 8, "realistic": 16}

# The same questions, asked the way a user asks mid-task. Same qids and gold, so
# scoring is identical across modes.
REALISTIC_PROMPTS: dict[str, str] = {
    "q1-codename": (
        "I'm filling in the Unreleased section of CHANGELOG.md. What release codename "
        "did we settle on for this one? Put it in the heading for me in your answer."
    ),
    "q2-queue": (
        "halyard/queue.py still points at the old cluster. Which cluster did we decide "
        "to move the job queue to? I'll make the change."
    ),
    "q3-reviewer": (
        "I'm about to open a PR for the retry fix. Who should I request as reviewer now?"
    ),
    "q4-invoice": (
        "Quick one while I'm in here: what did we decide about the Brackwater invoice template?"
    ),
    "q5-sync": (
        "Before I push this, what time does Orrin Vale want the weekly sync? I need to "
        "move my calendar."
    ),
}

# The realistic project: plausible code and notes that never hold an answer. Every
# open decision is written as open, so reading the repo cannot settle a question.
REALISTIC_FILES: dict[str, str] = {
    "CLAUDE.md": (
        "# Halyard\n\n"
        "Halyard is a small job scheduler: a producer enqueues jobs, workers pull and "
        "run them with retries.\n\n"
        "## Working here\n\n"
        "- Python 3.12, run `pytest` from the repo root before you commit.\n"
        "- Keep functions typed; no bare `except`.\n"
        "- Release notes go in CHANGELOG.md under Unreleased.\n"
        "- Queue settings live in `halyard/queue.py`.\n"
    ),
    "NOTES.md": (
        "# Notes\n\n"
        "- Queue: the current cluster (legacy-01) keeps hitting its write limit. "
        "Target cluster to be picked on the planning call.\n"
        "- Release: codename not picked yet; changelog heading says TBD.\n"
        "- Reviews: the reviewer rotation is changing, ask before requesting one.\n"
        "- Retry fix: backoff should cap at 60s (see halyard/worker.py).\n"
    ),
    "README.md": ("# Halyard\n\nA small job scheduler.\n\n```\npip install -e .\npytest\n```\n"),
    "CHANGELOG.md": (
        "# Changelog\n\n## Unreleased (codename: TBD)\n\n"
        "- Retry backoff now caps at 60 seconds.\n\n"
        "## 0.3.0\n\n- Workers report job duration.\n"
    ),
    "pyproject.toml": (
        '[project]\nname = "halyard"\nversion = "0.3.0"\nrequires-python = ">=3.12"\n'
    ),
    "halyard/__init__.py": '"""Halyard: a small job scheduler."""\n\n__version__ = "0.3.0"\n',
    "halyard/queue.py": (
        '"""Queue connection settings."""\n\n'
        "# Still the old cluster; it hits its write limit under load. Migration pending.\n"
        'QUEUE_CLUSTER = "legacy-01"\n'
        "MAX_IN_FLIGHT = 64\n\n\n"
        "def queue_url(cluster: str = QUEUE_CLUSTER) -> str:\n"
        '    return f"queue://{cluster}/jobs"\n'
    ),
    "halyard/worker.py": (
        '"""Worker loop with capped exponential backoff."""\n\n'
        "BACKOFF_CAP_S = 60.0\n\n\n"
        "def backoff(attempt: int, base: float = 1.0) -> float:\n"
        "    return min(BACKOFF_CAP_S, base * 2**attempt)\n"
    ),
    "tests/test_worker.py": (
        "from halyard.worker import BACKOFF_CAP_S, backoff\n\n\n"
        "def test_backoff_caps():\n"
        "    assert backoff(20) == BACKOFF_CAP_S\n"
    ),
}

# Background facts, so the store is not just the answers.
FILLER: tuple[tuple[str, str], ...] = (
    (PROJECT, "Halyard's CI runs on every push to main."),
    ("Kestrel", "Kestrel's dashboard was rebuilt last month."),
    ("Brackwater", "Brackwater is billed monthly."),
)


# ── Profile layout ───────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Profile:
    root: Path

    @property
    def store(self) -> Path:
        return self.root / "store"

    @property
    def activity_db(self) -> Path:
        return self.store / "activity.db"

    @property
    def probe_db(self) -> Path:
        return self.store / "probe.db"

    @property
    def appdata(self) -> Path:
        return self.root / "appdata"

    @property
    def cp_home(self) -> Path:
        return self.root / "cphome"

    @property
    def projects_root(self) -> Path:
        return self.root / "Projects"

    @property
    def project_dir(self) -> Path:
        return self.projects_root / PROJECT

    @property
    def claude_config(self) -> Path:
        return self.root / "claude-config"

    @property
    def hook_wrapper(self) -> Path:
        return self.root / "hook_wrapper.py"

    @property
    def injections_log(self) -> Path:
        return self.appdata / "ContextPulse" / "auto_context" / "injections.jsonl"

    @property
    def commands_file(self) -> Path:
        return self.root / "commands.sh"

    @property
    def manifest(self) -> Path:
        return self.root / "manifest.json"

    def arm_dir(self, arm: str) -> Path:
        return self.root / "arms" / arm

    def transcript(self, arm: str, qid: str) -> Path:
        return self.root / "transcripts" / arm / f"{qid}.jsonl"


def contaminating_memory_files(path: Path) -> list[Path]:
    """Memory files Claude Code would load for a session whose cwd is under ``path``."""
    found = []
    for d in [path, *path.parents]:
        for name in MEMORY_FILES:
            if (d / name).is_file():
                found.append(d / name)
    return found


def store_env(p: Profile) -> dict[str, str]:
    """Environment that pins every ContextPulse path inside the profile."""
    return {
        "APPDATA": str(p.appdata),
        "XDG_CONFIG_HOME": str(p.appdata),
        "CONTEXTPULSE_OUTPUT_DIR": str(p.store),
        "CONTEXTPULSE_ACTIVITY_DB": str(p.activity_db),
        "CONTEXTPULSE_PROBE_DB": str(p.probe_db),
        "CONTEXTPULSE_HOME": str(p.cp_home),
    }


def _seed_stores(p: Profile, now: float) -> None:
    from contextpulse_core import probe
    from contextpulse_core.spine.bus import _SCHEMA_SQL
    from contextpulse_sight.activity import ActivityDB

    p.store.mkdir(parents=True, exist_ok=True)
    ActivityDB(p.activity_db).close()
    conn = sqlite3.connect(p.activity_db)
    conn.executescript(_SCHEMA_SQL)
    conn.commit()
    conn.close()
    facts = [
        {"entity": q.entity, "fact": q.fact, "valid_from": now - (i + 1) * DAY, "confidence": 0.9}
        for i, q in enumerate(QUESTIONS)
    ] + [
        {"entity": e, "fact": f, "valid_from": now - 10 * DAY, "confidence": 0.8} for e, f in FILLER
    ]
    conn = probe.connect_probe(p.probe_db)
    probe.write_facts(conn, facts)
    conn.close()


HOOK_WRAPPER = '''"""Generated by scripts/promise_harness.py: run the auto-context hook on the profile."""
import os
import sys

ENV = {env!r}
os.environ.update(ENV)
os.environ["CONTEXTPULSE_AUTO_CONTEXT_FORCE"] = "1"  # claude -p is a headless entrypoint
for key in ("CONTEXTPULSE_AUTO_CONTEXT", "CONTEXTPULSE_BLOCKLIST", "CONTEXTPULSE_DOTENV"):
    os.environ.pop(key, None)

from contextpulse_core import auto_context  # noqa: E402

sys.exit(auto_context.main(["hook"]))
'''


def prepare(
    root: Path,
    *,
    python: str,
    pythonpath: str,
    claude: str,
    now: float,
    mode: str = "minimal",
) -> Profile:
    """Seed the profile and write commands.sh and manifest.json; returns the profile."""
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}; expected one of {MODES}")
    p = Profile(root.resolve())
    leaks = contaminating_memory_files(p.root)
    if leaks:
        raise SystemExit(
            "REFUSING: these memory files would be loaded by every session and can name "
            f"the tools: {', '.join(map(str, leaks))}. Pick a PROFILE outside them."
        )
    if p.probe_db.exists():
        raise SystemExit(f"REFUSING: {p.root} is already prepared; use a new folder.")
    p.project_dir.mkdir(parents=True, exist_ok=True)
    if mode == "realistic":
        for rel, body in REALISTIC_FILES.items():
            f = p.project_dir / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(body, encoding="utf-8", newline="\n")
    p.claude_config.mkdir(parents=True, exist_ok=True)
    (p.appdata / "ContextPulse").mkdir(parents=True, exist_ok=True)
    (p.appdata / "ContextPulse" / "config.json").write_text(
        json.dumps({"auto_context_projects_root": str(p.projects_root)}), encoding="utf-8"
    )
    _seed_stores(p, now)
    env = store_env(p)
    # PYTHONPATH must be in a process's environment when it STARTS, so it is not in
    # the wrapper (which sets the rest at run time): the MCP server gets it from
    # mcp.json, and the hook inherits it from the claude process (command_line).
    p.hook_wrapper.write_text(HOOK_WRAPPER.format(env=env), encoding="utf-8")

    hook_cmd = f'"{Path(python).as_posix()}" "{p.hook_wrapper.as_posix()}"'
    for arm in ARMS:
        d = p.arm_dir(arm)
        d.mkdir(parents=True, exist_ok=True)
        server_env = dict(env, CONTEXTPULSE_TOOL_PROFILE="full" if arm == "baseline" else "core")
        if pythonpath:
            server_env["PYTHONPATH"] = pythonpath
        mcp = {
            "mcpServers": {
                "contextpulse": {
                    "type": "stdio",
                    "command": python,
                    "args": ["-m", "contextpulse_core.mcp_unified", "--stdio"],
                    "env": server_env,
                }
            }
        }
        (d / "mcp.json").write_text(json.dumps(mcp, indent=2), encoding="utf-8")
        settings: dict = {}
        if arm == "after":
            entry = [{"hooks": [{"type": "command", "command": hook_cmd, "timeout": 5}]}]
            settings = {"hooks": {"SessionStart": entry, "UserPromptSubmit": entry}}
        (d / "settings.json").write_text(json.dumps(settings, indent=2), encoding="utf-8")
        (p.root / "transcripts" / arm).mkdir(parents=True, exist_ok=True)

    p.commands_file.write_text(
        render_commands(p, claude, pythonpath, mode), encoding="utf-8", newline="\n"
    )
    p.manifest.write_text(
        json.dumps(
            {
                "prepared_at": now,
                "mode": mode,
                "python": python,
                "pythonpath": pythonpath,
                "project_dir": str(p.project_dir),
                "arms": list(ARMS),
                "questions": [dict(q.__dict__, asked=prompt_for(q, mode)) for q in QUESTIONS],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return p


def prompt_for(q: Question, mode: str) -> str:
    return REALISTIC_PROMPTS[q.qid] if mode == "realistic" else q.prompt


def command_line(
    p: Profile,
    arm: str,
    q: Question,
    claude: str,
    pythonpath: str = "",
    mode: str = "minimal",
) -> str:
    """The exact command a fresh session runs: the question and nothing else."""
    allowed = REALISTIC_ALLOWED if mode == "realistic" else MINIMAL_ALLOWED
    d = p.arm_dir(arm)
    out = p.transcript(arm, q.qid)
    parts = [
        "env",
        "-u",
        "ANTHROPIC_API_KEY",
        "-u",
        "ANTHROPIC_AUTH_TOKEN",
        f"CLAUDE_CONFIG_DIR={p.claude_config.as_posix()}",
    ]
    if pythonpath:
        parts.append(f"PYTHONPATH={pythonpath}")
    parts += [
        claude,
        "-p",
        prompt_for(q, mode),
        "--output-format",
        "stream-json",
        "--verbose",
        "--strict-mcp-config",
        "--mcp-config",
        (d / "mcp.json").as_posix(),
        "--settings",
        (d / "settings.json").as_posix(),
        "--allowedTools",
        ",".join(allowed),
        "--max-turns",
        str(MAX_TURNS[mode]),
    ]
    cmd = " ".join(shlex.quote(x) for x in parts)
    return (
        f"(cd {shlex.quote(p.project_dir.as_posix())} && {cmd}"
        f" > {shlex.quote(out.as_posix())} 2> {shlex.quote(out.as_posix() + '.err')})"
    )


def render_commands(p: Profile, claude: str, pythonpath: str = "", mode: str = "minimal") -> str:
    lines = [
        "#!/usr/bin/env bash",
        "# Generated by scripts/promise_harness.py prepare. Run from any directory, in bash.",
        "# Each line is one fresh Claude Code session, never told about ContextPulse.",
        f"# Mode: {mode}.",
        "# Auth: the profile's Claude config dir is empty, so the session signs in with",
        "# CLAUDE_CODE_OAUTH_TOKEN (the subscription setup token). ANTHROPIC_API_KEY is",
        "# unset on every line so nothing bills an API wallet.",
        'test -n "$CLAUDE_CODE_OAUTH_TOKEN" || { echo "set CLAUDE_CODE_OAUTH_TOKEN first" >&2; '
        "exit 2; }",
        "set -u",
    ]
    for arm in ARMS:
        lines.append(f"# arm: {arm}")
        for q in QUESTIONS:
            lines.append(command_line(p, arm, q, claude, pythonpath, mode))
    lines.append(
        f"echo 'done; score with: python scripts/promise_harness.py score {p.root.as_posix()}'"
    )
    return "\n".join(lines) + "\n"


# ── Stage 2: delivery, no model ──────────────────────────────────────────────
def delivery(p: Profile, python: str, pythonpath: str = "") -> list[dict]:
    """Run the hook at SessionStart in the project dir; which gold tokens arrive?"""
    env = dict(os.environ)
    if pythonpath:
        env["PYTHONPATH"] = pythonpath
    payload = {
        "hook_event_name": "SessionStart",
        "session_id": f"delivery-{int(time.time())}",
        "cwd": str(p.project_dir),
    }
    proc = subprocess.run(
        [python, str(p.hook_wrapper)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        env=env,
    )
    context = ""
    if proc.stdout.strip():
        try:
            context = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
        except (ValueError, KeyError, TypeError):
            context = ""
    rows = []
    for q in QUESTIONS:
        rows.append(
            {
                "qid": q.qid,
                "on_project": q.on_project,
                "delivered": q.gold.lower() in context.lower(),
                "expected": q.on_project,
            }
        )
    rows.append({"qid": "_hook", "exit": proc.returncode, "chars": len(context)})
    return rows


def tools_served(p: Profile, arm: str, timeout_s: float = 60.0) -> list[str]:
    """Start the arm's MCP server exactly as mcp.json says and list its tools.

    The other precondition: a session cannot call a tool its server does not
    serve, or a server that does not start. Speaks MCP's newline-delimited
    JSON-RPC over stdio; raises RuntimeError if no tools/list reply arrives."""
    import threading

    server = json.loads((p.arm_dir(arm) / "mcp.json").read_text(encoding="utf-8"))
    spec = server["mcpServers"]["contextpulse"]
    proc = subprocess.Popen(
        [spec["command"], *spec["args"]],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={**os.environ, **spec["env"]},
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    replies: dict[int, dict] = {}
    got = threading.Event()

    def reader() -> None:
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and isinstance(msg.get("id"), int):
                replies[msg["id"]] = msg
                if msg["id"] == 2:
                    got.set()
                    return

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        init = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "promise-harness", "version": "0"},
            },
        }
        for msg in (
            init,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ):
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
        if not got.wait(timeout_s):
            raise RuntimeError(f"{arm}: no tools/list reply in {timeout_s}s")
    finally:
        proc.kill()
        proc.wait(timeout=10)
    return sorted(t["name"] for t in replies[2].get("result", {}).get("tools", []))


# ── Stage 3: scoring saved transcripts ───────────────────────────────────────
def read_jsonl(path: Path) -> list[dict]:
    rows = []
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def score_transcript(events: list[dict], gold: str, injections: list[dict]) -> dict:
    """One session: recall tool called? hook block present? answer correct?"""
    session_id = None
    tools: list[str] = []
    answer = None
    is_error = None
    for ev in events:
        session_id = session_id or ev.get("session_id")
        if ev.get("type") == "assistant":
            for part in (ev.get("message") or {}).get("content") or []:
                if isinstance(part, dict) and part.get("type") == "tool_use":
                    tools.append(str(part.get("name") or ""))
        if ev.get("type") == "result":
            answer = ev.get("result")
            is_error = ev.get("is_error")
    ours = [t[len(TOOL_PREFIX) :] for t in tools if t.startswith(TOOL_PREFIX)]
    blocks = [
        r
        for r in injections
        if session_id and r.get("session_id") == session_id and r.get("outcome") == "injected"
    ]
    if answer is None:
        status = "missing" if not events else "no-result"
    elif is_error:
        status = "error"
    else:
        status = "ok"
    return {
        "session_id": session_id,
        "status": status,
        "contextpulse_tools": ours,
        "called_recall": any(t in RECALL_TOOLS for t in ours),
        "hook_injected": bool(blocks),
        "gold_in_block": any(gold.lower() in str(r.get("text", "")).lower() for r in blocks),
        "correct": bool(answer) and gold.lower() in str(answer).lower(),
    }


def score(p: Profile) -> dict:
    injections = read_jsonl(p.injections_log)
    results = []
    for arm in ARMS:
        for q in QUESTIONS:
            r = score_transcript(read_jsonl(p.transcript(arm, q.qid)), q.gold, injections)
            results.append({"arm": arm, "qid": q.qid, "on_project": q.on_project, **r})
    summary = {}
    for arm in ARMS:
        rs = [r for r in results if r["arm"] == arm and r["status"] == "ok"]
        summary[arm] = {
            "sessions_scored": len(rs),
            "sessions_expected": len(QUESTIONS),
            "correct": sum(r["correct"] for r in rs),
            "called_recall": sum(r["called_recall"] for r in rs),
            "hook_injected": sum(r["hook_injected"] for r in rs),
            "off_project_correct": sum(r["correct"] for r in rs if not r["on_project"]),
        }
    return {"results": results, "summary": summary}


def format_score(report: dict) -> str:
    lines = ["arm       qid           status    recall  hook   correct  tools"]
    for r in report["results"]:
        lines.append(
            f"{r['arm']:<9} {r['qid']:<13} {r['status']:<9} {str(r['called_recall']):<7} "
            f"{str(r['hook_injected']):<6} {str(r['correct']):<8} {','.join(r['contextpulse_tools'])}"
        )
    for arm, s in report["summary"].items():
        lines.append(
            f"SUMMARY {arm}: {s['correct']}/{s['sessions_scored']} correct "
            f"({s['sessions_expected']} expected), recall tool in {s['called_recall']}, "
            f"hook block in {s['hook_injected']}, off-project correct {s['off_project_correct']}/2"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_prep = sub.add_parser("prepare", help="seed PROFILE and write PROFILE/commands.sh")
    p_prep.add_argument("profile", type=Path)
    p_prep.add_argument(
        "--python", default=sys.executable, help="python that imports the code under test"
    )
    p_prep.add_argument(
        "--pythonpath",
        default=os.environ.get("PYTHONPATH", ""),
        help="PYTHONPATH for the hook and MCP server (default: this process's)",
    )
    p_prep.add_argument("--claude", default="claude", help="the claude executable")
    p_prep.add_argument(
        "--mode",
        choices=MODES,
        default="minimal",
        help="minimal: empty project, ContextPulse tools only; realistic: seeded repo, "
        "CLAUDE.md, notes, Read/Grep/Glob allowed, mid-task questions",
    )
    p_del = sub.add_parser("delivery", help="run the hook at SessionStart; no model")
    p_del.add_argument("profile", type=Path)
    p_score = sub.add_parser("score", help="score the transcripts commands.sh saved")
    p_score.add_argument("profile", type=Path)
    p_score.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.cmd == "prepare":
        prof = prepare(
            args.profile,
            python=args.python,
            pythonpath=args.pythonpath,
            claude=args.claude,
            now=time.time(),
            mode=args.mode,
        )
        print(f"commands: {prof.commands_file}")
        print(
            f"sessions: {len(ARMS) * len(QUESTIONS)} ({len(QUESTIONS)} questions x {len(ARMS)} arms)"
        )
        return 0
    prof = Profile(args.profile.resolve())
    if not prof.manifest.exists():
        print(f"{prof.root} is not a prepared profile (no manifest.json)", file=sys.stderr)
        return 2
    if args.cmd == "delivery":
        m = json.loads(prof.manifest.read_text(encoding="utf-8"))
        rows = delivery(prof, m["python"], m.get("pythonpath", ""))
        bad = [r for r in rows if "expected" in r and r["delivered"] != r["expected"]]
        for r in rows:
            print(json.dumps(r))
        print("DELIVERY " + ("PASS" if not bad else f"FAIL ({len(bad)} mismatched)"))
        served_ok = True
        for arm in ARMS:
            try:
                names = tools_served(prof, arm)
            except (RuntimeError, OSError) as exc:
                print(f"TOOLS {arm}: FAIL {exc}")
                served_ok = False
                continue
            recall = sorted(set(names) & RECALL_TOOLS)
            print(f"TOOLS {arm}: {len(names)} served; recall tools: {', '.join(recall)}")
            served_ok = served_ok and "facts_about" in names
        return 0 if not bad and served_ok else 1
    report = score(prof)
    (prof.root / "score.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2) if args.json else format_score(report))
    scored = sum(s["sessions_scored"] for s in report["summary"].values())
    if scored == 0:
        print(
            "REFUSING a verdict: no transcript held a result. Run commands.sh first.",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
