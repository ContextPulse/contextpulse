# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""Phase 0 wedge-probe — fused-recall logic. THROWAWAY.

See ``.internal/fable-redesign/cp-implementation-plan-FINAL.md`` §Phase 0.

This module is deliberately disposable: it exists only to put fused/temporal
recall in front of the founder in ~2 weeks and test the "save" hypothesis
before any architecture is bought. It does NOT obey the cp_core pure-logic
rule (Phase 0 is exempt by contract) and will be deleted or superseded by
``packages/knowledge/`` at Phase 1.

Surface:
    connect_probe(path)               -> sqlite3.Connection (schema ensured)
    read_recent_events(conn, since)   -> [event dict]  (from activity.db `events`)
    build_extraction_prompt(events)   -> str           (prompt for the Claude CLI)
    parse_facts(llm_output)           -> [fact dict]   (tolerant JSON extraction)
    parse_facts_with_outcome(output)  -> ([fact dict], ParseOutcome)  (discriminates
                                          a legit empty `[]` from unparseable output —
                                          see ParseOutcome)
    write_facts(conn, facts)          -> int           (rows written to probe.db)
    query_facts_about(conn, entity)   -> [fact dict]   (entity recall)
    query_context_at(conn, t)         -> [fact dict]   (temporal recall)

A "fact dict" is: {entity, fact, valid_from, source_event_ids: list, confidence}.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

from contextpulse_core.redact import redact_sensitive

# ISO datetime formats an LLM might emit for valid_from despite the prompt.
_ISO_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
)


def _coerce_ts(value: Any) -> float | None:
    """Coerce a valid_from to a float epoch-seconds, or None if unusable.

    Guards two real corruptions (red-team M2): an ISO string stored as TEXT is
    invisible to context_at's numeric BETWEEN and sorts above REAL in
    facts_about; a millisecond epoch lands facts ~50,000 years in the future.
    """
    if value is None:
        return None
    if isinstance(value, bool):  # bool is an int subclass — reject explicitly
        return None
    if isinstance(value, (int, float)):
        f = float(value)
    elif isinstance(value, str):
        try:
            f = float(value.strip())
        except ValueError:
            for fmt in _ISO_FORMATS:
                try:
                    return datetime.strptime(value.strip(), fmt).timestamp()
                except ValueError:
                    continue
            return None
    else:
        return None
    if f > 1e12:  # milliseconds — bring back to seconds
        f /= 1000.0
    return f


logger = logging.getLogger(__name__)

# Live capture DB (read-only source) and throwaway probe DB (fact sink). Both
# env-overridable so tests and alt setups don't touch the founder's real data.
_DEFAULT_ACTIVITY_DB = Path.home() / "screenshots" / "activity.db"


def default_activity_db() -> Path:
    """Path to the live events DB (read-only source)."""
    return Path(os.environ.get("CONTEXTPULSE_ACTIVITY_DB", str(_DEFAULT_ACTIVITY_DB)))


def default_probe_db() -> Path:
    """Path to the throwaway probe.db (fact sink); defaults beside activity.db."""
    env = os.environ.get("CONTEXTPULSE_PROBE_DB")
    return Path(env) if env else default_activity_db().parent / "probe.db"


# Auth-source env vars that make `claude -p` bypass the claude.ai login and bill
# a Console/API wallet instead. The consolidator is designed to run FREE on the
# founder's Max subscription (see module docstring / consolidator §9); a User-
# scope ANTHROPIC_API_KEY leaking into the scheduled task both mis-bills every
# 6h run to the credit-card wallet AND took the task down for two runs when that
# path had a transient failure (claude exited 1: "connectors are disabled
# because ANTHROPIC_API_KEY ... takes precedence over your claude.ai login").
# Stripping them forces the deterministic, zero-marginal-cost Max login.
_CLAUDE_AUTH_OVERRIDE_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def claude_cli_env() -> dict[str, str]:
    """Return the process env with auth-override vars stripped.

    Pass to ``subprocess.run(..., env=...)`` when invoking the Claude CLI so it
    always uses the claude.ai Max login rather than whatever API key happens to
    be exported into the task's environment.
    """
    env = dict(os.environ)
    for var in _CLAUDE_AUTH_OVERRIDE_VARS:
        env.pop(var, None)
    return env


