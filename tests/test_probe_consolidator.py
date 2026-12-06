# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""Tests for scripts/probe_consolidator.py (cp-consolidator-silent-zero-fact-runs).

Before this fix, probe.parse_facts() collapsed three distinct outcomes into
one empty list: a genuinely quiet window (`[]`), and total extraction
failure (no parseable array at all). The consolidator logged "Parsed 0
facts", recorded the run with error=None, and printed OK for BOTH — so a
scheduled run that got a fast non-answer from the Claude CLI (probe_runs id
286: 1500 events, 6.4s, 0 facts) was indistinguishable in the ledger from a
legitimate quiet window, while the identical workload run by hand 2.5 hours
later (probe_runs id 287: 1500 events, 42s, 17 facts) succeeded.

These tests drive scripts/probe_consolidator.py's main() end-to-end against
a real on-disk activity.db and probe.db, mocking only the Claude CLI call
(the one genuine network/subprocess boundary) — same "mock only the outer
I/O boundary" discipline as tests/test_probe_usage_report.py.

scripts/ is not a package (no __init__.py); loaded by file path, same
pattern as tests/test_retention_sweep.py and tests/test_nightly_learning.py.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from contextpulse_core import probe

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "packages" / "core" / "src" / "contextpulse_core" / "probe_consolidator.py"
)


def _load_consolidator():
    spec = importlib.util.spec_from_file_location("probe_consolidator_under_test", _SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# Where these tests pretend the CLI was found. Without it, tests that stub
# subprocess.run would pass only on a machine with Claude Code on PATH
# (cp-consolidator-bare-claude-name; the real lookup is tested in
# test_consolidator_cli_resolution.py).
FAKE_CLI = "C:/fake/bin/claude.exe"


@pytest.fixture
def consolidator():
    module = _load_consolidator()
    module.find_claude = lambda: FAKE_CLI
    return module


@pytest.fixture
def activity_db(tmp_path):
    """A minimal real activity.db with the exact columns read_recent_events
    queries, holding one recent event so the "no events in window" early
    exit isn't what the outcome tests are accidentally exercising."""
    p = tmp_path / "activity.db"
    conn = sqlite3.connect(str(p))
    conn.execute(
        "CREATE TABLE events (event_id TEXT, timestamp REAL, modality TEXT, "
        "event_type TEXT, app_name TEXT, window_title TEXT, payload TEXT)"
    )
    conn.execute(
        "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "e1",
            9_999_999_999.0,  # far future — always "recent" regardless of test run time
            "touch",
            "text",
            "TestApp",
            "Test Window",
            json.dumps({"text": "shipped the fix"}),
        ),
    )
    conn.commit()
    conn.close()
    return p


@pytest.fixture
def probe_db(tmp_path):
    return tmp_path / "probe.db"


def _run(consolidator, activity_db, probe_db, extra_argv=()):
    argv = [
        "--hours",
        "999999",  # wide enough to always include the fixture's far-future row
        "--activity-db",
        str(activity_db),
        "--probe-db",
        str(probe_db),
        *extra_argv,
    ]
    return consolidator.main(argv)


def _probe_runs_rows(probe_db):
    conn = probe.connect_probe(probe_db)
    rows = conn.execute(
        "SELECT events, facts, error, elapsed_s FROM probe_runs ORDER BY id"
    ).fetchall()
    conn.close()
    return [tuple(r) for r in rows]


class TestOutcomeFacts:
    """(a) Valid non-empty array — success, as before this change."""

    def test_exit_zero_and_facts_written(self, consolidator, activity_db, probe_db):
        canned = json.dumps(
            [{"entity": "TestApp", "fact": "shipped the fix", "valid_from": 9_999_999_999.0}]
        )
        with patch.object(consolidator, "call_claude", return_value=(canned, 1.2)):
            rc = _run(consolidator, activity_db, probe_db)

        assert rc == 0
        conn = probe.connect_probe(probe_db)
        assert conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0] == 1
        conn.close()
        [(events, facts, error, elapsed_s)] = _probe_runs_rows(probe_db)
        assert (events, facts, error) == (1, 1, None)
        assert elapsed_s == pytest.approx(1.2)


class TestOutcomeEmpty:
    """(b) Valid but EMPTY array — legitimate quiet window, still success.

    The elapsed times here are deliberately ABOVE the --min-elapsed floor
    (cp-consolidator-silent-zero-fact-runs, second half). A well-formed []
    returned in under a second on a non-empty window is no longer a quiet
    window; it is the failure shape TestFastEmptyIsAFault covers. These
    cases are the genuine article, so they have to look like it.
    """

    def test_exit_zero_and_error_stays_null(self, consolidator, activity_db, probe_db):
        with patch.object(consolidator, "call_claude", return_value=("[]", 42.0)):
            rc = _run(consolidator, activity_db, probe_db)

        assert rc == 0
        [(events, facts, error, elapsed_s)] = _probe_runs_rows(probe_db)
        assert (events, facts, error) == (1, 0, None)
        assert elapsed_s == pytest.approx(42.0)

    def test_logs_distinctly_from_a_fault(self, consolidator, activity_db, probe_db, caplog):
        import logging

        with caplog.at_level(logging.INFO, logger="probe.consolidator"):
            with patch.object(consolidator, "call_claude", return_value=("[]", 42.0)):
                rc = _run(consolidator, activity_db, probe_db)

        assert rc == 0
        assert any("quiet window" in r.message for r in caplog.records)
        assert not any(r.levelno >= logging.ERROR for r in caplog.records)


