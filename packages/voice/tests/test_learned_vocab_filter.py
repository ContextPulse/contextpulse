# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""Learned vocabulary entries that only do harm never rewrite a dictation.

The cases are entries the learner really wrote into his file (2026-11-29).
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from contextpulse_voice import context_vocab, vocabulary
from contextpulse_voice.vocabulary import usable_learned

PROJECTS = ["ContextPulse", "BirdHouseCo", "MyGarden"]


@pytest.fixture(autouse=True)
def _projects(monkeypatch):
    monkeypatch.setattr(context_vocab, "project_names", lambda root=None: list(PROJECTS))


class TestUsableLearned:
    def test_keeps_a_join_that_is_a_project(self):
        got = usable_learned({"context pulse": "ContextPulse", "bird house co": "BirdHouseCo"}, set())
        assert got == {"context pulse": "ContextPulse", "bird house co": "BirdHouseCo"}

    @pytest.mark.parametrize("key,val", [
        ("akme ventures", "AkmeVentures"),
        ("sales planning", "SalesPlanning"),
        ("claude code", "ClaudeCode"),
        ("the obsidian", "TheObsidian"),
        ("bright ha", "BrightHa"),
    ])
    def test_drops_phrases_merely_run_together(self, key, val):
        assert usable_learned({key: val}, set()) == {}

    @pytest.mark.parametrize("key,val", [
        (".", "/files/assets"),
        ("r.", "andthenwewouldsay,butifwehadtochoosetheotherone"),
        ("ve.", "ve"),
        ("mber.", "napi"),
        ("lawd.", "andmorelatelywiththenewtoolwecanreadthoseupdatesnow"),
    ])
    def test_drops_fragments(self, key, val):
        assert usable_learned({key: val}, set()) == {}

    def test_keeps_a_real_spelling_fix(self):
        assert usable_learned({"akme ventures": "Acme Ventures"}, set()) == {
            "akme ventures": "Acme Ventures"}

    def test_a_join_he_chose_himself_is_attested(self):
        assert usable_learned({"agent vault": "AgentVault"}, {"AgentVault"}) == {"agent vault": "AgentVault"}

    def test_non_strings_are_ignored(self):
        assert usable_learned({"x": 3, "context pulse": "ContextPulse"}, set()) == {  # type: ignore[dict-item]
            "context pulse": "ContextPulse"}


def test_apply_vocabulary_ignores_the_harmful_entries(tmp_path):
    """End to end over files shaped like his: no fragment or run-together rewrite survives."""
    user = tmp_path / "vocabulary.json"
    learned = tmp_path / "vocabulary_learned.json"
    user.write_text(json.dumps({}), encoding="utf-8")
    learned.write_text(json.dumps({
        "bird house co": "BirdHouseCo", ".": "/files/assets",
        "akme ventures": "AkmeVentures", "sales planning": "SalesPlanning",
    }), encoding="utf-8")
    with patch.object(vocabulary, "VOICE_DATA_DIR", tmp_path), \
            patch.object(vocabulary, "VOCAB_FILE", user), \
            patch.object(vocabulary, "LEARNED_VOCAB_FILE", learned), \
            patch.object(vocabulary, "CONTEXT_VOCAB_FILE", tmp_path / "none.json"), \
            patch.object(vocabulary, "common_words", lambda: frozenset()):
        vocabulary._compiled_patterns = None
        vocabulary._index_cache = None
        try:
            out = vocabulary.apply_vocabulary(
                "Version 3.5 of Akme Ventures, and bird house co sales planning.")
        finally:
            vocabulary._compiled_patterns = None
            vocabulary._index_cache = None
    assert "3.5" in out
    assert "AkmeVentures" not in out and "SalesPlanning" not in out
    assert "BirdHouseCo" in out