# Cap on events fed to one extraction pass — keeps the prompt within a sane
# token budget. Phase 0 is a probe, not a backfill; 24h of events is small.
_MAX_EVENTS = 1500
# Per-event text is truncated so one noisy OCR frame can't dominate the prompt.
_MAX_TEXT_CHARS = 600

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity TEXT NOT NULL,
    fact TEXT NOT NULL,
    valid_from REAL,
    source_event_ids TEXT,        -- JSON array of event_id
    confidence REAL DEFAULT 0.5,
    created_at REAL NOT NULL DEFAULT (unixepoch('subsec')),
    -- Disjoint nightly windows + manual reruns re-extract stable facts; an exact
    -- (entity, fact) dedup keeps append-only recall from cluttering (red-team M4).
    UNIQUE(entity, fact)
);
CREATE INDEX IF NOT EXISTS idx_facts_entity ON facts(entity COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_facts_valid_from ON facts(valid_from);

-- Per-run ledger so a failed/empty 3am run is visible, not a silent zero
-- (red-team M1). Reviewed at the exit gate to distinguish "no saves" from
-- "consolidator never actually ran".
--
-- elapsed_s (cp-consolidator-silent-zero-fact-runs) is added via an idempotent
-- ALTER TABLE in _ensure_probe_runs_elapsed_column() rather than here, because
-- CREATE TABLE IF NOT EXISTS does not retrofit a column onto an
-- already-existing probe.db (this one already carries 280+ real rows). It is
-- the clearest signal available for the failure this schema comment names:
-- a scheduled run that returns in 6.4s cannot have read an ~80K-token prompt,
-- while a manual run of the identical workload took 42s and succeeded.
CREATE TABLE IF NOT EXISTS probe_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ran_at REAL NOT NULL DEFAULT (unixepoch('subsec')),
    events INTEGER NOT NULL DEFAULT 0,
    facts INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

-- Automatic call log for facts_about/context_at (cp-savegate-attribution-
-- instrument). Written on EVERY real call, unconditionally -- this is what
-- makes a future 0-of-3 save count unambiguous. Before this table, "0
-- attributed saves" was indistinguishable between "recall has no value" and
-- "nothing was watching": probe_save.py existed and worked but required a
-- human to remember to invoke it separately, and across the entire Phase 0
-- window nobody did (see pivot-decision-contextpulse-savegate, 2026-08-22).
CREATE TABLE IF NOT EXISTS tool_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    called_at REAL NOT NULL DEFAULT (unixepoch('subsec')),
    tool TEXT NOT NULL,
    query TEXT NOT NULL,
    hit_count INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tool_usage_called_at ON tool_usage(called_at);
"""


# ── probe.db ────────────────────────────────────────────────────────


def connect_probe(path: Path | str) -> sqlite3.Connection:
    """Open (creating if needed) the throwaway probe.db and ensure schema."""
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA_SQL)
    conn.commit()
    _ensure_probe_runs_elapsed_column(conn)
    return conn


def _ensure_probe_runs_elapsed_column(conn: sqlite3.Connection) -> None:
    """Idempotent migration: add probe_runs.elapsed_s to an older probe.db.

    Cheap and backward compatible — SQLite's ALTER TABLE ADD COLUMN does not
    rewrite existing rows (they read back NULL for the new column), and this
    is checked-then-added rather than a bare ALTER because SQLite has no
    ADD COLUMN IF NOT EXISTS and re-running it on an already-migrated probe.db
    must not raise.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(probe_runs)")}
    if "elapsed_s" not in cols:
        conn.execute("ALTER TABLE probe_runs ADD COLUMN elapsed_s REAL")
        conn.commit()


def write_facts(conn: sqlite3.Connection, facts: list[dict[str, Any]]) -> int:
    """Insert parsed facts (deduped on entity+fact); return the number written."""
    written = 0
    for f in facts:
        cur = conn.execute(
            "INSERT OR IGNORE INTO facts (entity, fact, valid_from, source_event_ids, confidence)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                f["entity"],
                f["fact"],
                f.get("valid_from"),
                json.dumps(f.get("source_event_ids", [])),
                float(f.get("confidence", 0.5)),
            ),
        )
        written += cur.rowcount  # 0 when the UNIQUE(entity, fact) dedup fires
    conn.commit()
    return written


def record_run(
    conn: sqlite3.Connection,
    events: int,
    facts: int,
    error: str | None = None,
    elapsed_s: float | None = None,
) -> None:
    """Append a row to the run ledger so empty/failed runs aren't silent.

    elapsed_s is the Claude CLI call's wall-clock time, when known (the
    6.4s-vs-42s gap between a silently-failed scheduled run and a successful
    manual rerun of the same workload was the clearest signal available for
    cp-consolidator-silent-zero-fact-runs, and nothing was recording it).
    Optional and defaults to None so existing positional/keyword callers are
    unaffected.
    """
    conn.execute(
        "INSERT INTO probe_runs (events, facts, error, elapsed_s) VALUES (?, ?, ?, ?)",
        (events, facts, error, elapsed_s),
    )
    conn.commit()


# ── automatic tool-usage log (cp-savegate-attribution-instrument) ──


def record_usage(conn: sqlite3.Connection, tool: str, query: str, hit_count: int) -> None:
    """Log one real call to a probe MCP tool — automatic, unconditional.

    Call this from every facts_about/context_at invocation, regardless of
    hit_count and regardless of whether the caller separately runs
    probe_save.py. This is the fix for the save-gate's core ambiguity: a
    future 0-of-3 (or 3-of-3) count can be read alongside "the tools were
    called N times" instead of being silently indistinguishable from "the
    instrument was never watching."
    """
    conn.execute(
        "INSERT INTO tool_usage (tool, query, hit_count) VALUES (?, ?, ?)",
        (tool, query, hit_count),
    )
    conn.commit()