class TestOutcomeFault:
    """(c) No array found / unparseable / empty output — THE fix.

    This is the exact shape of probe_runs id 286: events=1500 (here: 1, to
    keep the fixture cheap), a fast CLI return, and output that parses to
    nothing. Before this change: error=None, exit 0, printed OK. Now: a
    non-null error, a non-zero exit, and the raw output logged.
    """

    @pytest.mark.parametrize(
        "raw_output",
        [
            "",  # the 12:30 shape: a fast, empty non-answer
            "   \n  ",
            "the model refused, no json here",
            '[{"entity": "A", "fact": ',  # truncated/malformed JSON
        ],
        ids=["empty", "whitespace", "no-array", "malformed-json"],
    )
    def test_exit_one_and_error_recorded(self, consolidator, activity_db, probe_db, raw_output):
        with patch.object(consolidator, "call_claude", return_value=(raw_output, 6.4)):
            rc = _run(consolidator, activity_db, probe_db)

        assert rc == 1
        [(events, facts, error, elapsed_s)] = _probe_runs_rows(probe_db)
        assert events == 1
        assert facts == 0
        assert error is not None  # the core regression: this used to be None
        assert elapsed_s == pytest.approx(6.4)

        conn = probe.connect_probe(probe_db)
        assert conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0] == 0
        conn.close()

    def test_logs_raw_output_and_byte_length(self, consolidator, activity_db, probe_db, caplog):
        import logging

        raw_output = "the model refused, no json here"
        with caplog.at_level(logging.ERROR, logger="probe.consolidator"):
            with patch.object(consolidator, "call_claude", return_value=(raw_output, 6.4)):
                rc = _run(consolidator, activity_db, probe_db)

        assert rc == 1
        fault_logs = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(fault_logs) == 1
        message = fault_logs[0].getMessage()
        assert raw_output in message
        assert str(len(raw_output)) in message  # byte length is present
        assert "6.4" in message  # elapsed seconds is present

    def test_this_change_would_have_caught_the_12_30_failure(
        self, consolidator, activity_db, probe_db
    ):
        """Direct reproduction of the filed incident's own numbers: 1500
        events, 6.4s, output that parses to 0 facts, error previously
        recorded as None. Uses the real event count from the finding rather
        than the fixture's single row, via --limit, to make the
        correspondence to probe_runs id 286 exact."""
        # Pad the fixture DB to 1500 events so len(events) matches id 286.
        conn = sqlite3.connect(str(activity_db))
        conn.executemany(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (f"e{i}", 9_999_999_999.0 - i, "sight", "screenshot", "App", "Win", "{}")
                for i in range(1, 1500)
            ],
        )
        conn.commit()
        conn.close()

        with patch.object(consolidator, "call_claude", return_value=("", 6.4)):
            rc = _run(consolidator, activity_db, probe_db, extra_argv=["--limit", "1500"])

        assert rc == 1, "a 1500-event, 6.4s, unparseable run must now fail loud, not print OK"
        [(events, facts, error, elapsed_s)] = _probe_runs_rows(probe_db)
        assert events == 1500
        assert facts == 0
        assert error is not None
        assert elapsed_s == pytest.approx(6.4)


class TestUnaffectedPaths:
    """Regression guard: paths this change did not touch stay unchanged."""

    def test_no_events_in_window_still_exits_zero(self, consolidator, tmp_path, probe_db):
        empty_db = tmp_path / "empty_activity.db"
        conn = sqlite3.connect(str(empty_db))
        conn.execute(
            "CREATE TABLE events (event_id TEXT, timestamp REAL, modality TEXT, "
            "event_type TEXT, app_name TEXT, window_title TEXT, payload TEXT)"
        )
        conn.commit()
        conn.close()

        rc = _run(consolidator, empty_db, probe_db)

        assert rc == 0
        [(events, facts, error, elapsed_s)] = _probe_runs_rows(probe_db)
        assert (events, facts) == (0, 0)
        assert error == "no events in window"
        assert elapsed_s is None  # no CLI call was ever made

    def test_cli_subprocess_failure_still_exits_one(self, consolidator, activity_db, probe_db):
        with patch.object(
            consolidator, "call_claude", side_effect=RuntimeError("claude CLI exited 1: boom")
        ):
            rc = _run(consolidator, activity_db, probe_db)

        assert rc == 1
        [(events, facts, error, elapsed_s)] = _probe_runs_rows(probe_db)
        assert facts == 0
        assert error is not None and "boom" in error


