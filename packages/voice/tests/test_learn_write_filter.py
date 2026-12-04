# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""No learner writes an entry the loader would refuse to apply.

The loader has filtered harmful learned entries since 2026-11-29
(usable_learned); the learners kept writing them (cp-learner-writes-junk-vocab).
Each writer of vocabulary_learned.json is driven here with one real junk pair
from his file and one real spelling fix, and must store only the fix.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from contextpulse_voice import analyzer, consolidator, context_vocab, session_learner, vocabulary
from contextpulse_voice.vocabulary import learnable

JUNK = {".": "/files/assets", "sales planning": "SalesPlanning"}
GOOD = {"akme ventures": "Acme Ventures"}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """No real project folders and no real vocabulary.json decide what is attested."""
    monkeypatch.setattr(context_vocab, "project_names", lambda root=None: ["ContextPulse"])
    user = tmp_path / "vocabulary.json"
    user.write_text(json.dumps({"agent vault": "AgentVault"}), encoding="utf-8")
    monkeypatch.setattr(vocabulary, "VOCAB_FILE", user)


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


class TestLearnable:
    def test_keeps_a_fix_and_refuses_junk(self):
        assert learnable({**JUNK, **GOOD}) == GOOD

    def test_a_join_in_his_own_vocabulary_is_kept(self):
        assert learnable({"agent vault": "AgentVault"}) == {"agent vault": "AgentVault"}

    def test_empty_is_empty(self):
        assert learnable({}) == {}

    def test_unreadable_user_vocabulary_falls_back_to_defaults(self, tmp_path, monkeypatch):
        bad = tmp_path / "broken.json"
        bad.write_text("{not json", encoding="utf-8")
        monkeypatch.setattr(vocabulary, "VOCAB_FILE", bad)
        assert learnable({**JUNK, **GOOD}) == GOOD


def test_session_learner_writes_only_the_fix(tmp_path, monkeypatch):
    learned = tmp_path / "vocabulary_learned.json"
    monkeypatch.setattr(session_learner, "LEARNED_VOCAB_FILE", learned)
    monkeypatch.setattr(session_learner, "VOICE_DATA_DIR", tmp_path)
    items = [{"original": k, "corrected": v, "count": 3} for k, v in {**JUNK, **GOOD}.items()]
    session_learner._write_learned(items)
    assert _read(learned) == GOOD


def test_session_learner_writes_nothing_when_all_is_junk(tmp_path, monkeypatch):
    learned = tmp_path / "vocabulary_learned.json"
    monkeypatch.setattr(session_learner, "LEARNED_VOCAB_FILE", learned)
    monkeypatch.setattr(session_learner, "VOICE_DATA_DIR", tmp_path)
    session_learner._write_learned([{"original": k, "corrected": v, "count": 3} for k, v in JUNK.items()])
    assert not learned.exists()


def test_cross_modal_miner_writes_only_the_fix(tmp_path, monkeypatch):
    learned = tmp_path / "vocabulary_learned.json"
    monkeypatch.setattr(consolidator, "LEARNED_VOCAB_FILE", learned)
    monkeypatch.setattr(consolidator, "VOICE_DATA_DIR", tmp_path)
    # The miner's own floor is 6 characters, so the junk here is the run-together join.
    items = [
        {"original": "sales planning", "corrected": "SalesPlanning", "confidence": 0.9, "source": "x"},
        {"original": "akme ventures", "corrected": "Acme Ventures", "confidence": 0.9, "source": "x"},
    ]
    consolidator._write_cross_modal_learned(items)
    assert _read(learned) == GOOD


def test_analyzer_run_writes_only_the_fix(tmp_path, monkeypatch):
    learned = tmp_path / "vocabulary_learned.json"
    monkeypatch.setattr(analyzer, "LEARNED_VOCAB_FILE", learned)
    monkeypatch.setattr(analyzer, "VOICE_DATA_DIR", tmp_path)
    monkeypatch.setattr(analyzer, "USER_PROFILE_FILE", tmp_path / "profile.json")
    with patch.object(analyzer, "load_entries_from_eventbus", return_value=[{"raw": "x", "cleaned": "x"}]), \
            patch.object(analyzer, "find_corrections", return_value={}), \
            patch.object(analyzer, "analyze_with_llm", return_value={**JUNK, **GOOD}), \
            patch.object(analyzer, "build_user_profile", return_value={}), \
            patch.object(analyzer, "_load_existing_vocab", return_value={}):
        summary = analyzer.run(dry_run=False)
    assert _read(learned) == GOOD
    assert summary["added"] == GOOD


def test_analyzer_dry_run_reports_only_the_fix(tmp_path, monkeypatch):
    with patch.object(analyzer, "load_entries_from_eventbus", return_value=[{"raw": "x", "cleaned": "x"}]), \
            patch.object(analyzer, "find_corrections", return_value={}), \
            patch.object(analyzer, "analyze_with_llm", return_value={**JUNK, **GOOD}), \
            patch.object(analyzer, "build_user_profile", return_value={}), \
            patch.object(analyzer, "_load_existing_vocab", return_value={}):
        summary = analyzer.run(dry_run=True)
    assert summary["would_add"] == GOOD