def usage_summary(
    conn: sqlite3.Connection, since_ts: float | None = None
) -> dict[str, Any]:
    """Aggregate tool_usage into total/with-hits counts, overall and per tool.

    ``since_ts`` is a unix epoch and is INCLUSIVE (``called_at >= since_ts``),
    matching the journal's own ``ts >= ?`` so that both halves of a usage
    report agree on the boundary. Passing None counts everything.

    This parameter exists because the report that consumes this function takes
    a --since and could only apply it to the other half, so a report carrying
    one date printed a windowed save count beside an all-time call count. The
    Phase 0 restart gate is specified as a count of calls in a window; without
    this the instrument could not express the window it was being read for.
    """
    sql = "SELECT tool, hit_count FROM tool_usage"
    params: tuple[float, ...] = ()
    if since_ts is not None:
        sql += " WHERE called_at >= ?"
        params = (since_ts,)
    rows = conn.execute(sql, params).fetchall()
    by_tool: dict[str, dict[str, int]] = {}
    calls_with_hits = 0
    for r in rows:
        tool = r["tool"]
        entry = by_tool.setdefault(tool, {"calls": 0, "with_hits": 0})
        entry["calls"] += 1
        if r["hit_count"] > 0:
            entry["with_hits"] += 1
            calls_with_hits += 1
    return {
        "total_calls": len(rows),
        "calls_with_hits": calls_with_hits,
        "by_tool": by_tool,
    }


def _row_to_fact(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["source_event_ids"] = json.loads(d.get("source_event_ids") or "[]")
    except (json.JSONDecodeError, TypeError):
        d["source_event_ids"] = []
    return d


def query_facts_about(
    conn: sqlite3.Connection, entity: str, limit: int = 50
) -> list[dict[str, Any]]:
    """Entity recall: facts whose entity, or failing that whose text, names ``entity``.

    Case-insensitive WHOLE-WORD match: "CLEAR" finds the CLEAR renewal and not
    the 29 facts about something being "cleared", which is what the substring
    match returned (usefulness review, 2026-10-24). A multi-word query must
    appear as a contiguous run of words. Facts whose ENTITY matches come first
    (newest, then most confident); facts that only mention the subject in their
    text follow in the same order. ``limit`` caps the combined list. The text
    half exists because the consolidator files a fact under whatever entity the
    window was about, so a subject a person asks about is often a word inside a
    fact filed elsewhere (live miss, 2026-10-22: a subject found only in another entity's fact text).

    SQL LIKE is kept as a cheap superset prefilter; the word test runs in Python.
    """
    from contextpulse_core.recall_inject import tokens, word_in

    if not tokens(entity):
        return []
    pattern = f"%{entity}%"
    rows = conn.execute(
        "SELECT * FROM facts WHERE entity LIKE ? COLLATE NOCASE OR fact LIKE ? COLLATE NOCASE"
        " ORDER BY valid_from DESC, confidence DESC",
        (pattern, pattern),
    ).fetchall()
    by_entity = [r for r in rows if word_in(entity, r["entity"] or "")]
    seen = {r["id"] for r in by_entity}
    by_text = [r for r in rows if r["id"] not in seen and word_in(entity, r["fact"] or "")]
    return [_row_to_fact(r) for r in (by_entity + by_text)[:limit]]


def count_facts(conn: sqlite3.Connection) -> int:
    """Total facts in probe.db, so a miss can say how much was searched."""
    return int(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0])


# How many FTS candidates the raw fallback examines. The count it reports is a
# floor when this many candidates come back, and the caller is told so.
_RAW_CANDIDATES = 200


@dataclass
class RawMentions:
    """Raw capture events that name a subject, decided on REDACTED text.

    ``count`` is how many of the ``examined`` candidates name the subject as a
    whole word; ``capped`` is True when the candidate page was full, so the
    count is a lower bound. ``samples`` are the newest matches, newest first.
    """

    count: int
    examined: int
    capped: bool
    samples: list[dict[str, Any]] = field(default_factory=list)