def _pad_to(activity_db, total: int, text: str = "") -> None:
    """Grow the fixture DB to `total` events so len(events) matches the incident.

    `text` is each padded event's OCR text. Empty gives a ~52-char prompt line
    per event (1500 events ~ 78K chars); the incident's prompt was ~316KB, so
    tests of the large-prompt floor pass _INCIDENT_TEXT.
    """
    # Each padded frame differs in its first six characters, length unchanged:
    # the consolidator sends only OCR lines that are new since the previous
    # frame of the same window (probe.condense_events), so identical padding
    # would collapse to one line and no longer build a prompt of the size the
    # floor tests need. Real consecutive frames differ too.
    def payload(i: int) -> str:
        if not text:
            return "{}"
        return json.dumps({"ocr_text": f"{i:05d} {text[6:]}" if len(text) >= 6 else text})

    conn = sqlite3.connect(str(activity_db))
    conn.executemany(
        "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (f"e{i}", 9_999_999_999.0 - i, "sight", "screenshot", "App", "Win", payload(i))
            for i in range(1, total)
        ],
    )
    conn.commit()
    conn.close()


# ~150 chars of ordinary screen text per event: 1500 events build a ~300K-char
# prompt, the size of the 2026-09-19 incident (316KB) the 15s floor was
# measured on.
_INCIDENT_TEXT = "Inbox (12) - Mail - Calendar - Today 3 meetings - Project status review " * 2


def _pad_to_incident(activity_db) -> None:
    _pad_to(activity_db, 1500, text=_INCIDENT_TEXT)


class _PromptRecorder:
    """Stand in for call_claude and keep the prompt it was handed.

    The floor is gated on prompt size, so a test that asserts an exit code
    without also pinning the prompt it was decided from is asserting a
    coincidence. Every floor test below records the real prompt main() built
    and checks it against the threshold in the same breath as the exit code.
    """

    def __init__(self, output: str, elapsed: float):
        self._result = (output, elapsed)
        self.prompt: str | None = None

    def __call__(self, prompt, *args, **kwargs):
        self.prompt = prompt
        return self._result

    @property
    def prompt_chars(self) -> int:
        assert self.prompt is not None, "call_claude was never reached"
        return len(self.prompt)