def _snippet(text: str, entity: str, width: int = 160) -> str:
    """A window of ``text`` around the first occurrence of ``entity``."""
    flat = " ".join(text.split())
    i = flat.lower().find(entity.strip().lower())
    if i < 0:
        return flat[:width]
    start = max(0, i - width // 3)
    out = flat[start : start + width]
    return ("..." if start else "") + out + ("..." if start + width < len(flat) else "")


def query_raw_mentions(
    activity_db: Path | str, entity: str, samples: int = 5
) -> RawMentions | None:
    """Fallback for a facts_about miss: does the raw capture log name ``entity``?

    Returns None when the capture DB cannot be opened (the caller says the raw
    log was not searched). Opens activity.db read-only.

    FTS5 supplies candidates (the subject as a quoted phrase, newest first);
    the decision is then made on the REDACTED text of each candidate with the
    same whole-word test facts_about uses. A count computed on raw text would be
    a query oracle for pre-fix secrets (see search_filter.py), so a token that
    redaction removes can never match here.
    """
    from contextpulse_core.recall_inject import tokens, word_in

    if not tokens(entity):
        return RawMentions(count=0, examined=0, capped=False)
    path = Path(activity_db)
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        logger.warning("raw fallback: cannot open %s read-only", path)
        return None
    conn.row_factory = sqlite3.Row
    phrase = '"' + " ".join(tokens(entity)).replace('"', '""') + '"'
    try:
        rows = conn.execute(
            "SELECT e.timestamp, e.modality, e.app_name, e.window_title, e.payload"
            " FROM events_fts f JOIN events e ON e.rowid = f.rowid"
            " WHERE events_fts MATCH ? ORDER BY e.timestamp DESC LIMIT ?",
            (phrase, _RAW_CANDIDATES),
        ).fetchall()
    except sqlite3.Error:
        logger.warning("raw fallback: FTS query failed for %r", entity, exc_info=True)
        return None
    finally:
        conn.close()

    matches: list[dict[str, Any]] = []
    for r in rows:
        text = redact_sensitive(" ".join([str(r["window_title"] or ""), _extract_text(r["payload"])]))
        if word_in(entity, text):
            matches.append(
                {
                    "timestamp": r["timestamp"],
                    "modality": r["modality"],
                    "app_name": redact_sensitive(str(r["app_name"] or "")),
                    "snippet": _snippet(text, entity),
                }
            )
    return RawMentions(
        count=len(matches),
        examined=len(rows),
        capped=len(rows) >= _RAW_CANDIDATES,
        samples=matches[:samples],
    )


def query_context_at(
    conn: sqlite3.Connection,
    t: float,
    window_s: float = 1800.0,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Temporal recall: facts valid within ``+/- window_s`` of ``t``, closest first."""
    rows = conn.execute(
        "SELECT * FROM facts WHERE valid_from BETWEEN ? AND ?"
        " ORDER BY ABS(valid_from - ?) ASC LIMIT ?",
        (t - window_s, t + window_s, t, limit),
    ).fetchall()
    return [_row_to_fact(r) for r in rows]


# How long a dictated line may run in a context_at answer before it is cut.
_DICTATION_WIDTH = 200


@dataclass
class RawWindow:
    """What the raw capture log holds in a time window, for a context_at miss.

    ``windows`` are app and window-title groups, most events first, each with
    its event count and first and last timestamps. ``dictation`` is what the
    person said, newest first. Screen text and clipboard text are counted in
    ``by_modality`` and never returned: a title says what was open without
    repeating everything on screen, and a clipboard is the likeliest place for a
    secret. Everything returned is redacted, and groups are merged on the
    redacted text, so two titles differing only by a secret count as one.
    """

    count: int
    by_modality: dict[str, int]
    distinct_windows: int
    windows: list[dict[str, Any]] = field(default_factory=list)
    dictation: list[dict[str, Any]] = field(default_factory=list)


def query_raw_window(
    activity_db: Path | str,
    t: float,
    window_s: float = 1800.0,
    top_windows: int = 8,
    dictation_samples: int = 5,
) -> RawWindow | None:
    """Fallback for a context_at miss: what did the raw capture see around ``t``?

    Returns None when the capture DB cannot be opened or read (the caller says
    the raw log was not searched). Opens activity.db read-only. The aggregates
    use the timestamp index, so a wide window costs a range scan and no payload
    parsing; only voice payloads are read.
    """
    path = Path(activity_db)
    if not path.exists():
        return None
    low, high = t - window_s, t + window_s
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        logger.warning("raw window: cannot open %s read-only", path)
        return None
    conn.row_factory = sqlite3.Row
    try:
        modalities = conn.execute(
            "SELECT modality, COUNT(*) AS n FROM events WHERE timestamp BETWEEN ? AND ? GROUP BY modality",
            (low, high),
        ).fetchall()
        titles = conn.execute(
            "SELECT app_name, window_title, COUNT(*) AS n, MIN(timestamp) AS first, MAX(timestamp) AS last"
            " FROM events WHERE timestamp BETWEEN ? AND ? AND COALESCE(window_title, '') != ''"
            " GROUP BY app_name, window_title",
            (low, high),
        ).fetchall()
        voice = conn.execute(
            "SELECT timestamp, payload FROM events WHERE timestamp BETWEEN ? AND ?"
            " AND modality = 'voice' AND event_type = 'transcription'"
            " AND COALESCE(json_extract(payload, '$.transcript'), '') != ''"
            " ORDER BY timestamp DESC LIMIT ?",
            (low, high, dictation_samples),
        ).fetchall()
    except sqlite3.Error:
        logger.warning("raw window: query failed on %s", path, exc_info=True)
        return None
    finally:
        conn.close()

    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for r in titles:
        # A title is untrusted text: flatten it so it cannot forge another output line.
        key = (
            " ".join(redact_sensitive(str(r["app_name"] or "")).split()),
            " ".join(redact_sensitive(str(r["window_title"])).split()),
        )
        group = groups.setdefault(key, {"app": key[0], "title": key[1], "count": 0, "first": r["first"], "last": r["last"]})
        group["count"] += r["n"]
        group["first"] = min(group["first"], r["first"])
        group["last"] = max(group["last"], r["last"])
    ranked = sorted(groups.values(), key=lambda g: (-g["count"], -g["last"]))

    dictation = []
    for r in voice:
        text = " ".join(_extract_text(r["payload"]).split())
        if text:
            dictation.append({"timestamp": r["timestamp"], "text": text[:_DICTATION_WIDTH]})

    by_modality = {str(r["modality"]): int(r["n"]) for r in modalities}
    return RawWindow(
        count=sum(by_modality.values()),
        by_modality=by_modality,
        distinct_windows=len(ranked),
        windows=ranked[:top_windows],
        dictation=dictation,
    )


def last_distilled_at(conn: sqlite3.Connection) -> float | None:
    """When the consolidator last ran cleanly, or None if no run is recorded."""
    row = conn.execute("SELECT MAX(ran_at) FROM probe_runs WHERE error IS NULL").fetchone()
    return float(row[0]) if row and row[0] is not None else None


# ── events (read-only source) ───────────────────────────────────────


# Mirror ContextEvent._TEXT_PAYLOAD_KEYS (events.py). The live events_fts trigger
# only indexes the first 3; burst_text (typed bursts) and correction_text (voice
# corrections) are the person's own words — strongest intent signal — so the
# probe extracts all 5 even though FTS can't (a genuine fused-recall edge).
_TEXT_KEYS = ("ocr_text", "transcript", "text", "burst_text", "correction_text")


def _extract_text(payload_raw: str | None) -> str:
    """Pull the best text field out of an event payload; never raise.

    REDACTED HERE, at the single point where event text enters this process.
    Everything downstream -- the prompt built by build_extraction_prompt, the
    `claude -p` invocation in scripts/probe_consolidator.py, the fact sentences
    the model writes back into the `facts` table, and facts_about/context_at
    which serve those facts to any MCP client -- inherits it. Redacting at the
    prompt builder alone would leave read_recent_events() handing raw text to
    any other caller, and redacting in the consolidator script would leave the
    library path uncovered.

    Rows written before the capture-side fixes are still raw on disk, so this
    is doing real work rather than duplicating a guarantee upstream.
    """
    if not payload_raw:
        return ""
    try:
        payload = json.loads(payload_raw)
    except (json.JSONDecodeError, TypeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    for key in _TEXT_KEYS:
        value = payload.get(key)
        if value:
            return redact_sensitive(str(value))
    return ""


def read_recent_events(
    conn: sqlite3.Connection, since_ts: float, limit: int = _MAX_EVENTS
) -> list[dict[str, Any]]:
    """Read events after ``since_ts`` from the live ``events`` table (read-only).

    When more than ``limit`` events fall in the window, the most RECENT ``limit``
    are taken (capture is dense — a full day can exceed the cap; recent activity
    is the most relevant to consolidate). Results are returned chronologically.
    Text is extracted from the JSON payload (ocr_text / transcript / text).
    """
    rows = conn.execute(
        "SELECT event_id, timestamp, modality, event_type, app_name, window_title, payload"
        " FROM events WHERE timestamp > ? ORDER BY timestamp DESC LIMIT ?",
        (since_ts, limit),
    ).fetchall()
    rows = list(reversed(rows))  # newest-N selected above; emit chronologically
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        out.append(
            {
                "event_id": d["event_id"],
                "timestamp": d["timestamp"],
                "modality": d["modality"],
                "event_type": d["event_type"] or "",
                "app_name": d["app_name"] or "",
                "window_title": d["window_title"] or "",
                "text": _extract_text(d["payload"]),
            }
        )
    return out


# ── input shaping ───────────────────────────────────────────────────


# A window's activity summary closes after this much silence in that window, so
# "worked in X from 09:10 to 09:40, again from 14:00" is not read as one span.
_FOLD_GAP_S = 900.0


def _fold_label(e: dict[str, Any]) -> str:
    if e.get("event_type"):
        return f"{e.get('modality')}:{e['event_type']}"
    return str(e.get("modality"))


@dataclass
class _Fold:
    summary: dict[str, Any]
    first_ts: float
    last_ts: float
    kinds: dict[str, int]

    def finish(self) -> None:
        n = sum(self.kinds.values())
        minutes = max(0, round((self.last_ts - self.first_ts) / 60))
        parts = ", ".join(
            f"{k} x{v}" for k, v in sorted(self.kinds.items(), key=lambda kv: (-kv[1], kv[0]))
        )
        self.summary["text"] = f"{n} events with no text over {minutes}m ({parts})"


def condense_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Shape a chronological event list for the extraction prompt.

    Action cp-extraction-input-chrome-not-content: on real 6 h windows most
    prompt lines carried no text and the 600-char OCR cap kept each frame's tab
    strip and URL bar instead of its content.

    - A ``sight`` frame keeps only the lines that were not in the previous frame
      of the same app and window; a frame with no new line counts as textless.
    - Textless events of one app and window fold into a single ``activity``
      line, placed where the first of them was and carrying its id and
      timestamp, a count by kind and the span in minutes. Captures alternate
      between windows (two monitors), so a window's fold stays open across
      other windows' events and the window's own text lines (each OCR frame
      is a textless capture followed by its text), and closes only when the
      window falls silent for ``_FOLD_GAP_S``.
    - Every other event with text (voice, clipboard, agent, typed text) passes
      through unchanged.

    Pure: the input list and its dicts are not modified.
    """
    out: list[dict[str, Any]] = []
    last_lines: dict[tuple[str, str], set[str]] = {}
    folds: dict[tuple[str, str], _Fold] = {}

    for src in events:
        e = dict(src)
        key = (str(e.get("app_name") or ""), str(e.get("window_title") or ""))
        ts = float(e.get("timestamp") or 0.0)
        text = (e.get("text") or "").strip()
        label = _fold_label(e)
        if e.get("modality") == "sight" and text:
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            prev = last_lines.get(key, set())
            new = [ln for ln in lines if ln not in prev]
            last_lines[key] = set(lines)
            if new:
                e["text"] = "\n".join(new)
            else:
                text = ""
                label = f"{label} unchanged"
        if text:
            out.append(e)
            continue
        fold = folds.get(key)
        if fold is not None and ts - fold.last_ts > _FOLD_GAP_S:
            fold.finish()
            fold = None
        if fold is None:
            summary = {
                "event_id": e.get("event_id"),
                "timestamp": e.get("timestamp"),
                "modality": "activity",
                "app_name": key[0],
                "window_title": key[1],
                "text": "",
            }
            out.append(summary)
            fold = folds[key] = _Fold(summary, ts, ts, {})
        fold.last_ts = ts
        fold.kinds[label] = fold.kinds.get(label, 0) + 1
    for fold in folds.values():
        fold.finish()
    return out


# ── extraction prompt ───────────────────────────────────────────────


# Authored + red-teamed by Fable (2026-07-07); see
# .internal/fable-redesign/phase0-extraction-prompt-2026-07-07.md for rationale +
# golden set. Overridable at runtime via CONTEXTPULSE_PROBE_PROMPT_FILE (a file
# whose contents replace this header) so the prompt can be iterated without a
# code change — the single biggest quality lever for the probe.
_PROMPT_HEADER = """\
You are the nightly memory consolidator for a personal activity-capture system.
Input: a chronological, timestamped log of ONE person's computer activity over
roughly the last 24 hours. Each line:
  [<event_id>] ts=<unix_ts> <modality> app='<app>' win='<window title>' :: <text>
Modalities: sight = screen OCR (noisy; each line holds only the text that is
new since the previous capture of the same window), voice = speech
transcript, clipboard = copied text, agent = a message the person typed or
dictated to an AI assistant (Claude Code; win names the project), activity =
a summary of events that carry no text (keys = typing counts, flow = clicks
and scrolls, unchanged screen frames): how many, of which kinds, over how
many minutes. Typing events record counts only, never the words typed; use
activity lines for when work in a window began and ended, never as evidence
of content. Voice and agent lines are the person's own words and are the
strongest evidence of intent and decisions.

YOUR JOB
Distill durable FACTS to be recalled later via two tools: facts_about(entity)
and context_at(timestamp). The raw log is ALREADY fully keyword-searchable, so
a fact has value ONLY if a keyword search over the raw log could not produce
the same answer. Emit exactly two kinds of facts:

1. FUSED facts — synthesized across MULTIPLE events, usually spanning times,
   apps, or modalities: decisions and their reasons, outcomes, state changes,
   relationships, cause/effect, who-what-why connections.
     GOOD: "Booked the Southwest DEN-BOS 11:25 AM flight for $214.96 over the
            cheaper $198 JetBlue because JetBlue arrived too late."
            (price-comparison screen + voice remark + confirmation page)
     GOOD: "Fixed the Decimal*float TypeError in invoicer's tax.py by coercing
            rate to Decimal; full test suite passing afterward."
            (error on screen + typed fix + green pytest run)
2. TEMPORAL facts — what was true or happening at/around a time, phrased so
   context_at(t) can answer them: work sessions, states with a start, blocked/
   unblocked transitions, before-vs-after.
     GOOD: "From ~13:05 to ~14:20 was debugging the invoicer tax rounding bug."
     GOOD: "As of the evening, the staging deploy was still blocked waiting on
            ACM certificate validation."

NEVER emit restatements — anything answerable by grepping a single event:
     BAD: "United flight DEN-BOS costs $238."         (on-screen text; FTS has it)
     BAD: "An email from Alice Wong is in the inbox." (screen content)
     BAD: "tax.py defines apply_tax()."               (visible code)
Apply this test to every candidate fact: "would a keyword search of the raw
log for this entity surface this same answer?" If yes, drop the fact.
EXCEPTION: agent lines are NOT in the searchable log. A durable statement the
person makes in one agent line -- about their accounts, tools, preferences,
plans, what they already did, or what an assistant can or cannot do for them --
is a fact even when it rests on that single line. Phrase it as a standalone
fact about the person, not as "the user told the assistant". Requests and
instructions for the task at hand are not durable; skip them.

DECISION WORDING
Say "decided" or "ruled" only when the person states a decision ("we will",
"do X", "yes, go ahead"). A suggestion or thought aloud ("we should", "maybe",
"I think") is recorded as "suggested" or "raised", never as a decision, and an
assistant offering something is not the person deciding. Keep every condition
the person attached ("if we don't know the OS", "after the trial"); a fact that
drops a condition is wrong.

ENTITIES
- "entity" is the short canonical name the person would later type into
  facts_about(): a project, person, product, file, trip, ticket, or topic.
- Use ONE canonical form per real-world thing across your entire output. Fold
  aliases, abbreviations, vendor prefixes, and misspellings into the most
  specific name the person themselves uses: "ToS" / "thinkorswim" /
  "TD Ameritrade thinkorswim" -> "thinkorswim"; "Bob" / "Robert Chen" /
  "rchen (Slack handle)" -> "Robert Chen".
- Prefer the project over the file, the person over their email address, the
  product over its parent company (unless the fact is about the company).

FIELDS
- fact: ONE self-contained sentence with the concrete specifics (names,
  amounts, versions, outcomes, reasons) needed to be useful months from now,
  standing alone. No pronouns without antecedents.
- valid_from: unix timestamp when the fact BECAME TRUE — the decision moment,
  the state-change event, or the session start. Use the ts of the earliest
  event that proves the fact. Never invent a timestamp outside the log.
- source_event_ids: the real event ids supporting the fact. A fused fact
  should normally cite 2 or more events.
- confidence:
    0.90-1.00  the person explicitly said/typed it, or multiple independent
               events confirm it
    0.70-0.85  solid multi-event inference with only one plausible reading
    0.50-0.65  single-event inference of a durable state; alternative
               readings possible
    below 0.50 do not emit the fact at all

NOISE AND HONESTY
- Skip UI chrome, menus, ads, promotions, notifications, cookie banners,
  boilerplate, autocomplete suggestions, code merely scrolled past, and
  articles merely glimpsed.
- Agents and scheduled jobs operate this computer while the person is away, so
  a window on screen does not show the person was there. Say the person worked
  on, spent time on, reviewed, read or researched something only when the same
  period has activity lines with typing or clicks, or the person's voice or
  agent lines. A period with sight lines alone is what the screen showed, not
  what the person did: omit it, or word it as "the screen showed X" with no
  claim about the person. Never infer attention or time spent from how long a
  window stayed open.
- Passive reading becomes a fact only at session level ("spent ~40 minutes
  researching Rust WASM toolchains"), never per headline or per page.
- Every fact must be traceable to its cited events — no hallucination, no
  speculation. Where OCR is garbled or ambiguous, prefer omission.
- Quality over quantity: a typical day yields 0-15 facts; hard cap 25. No
  near-duplicates of the same fact in different words.
- If nothing durable happened, return [].

SENSITIVE DATA
The log WILL contain secrets and personal data. Hard rules:
- NEVER output passwords, API keys or tokens, OTP/2FA codes, full credit
  card, bank, routing, or account numbers, SSNs or government IDs, or private
  keys — not even partially, masked, or paraphrased. If an event contains
  only such data, ignore the whole event.
- Last-4 digits are permitted only when needed to identify WHICH card or
  account was used.
- The person's OWN health, financial, and legal facts ARE worth capturing
  when they themselves stated or acted on them (appointments made, amounts
  paid, decisions taken) — this memory exists to serve them. Capture exactly
  what is evidenced; never infer diagnoses, conditions, or legal exposure
  beyond what is explicit.

OUTPUT FORMAT
Return ONLY a JSON array — the first character of your reply is '[' and the
last is ']'. No markdown fences, no prose, no comments, no trailing commas.
Double-quoted keys and strings; valid_from is a bare number. Each element:
  {"entity": "<canonical name>", "fact": "<one durable fact>",
   "valid_from": <unix_ts>, "source_event_ids": ["<id>", ...],
   "confidence": <0.0-1.0>}
If nothing qualifies, return [].

Activity log (chronological):
"""


def _prompt_header() -> str:
    """Return the extraction prompt header, honoring a file override if set."""
    override = os.environ.get("CONTEXTPULSE_PROBE_PROMPT_FILE")
    if override:
        try:
            return Path(override).read_text(encoding="utf-8")
        except OSError:
            logger.warning("prompt override %s unreadable; using built-in", override)
    return _PROMPT_HEADER


def build_extraction_prompt(events: list[dict[str, Any]]) -> str:
    """Assemble the Claude-CLI extraction prompt from a batch of events.

    Text arrives already redacted from _extract_text. It is redacted AGAIN
    here, unconditionally, because this function is public and a caller can
    pass it a list it assembled itself -- and because this is the last point
    before the text leaves the process for an external model. Redaction is
    idempotent (no replacement re-matches a pattern), so the second pass costs
    a regex sweep and buys a guarantee that does not depend on the caller.

    Redact BEFORE the _MAX_TEXT_CHARS truncation, never after: a token the cut
    halves matches nothing and its leading half would be transmitted verbatim.
    An event may carry its own ``max_chars`` (transcript prompts do: a person's
    own message to an agent is worth more of the budget than one OCR frame).
    """
    lines: list[str] = []
    for e in events:
        text = redact_sensitive((e.get("text") or "").strip().replace("\n", " "))
        cap = int(e.get("max_chars") or _MAX_TEXT_CHARS)
        if len(text) > cap:
            text = text[:cap] + "..."
        # The title is captured text too and leaves the process with the rest
        # (reader-pass11 on 0.1.5: it went to the model unredacted).
        title = redact_sensitive(str(e.get("window_title") or ""))
        # So is the app name; README and SECURITY say it is redacted (Vera, 0.1.5).
        app = redact_sensitive(str(e.get("app_name") or ""))
        lines.append(
            f"[{e.get('event_id')}] ts={e.get('timestamp')} "
            f"{e.get('modality')} app={app!r} "
            f"win={title!r} :: {text}"
        )
    body = "\n".join(lines) if lines else "(no events in window)"
    return _prompt_header() + body + "\n\nJSON array:"


# ── tolerant parsing ────────────────────────────────────────────────


class ParseOutcome(Enum):
    """How ``parse_facts_with_outcome`` classifies one LLM-output parse.

    Collapsing all three into a bare fact count is exactly what let the
    consolidator report OK on total extraction failure
    (cp-consolidator-silent-zero-fact-runs): a scheduled run that got a fast
    non-answer from the CLI logged "Parsed 0 facts" and recorded error=None,
    identically to a legitimate quiet window. The three cases are NOT
    equivalent and must not be merged back into one:

    FACTS  a valid JSON array with 1+ well-formed entries — normal success.
    EMPTY  a valid JSON array that is genuinely `[]` — the prompt explicitly
           allows this ("If nothing durable happened, return []"), and
           historically common on small/quiet windows. Still success.
    FAULT  no array found in the output, the array was malformed JSON, or
           the top-level value parsed but was not a list at all — the CLI
           gave a non-answer. This is the case that was silently swallowed.

    Note this classifies the RAW parsed array, not the post-validation fact
    list: an array of well-formed JSON objects that all happen to be missing
    ``entity``/``fact`` (and so parse to 0 usable facts) is still FACTS-shaped
    output from the model, not a FAULT — the model answered, just badly.
    """

    FACTS = "facts"
    EMPTY = "empty"
    FAULT = "fault"


def _extract_json_array(llm_output: str) -> tuple[list[Any] | None, ParseOutcome]:
    """Locate and ``json.loads`` the array in raw LLM output. Never raises.

    Shared by ``parse_facts`` and ``parse_facts_with_outcome`` so the two
    never disagree about what counts as "found an array" — see ParseOutcome
    for what FACTS/EMPTY/FAULT mean.
    """
    if not llm_output or not llm_output.strip():
        return None, ParseOutcome.FAULT
    start = llm_output.find("[")
    end = llm_output.rfind("]")
    if start == -1 or end == -1 or end < start:
        return None, ParseOutcome.FAULT
    try:
        raw = json.loads(llm_output[start : end + 1])
    except json.JSONDecodeError:
        return None, ParseOutcome.FAULT
    if not isinstance(raw, list):
        # Defensive, not reachable via this bracket-slice strategy today: a
        # substring bounded by its own first "[" and last "]" that parses as
        # valid JSON is array syntax by grammar and must already be a list.
        # Kept in case the extraction strategy changes later.
        return None, ParseOutcome.FAULT  # pragma: no cover
    return raw, (ParseOutcome.EMPTY if len(raw) == 0 else ParseOutcome.FACTS)


def _facts_from_raw(raw: list[Any]) -> list[dict[str, Any]]:
    """Validate/normalize a parsed JSON array into fact dicts.

    Drops entries missing ``entity`` or ``fact``; defaults optional fields.
    """
    facts: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        entity = item.get("entity")
        fact = item.get("fact")
        if not entity or not fact:
            continue
        ids = item.get("source_event_ids") or []
        if not isinstance(ids, list):
            ids = []
        try:
            conf = float(item.get("confidence", 0.5))
        except (TypeError, ValueError):
            conf = 0.5
        facts.append(
            {
                "entity": str(entity),
                "fact": str(fact),
                "valid_from": _coerce_ts(item.get("valid_from")),
                "source_event_ids": ids,
                "confidence": conf,
            }
        )
    return facts


def parse_facts(llm_output: str) -> list[dict[str, Any]]:
    """Extract a fact list from raw LLM output, tolerant of fences/prose.

    Drops entries missing ``entity`` or ``fact``; defaults optional fields.
    Returns [] on any parse failure (never raises) — this is the original,
    unchanged contract other callers may rely on. Prefer
    ``parse_facts_with_outcome`` for any caller that needs to tell a
    legitimate empty result apart from an unparseable one.
    """
    raw, _outcome = _extract_json_array(llm_output)
    if raw is None:
        return []
    return _facts_from_raw(raw)


def parse_facts_with_outcome(llm_output: str) -> tuple[list[dict[str, Any]], ParseOutcome]:
    """Like ``parse_facts``, plus WHY an empty result happened.

    See ``ParseOutcome`` for what FACTS/EMPTY/FAULT mean. Never raises.
    """
    raw, outcome = _extract_json_array(llm_output)
    if raw is None:
        return [], outcome
    return _facts_from_raw(raw), outcome