class TestFastEmptyIsAFault:
    """The ONE case c5ff94c explicitly left open.

    Quoted from that work's own caveat: "If the CLI somehow returned a
    literal well-formed [] in 6.4s, the new code classifies it EMPTY and
    would NOT flip the exit code ... That second case cannot be ruled out
    from surviving evidence."

    It can be ruled out now, from evidence already on disk.
    logs/probe_consolidator.log holds eleven zero-fact runs on non-empty
    windows and every one landed in a 5.1-7.7s band; every run that produced
    facts landed at 31.8-63.7s. The bands are disjoint with no sample
    between them, because a genuine quiet window still costs the model a
    full read of a ~316KB / ~80K-token prompt before it can answer []. So
    latency is the instrument that separates "0 facts, extractor healthy"
    from "0 facts, extractor failed" in the exact case output SHAPE cannot.

    The floor applies to a PROMPT large enough for the 15s to mean anything,
    not to any non-empty window: the prompt is built from the window's events,
    so a handful of events is a few KB and answering [] in 4s is honest. See
    TestSmallPromptIsExemptFromTheFloor.
    """

    def test_fast_empty_array_on_a_large_prompt_is_a_fault(
        self, consolidator, activity_db, probe_db
    ):
        """The incident's own numbers, with the output it could have had.

        1500 events, a well-formed `[]`, 6.4s. Against c5ff94c this exits 0
        with error=None — a silent zero-fact run reported as success. That is
        what makes this test worth writing.
        """
        _pad_to_incident(activity_db)
        recorder = _PromptRecorder("[]", 6.4)

        with patch.object(consolidator, "call_claude", recorder):
            rc = _run(consolidator, activity_db, probe_db, extra_argv=["--limit", "1500"])

        assert recorder.prompt_chars >= consolidator.MIN_PROMPT_CHARS_FOR_FLOOR, (
            "the fixture must build a prompt big enough for the floor to apply, "
            f"got {recorder.prompt_chars} chars"
        )
        assert rc == 1, "an incident-sized (~300K) prompt answered [] in 6.4s was never read"
        [(events, facts, error, elapsed_s)] = _probe_runs_rows(probe_db)
        assert events == 1500
        assert facts == 0
        assert error is not None, "the core regression: this used to be None"
        assert "implausibly fast" in error
        assert elapsed_s == pytest.approx(6.4)

    def test_raw_output_is_logged_at_error(self, consolidator, activity_db, probe_db, caplog):
        import logging

        _pad_to_incident(activity_db)

        with caplog.at_level(logging.ERROR, logger="probe.consolidator"):
            with patch.object(consolidator, "call_claude", return_value=("[]", 6.4)):
                rc = _run(consolidator, activity_db, probe_db, extra_argv=["--limit", "1500"])

        assert rc == 1
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1
        message = errors[0].getMessage()
        assert "6.4" in message
        assert "15.0" in message  # the floor it was measured against
        # and the prompt-size threshold that made it apply
        assert str(consolidator.MIN_PROMPT_CHARS_FOR_FLOOR) in message
        assert "'[]'" in message  # the raw output, so the next failure names itself

    def test_slow_empty_array_is_still_a_quiet_window(
        self, consolidator, activity_db, probe_db
    ):
        """The guard must not cry wolf on the case it was built to protect."""
        _pad_to_incident(activity_db)

        with patch.object(consolidator, "call_claude", return_value=("[]", 45.0)):
            rc = _run(consolidator, activity_db, probe_db, extra_argv=["--limit", "1500"])

        assert rc == 0
        [(events, facts, error, elapsed_s)] = _probe_runs_rows(probe_db)
        assert (events, facts, error) == (1500, 0, None)
        assert elapsed_s == pytest.approx(45.0)

    def test_empty_window_is_exempt_from_the_floor(self, consolidator, tmp_path, probe_db):
        """Zero events means zero work — it never reaches the CLI at all."""
        empty_db = tmp_path / "empty_activity.db"
        conn = sqlite3.connect(str(empty_db))
        conn.execute(
            "CREATE TABLE events (event_id TEXT, timestamp REAL, modality TEXT, "
            "event_type TEXT, app_name TEXT, window_title TEXT, payload TEXT)"
        )
        conn.commit()
        conn.close()

        assert _run(consolidator, empty_db, probe_db) == 0

    @pytest.mark.parametrize(
        ("elapsed", "expected_exit"),
        [(0.1, 1), (14.9, 1), (15.0, 0), (60.0, 0)],
        ids=["instant", "just-under", "at-the-floor", "well-above"],
    )
    def test_floor_is_inclusive_at_or_above(
        self, consolidator, activity_db, probe_db, elapsed, expected_exit
    ):
        _pad_to_incident(activity_db)

        with patch.object(consolidator, "call_claude", return_value=("[]", elapsed)):
            rc = _run(consolidator, activity_db, probe_db, extra_argv=["--limit", "1500"])

        assert rc == expected_exit

    def test_floor_is_overridable(self, consolidator, activity_db, probe_db):
        """The floor is a property of THIS prompt size and model; both change."""
        _pad_to_incident(activity_db)

        with patch.object(consolidator, "call_claude", return_value=("[]", 6.4)):
            rc = _run(
                consolidator,
                activity_db,
                probe_db,
                extra_argv=["--limit", "1500", "--min-elapsed", "5"],
            )
        assert rc == 0

    def test_floor_can_be_disabled(self, consolidator, activity_db, probe_db):
        _pad_to_incident(activity_db)

        with patch.object(consolidator, "call_claude", return_value=("[]", 0.1)):
            rc = _run(
                consolidator,
                activity_db,
                probe_db,
                extra_argv=["--limit", "1500", "--min-elapsed", "0"],
            )
        assert rc == 0

    def test_a_fast_run_that_produced_facts_is_untouched(
        self, consolidator, activity_db, probe_db
    ):
        """The floor keys on EMPTY, not on speed. Facts are facts."""
        canned = json.dumps(
            [{"entity": "TestApp", "fact": "shipped the fix", "valid_from": 9_999_999_999.0}]
        )
        with patch.object(consolidator, "call_claude", return_value=(canned, 1.2)):
            rc = _run(consolidator, activity_db, probe_db)

        assert rc == 0
        [(events, facts, error, elapsed_s)] = _probe_runs_rows(probe_db)
        assert (facts, error) == (1, None)


class TestSmallPromptIsExemptFromTheFloor:
    """The mirror defect: a healthy quiet window reported as a failure.

    The 15s floor is justified by the cost of READING a ~316KB / ~80K-token
    prompt, and the prompt is built from the window's events. David steps away
    for an hour, the window holds 4 events, the model correctly answers [] in
    5s. Keyed on `len(events) > 0` that run is recorded as
    error="empty result returned implausibly fast" and exits 1 — a red light
    on a green run, which is the fastest way to train the signal to be
    ignored. Keyed on prompt size it is taken at face value.
    """

    @pytest.mark.parametrize("extra_events", [0, 2, 9, 49], ids=["1", "3", "10", "50"])
    def test_a_handful_of_events_answered_fast_is_not_a_fault(
        self, consolidator, activity_db, probe_db, extra_events
    ):
        """The 1-50 event band the floor's first cut left untested."""
        if extra_events:
            _pad_to(activity_db, extra_events + 1)
        recorder = _PromptRecorder("[]", 4.2)

        with patch.object(consolidator, "call_claude", recorder):
            rc = _run(consolidator, activity_db, probe_db)

        assert recorder.prompt_chars < consolidator.MIN_PROMPT_CHARS_FOR_FLOOR
        assert rc == 0, "a few KB of prompt genuinely can be answered in 4.2s"
        [(events, facts, error, elapsed_s)] = _probe_runs_rows(probe_db)
        assert error is None
        assert elapsed_s == pytest.approx(4.2)

    def test_the_operator_line_still_says_quiet_window(
        self, consolidator, activity_db, probe_db, capsys
    ):
        with patch.object(consolidator, "call_claude", return_value=("[]", 4.2)):
            assert _run(consolidator, activity_db, probe_db) == 0

        assert "quiet window" in capsys.readouterr().out

    def test_the_prompt_threshold_is_overridable(self, consolidator, activity_db, probe_db):
        """Lowering it makes the same small-prompt run a fault again.

        Proves the exemption is the threshold doing its job, not the floor
        being inert on this fixture.
        """
        with patch.object(consolidator, "call_claude", return_value=("[]", 4.2)):
            rc = _run(
                consolidator, activity_db, probe_db, extra_argv=["--min-prompt-chars", "1"]
            )

        assert rc == 1
        [(_events, _facts, error, _elapsed)] = _probe_runs_rows(probe_db)
        assert error is not None and "implausibly fast" in error


def _pad_to_prompt_chars(activity_db, n_events: int, target_chars: int) -> None:
    """Pad to `n_events` with OCR text sized so the prompt is ~target_chars."""
    header = len(probe.build_extraction_prompt([])) - len("(no events in window)")
    line_prefix = len("[e1] ts=9999999998.0 sight app='App' win='Win' :: ") + 1  # + newline
    per_event = (target_chars - header) // n_events
    text_len = per_event - line_prefix
    _pad_to(activity_db, n_events, text=("screen text " * (text_len // 12 + 1))[:text_len].strip())


class TestMidSizePromptQuietWindowIsNotAFault:
    """The three faults probe_runs recorded on 2026-10-19 and 2026-10-20.

    Runs 409, 410 and 414 each read a 6 h window of screen OCR only, built a
    56-86K-char prompt (above the old 50,000-char gate) and got `[]` back in
    9-12 s, so each was recorded as "empty result returned implausibly fast"
    and exited 1. Replaying runs 409 and 414 with the identical prompt
    (Cooper, 2026-10-21) returned `[]` again (409 once, in 9.1 s; 414 twice,
    in 11.8 s and 10.4 s), while
    a fact-rich 305K-char window replayed in the same session returned 13 facts
    in 72 s. They were quiet windows. The 15 s floor was measured on ~316KB
    prompts; it does not describe a prompt a quarter of that size.
    """

    @pytest.mark.parametrize(
        ("n_events", "prompt_chars", "elapsed"),
        [(194, 85_847, 8.9), (190, 84_982, 11.9), (128, 56_530, 11.3)],
        ids=["run-409", "run-410", "run-414"],
    )
    def test_the_recorded_false_faults_are_quiet_windows(
        self, consolidator, activity_db, probe_db, n_events, prompt_chars, elapsed
    ):
        _pad_to_prompt_chars(activity_db, n_events, prompt_chars)
        recorder = _PromptRecorder("[]", elapsed)

        with patch.object(consolidator, "call_claude", recorder):
            rc = _run(consolidator, activity_db, probe_db)

        assert recorder.prompt_chars == pytest.approx(prompt_chars, rel=0.03), (
            "the fixture must reproduce the recorded prompt size"
        )
        assert rc == 0
        [(events, facts, error, _elapsed)] = _probe_runs_rows(probe_db)
        assert (events, facts, error) == (n_events, 0, None)

    @pytest.mark.parametrize(
        ("prompt_chars", "expected_exit"),
        [(140_000, 0), (160_000, 1)],
        ids=["just-below-150K-exempt", "just-above-150K-fault"],
    )
    def test_the_gate_sits_at_150k(
        self, consolidator, activity_db, probe_db, prompt_chars, expected_exit
    ):
        """Pins the measured threshold: the mid-size tests pass for any value above 86K."""
        _pad_to_prompt_chars(activity_db, 1000, prompt_chars)
        recorder = _PromptRecorder("[]", 9.0)

        with patch.object(consolidator, "call_claude", recorder):
            rc = _run(consolidator, activity_db, probe_db, extra_argv=["--limit", "1500"])

        assert recorder.prompt_chars == pytest.approx(prompt_chars, rel=0.03)
        assert rc == expected_exit

    def test_the_log_names_the_prompt_size_of_every_run(
        self, consolidator, activity_db, probe_db, caplog
    ):
        """probe_runs does not store prompt size, so calibrating this floor
        meant rebuilding 100+ past prompts from activity.db. The log line
        makes the next calibration a grep."""
        import logging

        recorder = _PromptRecorder("[]", 4.2)
        with caplog.at_level(logging.INFO, logger="probe.consolidator"):
            with patch.object(consolidator, "call_claude", recorder):
                assert _run(consolidator, activity_db, probe_db) == 0

        assert any(
            f"{recorder.prompt_chars}-char prompt" in r.getMessage() for r in caplog.records
        )


class TestOperatorVisibleLine:
    """"OK: 0 new facts" is what let this defect hide for eight days.

    The line a scheduled wrapper's operator reads has to say WHICH zero-fact
    outcome this was, not just report a count.
    """

    def test_quiet_window_says_so_and_names_the_latency(
        self, consolidator, activity_db, probe_db, capsys
    ):
        with patch.object(consolidator, "call_claude", return_value=("[]", 42.0)):
            rc = _run(consolidator, activity_db, probe_db)

        assert rc == 0
        out = capsys.readouterr().out
        assert "quiet window" in out
        assert "extractor healthy" in out
        assert "42.0s" in out

    def test_a_real_result_still_reads_as_before(
        self, consolidator, activity_db, probe_db, capsys
    ):
        canned = json.dumps(
            [{"entity": "TestApp", "fact": "shipped the fix", "valid_from": 9_999_999_999.0}]
        )
        with patch.object(consolidator, "call_claude", return_value=(canned, 33.0)):
            rc = _run(consolidator, activity_db, probe_db)

        assert rc == 0
        out = capsys.readouterr().out
        assert "OK: 1 events -> 1 new facts" in out
        assert "quiet window" not in out


class _FakeCompleted:
    returncode = 0
    stdout = json.dumps({"type": "result", "is_error": False, "result": "[]"})
    stderr = ""


class TestModelIsPinned:
    """cp-consolidator-pin-model.

    call_claude launched ["claude", "-p"] with no --model, so the nightly job
    ran on whatever ~/.claude/settings.json named -- which /model set to Fable
    from about 2026-09-20 until the key was removed on 2026-09-30. A product
    job must name its own model, not inherit a person's chat preference.
    """

    def test_call_claude_passes_the_pinned_model(self, consolidator):
        with patch.object(consolidator.subprocess, "run", return_value=_FakeCompleted()) as run:
            consolidator.call_claude("prompt")

        argv = run.call_args.args[0]
        assert argv[:2] == [FAKE_CLI, "-p"]
        assert "--model" in argv
        assert argv[argv.index("--model") + 1] == consolidator.CONSOLIDATOR_MODEL

    def test_call_claude_honours_an_explicit_model(self, consolidator):
        with patch.object(consolidator.subprocess, "run", return_value=_FakeCompleted()) as run:
            consolidator.call_claude("prompt", model="sonnet")

        argv = run.call_args.args[0]
        assert argv[argv.index("--model") + 1] == "sonnet"

    def test_the_default_is_a_named_model_not_empty(self, consolidator):
        assert consolidator.CONSOLIDATOR_MODEL
        assert consolidator.CONSOLIDATOR_MODEL.strip() == consolidator.CONSOLIDATOR_MODEL

    @pytest.mark.parametrize(
        ("extra_argv", "expected"),
        [((), None), (("--model", "sonnet"), "sonnet")],
    )
    def test_main_hands_the_model_to_call_claude(
        self, consolidator, activity_db, probe_db, extra_argv, expected
    ):
        with patch.object(consolidator, "call_claude", return_value=("[]", 42.0)) as call:
            rc = _run(consolidator, activity_db, probe_db, extra_argv)

        assert rc == 0
        want = expected or consolidator.CONSOLIDATOR_MODEL
        assert call.call_args.kwargs["model"] == want


def _envelope(result: str = "[]", **extra) -> str:
    """What `claude -p --output-format json` prints (2.1.310), trimmed."""
    payload = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 1,
        "result": result,
        "permission_denials": [],
        "usage": {
            "input_tokens": 2,
            "cache_creation_input_tokens": 768,
            "cache_read_input_tokens": 0,
            "output_tokens": 4,
        },
        "modelUsage": {"claude-opus-5-5": {}},
    }
    payload.update(extra)
    return json.dumps(payload)


class _RecordingRun:
    """Stand-in for subprocess.run that records what the child would have seen."""

    def __init__(self, stdout: str | None = None, returncode: int = 0):
        self.stdout = _envelope() if stdout is None else stdout
        self.returncode = returncode
        self.calls: list[dict] = []

    def __call__(self, cmd, **kwargs):
        cwd = kwargs.get("cwd")
        self.calls.append(
            {
                "cmd": list(cmd),
                "cwd": cwd,
                "cwd_entries": sorted(p.name for p in Path(cwd).iterdir()) if cwd else None,
                **kwargs,
            }
        )

        class _Done:
            pass

        done = _Done()
        done.returncode, done.stdout, done.stderr = self.returncode, self.stdout, ""
        return done


class TestDistillerIsLockedDown:
    """cp-distiller-bare-call (usefulness review 2026-10, section 4, rec. 3).

    The prompt is screen OCR, so any page or email on screen can carry
    instructions. The old call was `claude -p --model opus` started from
    the System32 folder: every built-in tool, every MCP server, the user's
    settings (defaultMode bypassPermissions) and ~70K tokens of estate context.
    """

    def _argv_and_call(self, consolidator, monkeypatch, run=None):
        run = run or _RecordingRun()
        monkeypatch.setattr(consolidator.subprocess, "run", run)
        consolidator.call_claude("PROMPT BODY")
        return run.calls[0]["cmd"], run.calls[0]

    def test_no_built_in_tools(self, consolidator, monkeypatch):
        argv, _ = self._argv_and_call(consolidator, monkeypatch)
        assert argv[argv.index("--tools") + 1] == ""

    def test_no_mcp_servers(self, consolidator, monkeypatch):
        argv, _ = self._argv_and_call(consolidator, monkeypatch)
        assert "--strict-mcp-config" in argv
        assert "--mcp-config" not in argv

    def test_no_claude_md_hooks_or_user_settings(self, consolidator, monkeypatch):
        argv, _ = self._argv_and_call(consolidator, monkeypatch)
        assert "--safe-mode" in argv
        assert argv[argv.index("--setting-sources") + 1] == "project"

    def test_permission_mode_is_not_bypass(self, consolidator, monkeypatch):
        argv, _ = self._argv_and_call(consolidator, monkeypatch)
        assert "--permission-mode" in argv
        assert argv[argv.index("--permission-mode") + 1] not in {"bypassPermissions", "auto"}
        assert "--dangerously-skip-permissions" not in argv
        assert "--allow-dangerously-skip-permissions" not in argv

    def test_not_bare_so_it_stays_on_the_signed_in_plan(self, consolidator, monkeypatch):
        argv, call = self._argv_and_call(consolidator, monkeypatch)
        assert "--bare" not in argv
        assert "ANTHROPIC_API_KEY" not in call["env"]
        assert "ANTHROPIC_AUTH_TOKEN" not in call["env"]

    def test_own_system_prompt_names_ocr_as_data(self, consolidator, monkeypatch):
        argv, _ = self._argv_and_call(consolidator, monkeypatch)
        system_prompt = argv[argv.index("--system-prompt") + 1]
        assert system_prompt == consolidator.DISTILLER_SYSTEM_PROMPT
        assert "data" in system_prompt.lower()

    def test_runs_from_an_empty_temp_folder_removed_after(self, consolidator, monkeypatch):
        _, call = self._argv_and_call(consolidator, monkeypatch)
        assert call["cwd"] is not None
        assert call["cwd_entries"] == []
        assert Path(call["cwd"]).resolve() != (Path(__file__).resolve().parents[1])
        assert not Path(call["cwd"]).exists()

    def test_prompt_still_travels_on_stdin_not_argv(self, consolidator, monkeypatch):
        argv, call = self._argv_and_call(consolidator, monkeypatch)
        assert call["input"] == "PROMPT BODY"
        assert "PROMPT BODY" not in argv

    def test_opus_pin_survives(self, consolidator, monkeypatch):
        argv, _ = self._argv_and_call(consolidator, monkeypatch)
        assert argv[argv.index("--model") + 1] == "opus"

    def test_returns_the_result_text_from_the_envelope(self, consolidator, monkeypatch):
        run = _RecordingRun(stdout=_envelope('[{"entity": "x", "fact": "y"}]'))
        monkeypatch.setattr(consolidator.subprocess, "run", run)
        text, _ = consolidator.call_claude("p")
        assert text == '[{"entity": "x", "fact": "y"}]'

    @pytest.mark.parametrize(
        "stdout",
        ["not json", "[]", _envelope("usage limit reached", is_error=True)],
        ids=["not-json", "not-an-object", "is-error"],
    )
    def test_a_bad_envelope_raises(self, consolidator, monkeypatch, stdout):
        monkeypatch.setattr(consolidator.subprocess, "run", _RecordingRun(stdout=stdout))
        with pytest.raises(RuntimeError):
            consolidator.call_claude("p")

    def test_usage_is_logged(self, consolidator, monkeypatch, caplog):
        monkeypatch.setattr(consolidator.subprocess, "run", _RecordingRun())
        with caplog.at_level("INFO"):
            consolidator.call_claude("p")
        assert "cache_write=768" in caplog.text

    def test_a_denied_tool_attempt_is_logged_loudly(self, consolidator, monkeypatch, caplog):
        stdout = _envelope("[]", permission_denials=[{"tool_name": "Bash"}], num_turns=2)
        monkeypatch.setattr(consolidator.subprocess, "run", _RecordingRun(stdout=stdout))
        with caplog.at_level("WARNING"):
            consolidator.call_claude("p")
        assert "Bash" in caplog.text


class TestPromptIsCondensed:
    """main() sends condensed events (cp-extraction-input-chrome-not-content).

    Fifty textless frames in one window reach the model as ONE activity line,
    while probe_runs still records the raw event count.
    """

    def test_textless_frames_fold_and_raw_count_is_recorded(
        self, consolidator, activity_db, probe_db
    ):
        _pad_to(activity_db, 51)  # 50 textless sight frames + the fixture's text row
        recorder = _PromptRecorder('[{"entity":"x","fact":"y","valid_from":1,"source_event_ids":["e1"],"confidence":0.9}]', 30.0)

        with patch.object(consolidator, "call_claude", recorder):
            assert _run(consolidator, activity_db, probe_db) == 0

        body = recorder.prompt.split("Activity log (chronological):", 1)[1]
        assert body.count(" activity app='App' win='Win' :: 50 events with no text") == 1
        assert " sight app='App'" not in body
        assert "shipped the fix" in body  # the person's own text survives
        [(events, _facts, _error, _elapsed)] = _probe_runs_rows(probe_db)
        assert events == 51


class _ReceiptRecorder(_PromptRecorder):
    """Stand in for call_claude that also reports how many prompt tokens arrived.

    ``tokens`` is a function of the prompt, so a test states the receipt as a
    share of what main() actually built, and ``None`` leaves usage_out empty.
    """

    def __init__(self, output: str, elapsed: float, tokens):
        super().__init__(output, elapsed)
        self._tokens = tokens

    def __call__(self, prompt, *args, usage_out=None, **kwargs):
        result = super().__call__(prompt, *args, **kwargs)
        if usage_out is not None and self._tokens is not None:
            usage_out.update(
                {
                    "input_tokens": 2,
                    "cache_creation_input_tokens": self._tokens(prompt),
                    "cache_read_input_tokens": 0,
                    "output_tokens": 300,
                }
            )
        return result


class TestFastEmptyWithFullReceiptIsAQuietWindow:
    """cp-consolidator-fast-empty-false-fault (2026-11-09).

    The 15s floor assumed a model needs >15s to read a big prompt before it can
    answer []. On 2026-11-08 06:30 and 2026-11-09 00:30 the CLI envelope said
    cache_write=129291 and 95261 tokens received for 233K- and 177K-char
    prompts, and [] came back in 4.7s and 9.5s. Both windows were sight-only
    (1279 and 983 sight events, 481 of 484 frames in one carrying no app or
    window). The model read them and found nothing; the floor called it a
    fault. The token count is a direct measurement of what the floor guessed
    at from time, so a full receipt clears it. No receipt keeps the floor.
    """

    def _run_with(self, consolidator, activity_db, probe_db, tokens, elapsed=4.7):
        _pad_to_incident(activity_db)
        recorder = _ReceiptRecorder("[]", elapsed, tokens)
        with patch.object(consolidator, "call_claude", recorder):
            rc = _run(consolidator, activity_db, probe_db, extra_argv=["--limit", "1500"])
        assert recorder.prompt_chars >= consolidator.MIN_PROMPT_CHARS_FOR_FLOOR
        return rc, recorder

    def test_fast_empty_with_the_prompt_received_is_quiet(
        self, consolidator, activity_db, probe_db
    ):
        rc, _ = self._run_with(consolidator, activity_db, probe_db, lambda p: len(p) // 2)
        assert rc == 0
        [(events, facts, error, elapsed_s)] = _probe_runs_rows(probe_db)
        assert (events, facts, error) == (1500, 0, None)
        assert elapsed_s == pytest.approx(4.7)

    def test_receipt_is_logged_with_the_token_count(
        self, consolidator, activity_db, probe_db, caplog
    ):
        import logging

        with caplog.at_level(logging.INFO, logger="probe.consolidator"):
            rc, rec = self._run_with(consolidator, activity_db, probe_db, lambda p: 12345)
        # 12345 tokens only clears the floor if the prompt is <= 8 * 12345 chars
        expected = 0 if 12345 * consolidator.MAX_CHARS_PER_RECEIVED_TOKEN >= rec.prompt_chars else 1
        assert rc == expected
        if rc == 0:
            assert "12347" in caplog.text  # input + cache_write + cache_read

    def test_fast_empty_with_a_tiny_receipt_is_still_a_fault(
        self, consolidator, activity_db, probe_db
    ):
        rc, _ = self._run_with(consolidator, activity_db, probe_db, lambda p: 10)
        assert rc == 1
        [(_e, _f, error, _el)] = _probe_runs_rows(probe_db)
        assert error and "implausibly fast" in error

    def test_fast_empty_with_no_usage_keeps_the_floor(self, consolidator, activity_db, probe_db):
        rc, _ = self._run_with(consolidator, activity_db, probe_db, None)
        assert rc == 1

    @pytest.mark.parametrize(("delta", "expected"), [(0, 0), (-1, 1)], ids=["at", "below"])
    def test_receipt_boundary_is_inclusive(
        self, consolidator, activity_db, probe_db, delta, expected
    ):
        ratio = consolidator.MAX_CHARS_PER_RECEIVED_TOKEN

        def tokens(prompt: str) -> int:
            # total received = 2 (input) + this; make 8 * total land exactly on len(prompt)
            need = -(-len(prompt) // ratio)  # ceil
            return need - 2 + delta

        rc, _ = self._run_with(consolidator, activity_db, probe_db, tokens)
        assert rc == expected


class TestCallClaudeReportsUsage:
    def test_usage_out_is_filled_from_the_envelope(self, consolidator, monkeypatch):
        monkeypatch.setattr(consolidator.subprocess, "run", _RecordingRun())
        usage: dict = {}
        consolidator.call_claude("p", usage_out=usage)
        assert usage["cache_creation_input_tokens"] == 768
        assert usage["input_tokens"] == 2
        assert consolidator.prompt_tokens_received(usage) == 770

    def test_no_usage_in_envelope_leaves_none(self, consolidator, monkeypatch):
        monkeypatch.setattr(consolidator.subprocess, "run", _RecordingRun(stdout=_envelope(usage=None)))
        usage: dict = {}
        consolidator.call_claude("p", usage_out=usage)
        assert consolidator.prompt_tokens_received(usage) is None

    @pytest.mark.parametrize("bad", [{}, {"output_tokens": 5}, {"input_tokens": "2"}, {"input_tokens": True}])
    def test_received_is_none_without_integer_input_counts(self, consolidator, bad):
        assert consolidator.prompt_tokens_received(bad) is None
