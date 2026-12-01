# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Jerard Ventures LLC

"""Tests for context vocabulary builder — extracts project names for Voice."""

import json
from pathlib import Path

from contextpulse_voice.context_vocab import (
    _extract_names_from_context,
    _split_camel_to_phrase,
    build_context_vocabulary,
    find_stale_harvested_garbage,
    get_context_entries,
    get_known_proper_nouns,
    is_safe_harvested_phrase,
    merge_terms_to_context_vocab,
    rebuild_context_vocabulary,
)


class TestSplitCamelToPhrase:
    """Tests for CamelCase → space-separated phrase splitting."""

    def test_two_parts(self):
        assert _split_camel_to_phrase("ContextPulse") == "context pulse"

    def test_three_parts(self):
        assert _split_camel_to_phrase("TaskRunner") == "task runner"

    def test_with_co_suffix(self):
        assert _split_camel_to_phrase("WeatherApp") == "weather app"

    def test_multi_part(self):
        assert _split_camel_to_phrase("DataPipeline") == "data pipeline"

    def test_single_word_returns_none(self):
        assert _split_camel_to_phrase("Projects") is None

    def test_acronym_returns_none(self):
        assert _split_camel_to_phrase("AWS") is None

    def test_short_result_returns_none(self):
        assert _split_camel_to_phrase("HiLo") is None  # "hi lo" = 5 chars, too short

    def test_all_lower_returns_none(self):
        assert _split_camel_to_phrase("projects") is None

    def test_music_player(self):
        assert _split_camel_to_phrase("MusicPlayer") == "music player"

    def test_code_review(self):
        result = _split_camel_to_phrase("CodeReviewBot")
        assert result is not None
        assert "code" in result

    def test_task_manager(self):
        assert _split_camel_to_phrase("TaskManager") == "task manager"


class TestIsSafeHarvestedPhrase:
    """Regression tests for cp-vocab-camelcases-common-phrases.

    2026-08-21: David said "update your skills regarding day trading" and the
    paster wrote "regarding DayTrading" -- an ordinary 3-word English phrase that
    had been harvested into vocabulary_context.json as a permanent Whisper
    vocabulary substitution just because it appeared CamelCase-collapsed
    ("DayTradingStrategies") somewhere in OCR or clipboard text.
    """

    def test_rejects_three_word_ordinary_phrase(self):
        # The exact reported bug: "day trading strategies" -> "DayTradingStrategies"
        assert is_safe_harvested_phrase("day trading strategies") is False

    def test_rejects_ocr_whitespace_collapse_artifact(self):
        # "So I have" losing its spaces during OCR -> "SoIhave" -> split gives
        # "so" + "ihave"; "ihave" alone isn't long enough to trip a word-length
        # guard, so use a real observed artifact with a genuinely long token.
        assert is_safe_harvested_phrase("checkedforlast run atnewerthanmywrite") is False

    def test_accepts_two_word_product_name(self):
        assert is_safe_harvested_phrase("nimbus flow") is True

    def test_accepts_short_single_word(self):
        assert is_safe_harvested_phrase("hilo") is True

    def test_rejects_empty_phrase(self):
        assert is_safe_harvested_phrase("") is False

    def test_boundary_word_length_accepted(self):
        # Exactly _MAX_HARVESTED_WORD_LENGTH (12) chars is still accepted.
        assert is_safe_harvested_phrase("a" * 12) is True

    def test_boundary_word_length_rejected(self):
        # One char over the limit is rejected.
        assert is_safe_harvested_phrase("a" * 13) is False

    def test_boundary_word_count_accepted(self):
        assert is_safe_harvested_phrase("word one two") is False  # 3 words
        assert is_safe_harvested_phrase("word one") is True  # 2 words


class TestExtractNamesFromContext:
    """Tests for extracting proper nouns from PROJECT_CONTEXT.md content."""

    def test_finds_camel_case(self):
        text = "This is about ContextPulse and TaskRunner integration."
        names = _extract_names_from_context(text)
        assert "ContextPulse" in names
        assert "TaskRunner" in names

    def test_ignores_short_words(self):
        text = "The MyApp tool."
        names = _extract_names_from_context(text)
        assert "MyApp" not in names  # Only 5 chars

    def test_finds_quoted_names(self):
        text = 'The product is called "MusicPlayer" and it streams audio.'
        names = _extract_names_from_context(text)
        assert "MusicPlayer" in names

    def test_empty_text(self):
        assert _extract_names_from_context("") == []

    def test_no_camel_case(self):
        assert _extract_names_from_context("just plain text here") == []


class TestBuildContextVocabulary:
    """Tests for scanning project directories."""

    def test_scans_project_dirs(self, tmp_path):
        # Create mock project directories
        (tmp_path / "ContextPulse").mkdir()
        (tmp_path / "TaskRunner").mkdir()
        (tmp_path / "simple").mkdir()  # lowercase, should not generate entry

        vocab = build_context_vocabulary(tmp_path, skills_dirs=[])
        assert "context pulse" in vocab
        assert vocab["context pulse"] == "ContextPulse"
        assert "task runner" in vocab
        assert vocab["task runner"] == "TaskRunner"

    def test_skips_hidden_dirs(self, tmp_path):
        (tmp_path / ".git").mkdir()
        vocab = build_context_vocabulary(tmp_path, skills_dirs=[])
        assert len(vocab) == 0

    def test_skips_common_phrases(self, tmp_path):
        (tmp_path / "StockMarket").mkdir()
        vocab = build_context_vocabulary(tmp_path, skills_dirs=[])
        # "stock market" is in _COMMON_PHRASES
        assert "stock market" not in vocab

    def test_extracts_from_project_context(self, tmp_path):
        proj = tmp_path / "MyProject"
        proj.mkdir()
        ctx = proj / "PROJECT_CONTEXT.md"
        ctx.write_text(
            "# MyProject\n\nThis uses MusicPlayer for audio streaming.\n",
            encoding="utf-8",
        )
        vocab = build_context_vocabulary(tmp_path, skills_dirs=[])
        assert "music player" in vocab

    def test_nonexistent_root_returns_empty(self):
        vocab = build_context_vocabulary(Path("/nonexistent/path"), skills_dirs=[])
        assert vocab == {}

    def test_dir_name_priority_over_context_extract(self, tmp_path):
        """Directory name entry should not be overwritten by context extract."""
        proj = tmp_path / "ContextPulse"
        proj.mkdir()
        ctx = proj / "PROJECT_CONTEXT.md"
        # Even if context mentions a different casing
        ctx.write_text("# ContextPulse\n\n", encoding="utf-8")
        vocab = build_context_vocabulary(tmp_path, skills_dirs=[])
        assert vocab["context pulse"] == "ContextPulse"

    def test_project_context_survives_utf8_bom(self, tmp_path):
        """A PROJECT_CONTEXT.md saved with a UTF-8 BOM must still be
        scanned for proper nouns -- same class as the vocab-file BOM fix
        (cp-vocab-add-plaud). A different dir name (not "MyProject") keeps
        this test from passing merely off the directory-name entry."""
        proj = tmp_path / "SomeDir"
        proj.mkdir()
        ctx = proj / "PROJECT_CONTEXT.md"
        ctx.write_bytes(
            b"\xef\xbb\xbf"
            + "# SomeDir\n\nThis uses MusicPlayer for audio streaming.\n".encode("utf-8")
        )
        vocab = build_context_vocabulary(tmp_path, skills_dirs=[])
        assert "music player" in vocab

    def test_skill_file_survives_utf8_bom(self, tmp_path):
        """A SKILL.md saved with a UTF-8 BOM must still be scanned for
        proper nouns -- same class as the vocab-file BOM fix
        (cp-vocab-add-plaud)."""
        skills_dir = tmp_path / "skills"
        skill_dir = skills_dir / "some-skill"
        skill_dir.mkdir(parents=True)
        skill_file = skill_dir / "SKILL.md"
        skill_file.write_bytes(
            b"\xef\xbb\xbf"
            + "---\nname: some-skill\n---\n\nUses NimbusFlow for orchestration.\n".encode(
                "utf-8"
            )
        )
        vocab = build_context_vocabulary(tmp_path / "empty", skills_dirs=[skills_dir])
        assert "nimbus flow" in vocab


class TestFindStaleHarvestedGarbage:
    """Regression tests for cp-vocab-context-file-has-existing-garbage.

    is_safe_harvested_phrase() (added for cp-vocab-camelcases-common-phrases)
    only guards NEW harvested entries -- merge_terms_to_context_vocab() is
    additive-only, so entries harvested before the guard existed are still
    sitting in the live file even though the guard would reject them today.
    find_stale_harvested_garbage() identifies that class without touching
    anything a fresh directory/skills scan can explain, since scan-sourced
    entries never go through the harvested-phrase guard at all.
    """

    def test_flags_pre_guard_ocr_artifact(self, tmp_path):
        entries = {"checkedforlast run atnewerthanmywrite": "CheckedForLastRunAtNewerThanMyWrite"}
        garbage = find_stale_harvested_garbage(entries, projects_root=tmp_path, skills_dirs=[])
        assert "checkedforlast run atnewerthanmywrite" in garbage

    def test_flags_pre_guard_three_word_phrase(self, tmp_path):
        entries = {"day trading strategies": "DayTradingStrategies"}
        garbage = find_stale_harvested_garbage(entries, projects_root=tmp_path, skills_dirs=[])
        assert "day trading strategies" in garbage

    def test_does_not_flag_entry_that_passes_current_guard(self, tmp_path):
        entries = {"nimbus flow": "NimbusFlow"}
        garbage = find_stale_harvested_garbage(entries, projects_root=tmp_path, skills_dirs=[])
        assert "nimbus flow" not in garbage

    def test_does_not_flag_scan_sourced_entry_even_if_it_would_fail_the_guard(self, tmp_path):
        # A real project name that is legitimately long / multi-word must survive
        # even though it would fail is_safe_harvested_phrase() -- scan-sourced
        # entries are never subject to that guard (see the guard's own docstring).
        (tmp_path / "SupercalifragilisticExpialidociousProject").mkdir()
        vocab = build_context_vocabulary(tmp_path, skills_dirs=[])
        long_key = next(iter(vocab))  # the scan's own derived key
        entries = dict(vocab)
        garbage = find_stale_harvested_garbage(entries, projects_root=tmp_path, skills_dirs=[])
        assert long_key not in garbage

    def test_empty_entries_returns_empty(self, tmp_path):
        assert find_stale_harvested_garbage({}, projects_root=tmp_path, skills_dirs=[]) == {}

    def test_defaults_to_live_context_entries_when_none_passed(self, monkeypatch, tmp_path):
        context_file = tmp_path / "vocabulary_context.json"
        context_file.write_text(
            json.dumps({"day trading strategies": "DayTradingStrategies"}),
            encoding="utf-8",
        )
        from contextpulse_voice import context_vocab as cv

        monkeypatch.setattr(cv, "CONTEXT_VOCAB_FILE", context_file)
        garbage = find_stale_harvested_garbage(projects_root=tmp_path, skills_dirs=[])
        assert garbage == {"day trading strategies": "DayTradingStrategies"}


class TestRebuildAndGet:
    """Tests for rebuild, get_context_entries, and get_known_proper_nouns."""

    def test_rebuild_writes_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "contextpulse_voice.context_vocab.CONTEXT_VOCAB_FILE",
            tmp_path / "vocabulary_context.json",
        )
        monkeypatch.setattr(
            "contextpulse_voice.context_vocab.VOICE_DATA_DIR",
            tmp_path,
        )

        projects = tmp_path / "projects"
        projects.mkdir()
        (projects / "ContextPulse").mkdir()
        (projects / "TaskRunner").mkdir()

        count = rebuild_context_vocabulary(projects)
        assert count >= 2

        vocab_file = tmp_path / "vocabulary_context.json"
        assert vocab_file.exists()
        data = json.loads(vocab_file.read_text())
        assert "context pulse" in data

    def test_rebuild_preserves_harvested_entries(self, tmp_path, monkeypatch):
        """Regression: the rebuild used to clobber OCR/clipboard-harvested terms.

        Both the project scan and the harvesters write vocabulary_context.json;
        build_context_vocabulary() starts from an empty dict, so a non-preserving
        write silently discarded every harvested term (55 OCR terms harvested on
        2026-08-14 while the file stayed at exactly 98 entries).
        """
        vocab_file = tmp_path / "vocabulary_context.json"
        monkeypatch.setattr(
            "contextpulse_voice.context_vocab.CONTEXT_VOCAB_FILE",
            vocab_file,
        )
        monkeypatch.setattr(
            "contextpulse_voice.context_vocab.VOICE_DATA_DIR",
            tmp_path,
        )
        vocab_file.write_text(
            json.dumps({"harvested term": "HarvestedTerm"}),
            encoding="utf-8",
        )

        projects = tmp_path / "projects"
        projects.mkdir()
        (projects / "ContextPulse").mkdir()

        rebuild_context_vocabulary(projects)

        data = json.loads(vocab_file.read_text())
        assert data["harvested term"] == "HarvestedTerm"
        assert "context pulse" in data

    def test_rebuild_scan_wins_over_stale_existing_value(self, tmp_path, monkeypatch):
        """A renamed project must propagate — preservation is not a freeze."""
        vocab_file = tmp_path / "vocabulary_context.json"
        monkeypatch.setattr(
            "contextpulse_voice.context_vocab.CONTEXT_VOCAB_FILE",
            vocab_file,
        )
        monkeypatch.setattr(
            "contextpulse_voice.context_vocab.VOICE_DATA_DIR",
            tmp_path,
        )
        vocab_file.write_text(
            json.dumps({"context pulse": "ContextPulseOld"}),
            encoding="utf-8",
        )

        projects = tmp_path / "projects"
        projects.mkdir()
        (projects / "ContextPulse").mkdir()

        rebuild_context_vocabulary(projects)

        data = json.loads(vocab_file.read_text())
        assert data["context pulse"] == "ContextPulse"

    def test_rebuild_without_preserve_drops_existing(self, tmp_path, monkeypatch):
        vocab_file = tmp_path / "vocabulary_context.json"
        monkeypatch.setattr(
            "contextpulse_voice.context_vocab.CONTEXT_VOCAB_FILE",
            vocab_file,
        )
        monkeypatch.setattr(
            "contextpulse_voice.context_vocab.VOICE_DATA_DIR",
            tmp_path,
        )
        vocab_file.write_text(
            json.dumps({"harvested term": "HarvestedTerm"}),
            encoding="utf-8",
        )

        projects = tmp_path / "projects"
        projects.mkdir()
        (projects / "ContextPulse").mkdir()

        rebuild_context_vocabulary(projects, preserve_existing=False)

        data = json.loads(vocab_file.read_text())
        assert "harvested term" not in data

    def test_merge_terms_adds_only_new_keys(self, tmp_path, monkeypatch):
        vocab_file = tmp_path / "vocabulary_context.json"
        monkeypatch.setattr(
            "contextpulse_voice.context_vocab.CONTEXT_VOCAB_FILE",
            vocab_file,
        )
        monkeypatch.setattr(
            "contextpulse_voice.context_vocab.VOICE_DATA_DIR",
            tmp_path,
        )
        vocab_file.write_text(
            json.dumps({"context pulse": "ContextPulse"}),
            encoding="utf-8",
        )

        added = merge_terms_to_context_vocab(
            [
                {"phrase": "context pulse", "term": "ContextPulseX"},
                {"phrase": "nimbus flow", "term": "NimbusFlow"},
            ]
        )

        assert added == 1
        data = json.loads(vocab_file.read_text())
        assert data["context pulse"] == "ContextPulse"
        assert data["nimbus flow"] == "NimbusFlow"

    def test_merge_rejects_unsafe_harvested_phrase(self, tmp_path, monkeypatch):
        """Regression: cp-vocab-camelcases-common-phrases.

        merge_terms_to_context_vocab is the single funnel both the OCR and
        clipboard harvesters write through -- it must reject an ordinary
        multi-word English phrase even if a caller's own pre-filter misses it.
        """
        vocab_file = tmp_path / "vocabulary_context.json"
        monkeypatch.setattr(
            "contextpulse_voice.context_vocab.CONTEXT_VOCAB_FILE",
            vocab_file,
        )
        monkeypatch.setattr(
            "contextpulse_voice.context_vocab.VOICE_DATA_DIR",
            tmp_path,
        )
        vocab_file.write_text(json.dumps({}), encoding="utf-8")

        added = merge_terms_to_context_vocab(
            [
                {"phrase": "day trading strategies", "term": "DayTradingStrategies"},
                {"phrase": "nimbus flow", "term": "NimbusFlow"},
            ]
        )

        assert added == 1
        data = json.loads(vocab_file.read_text())
        assert "day trading strategies" not in data
        assert data["nimbus flow"] == "NimbusFlow"

    def test_get_context_entries_empty(self, monkeypatch, tmp_path):
        monkeypatch.setattr(
            "contextpulse_voice.context_vocab.CONTEXT_VOCAB_FILE",
            tmp_path / "nonexistent.json",
        )
        assert get_context_entries() == {}

    def test_get_context_entries_survives_utf8_bom(self, monkeypatch, tmp_path):
        """A UTF-8 BOM on vocabulary_context.json must not read as empty --
        same-class bug fixed across the voice package's other vocab readers."""
        vocab_file = tmp_path / "vocabulary_context.json"
        vocab_file.write_bytes(
            b"\xef\xbb\xbf" + json.dumps({"context pulse": "ContextPulse"}).encode("utf-8")
        )
        monkeypatch.setattr(
            "contextpulse_voice.context_vocab.CONTEXT_VOCAB_FILE",
            vocab_file,
        )
        assert get_context_entries() == {"context pulse": "ContextPulse"}

    def test_get_known_proper_nouns(self, monkeypatch, tmp_path):
        vocab_file = tmp_path / "vocabulary_context.json"
        vocab_file.write_text(
            json.dumps({"context pulse": "ContextPulse", "task runner": "TaskRunner"}),
        )
        monkeypatch.setattr(
            "contextpulse_voice.context_vocab.CONTEXT_VOCAB_FILE",
            vocab_file,
        )
        nouns = get_known_proper_nouns()
        assert "ContextPulse" in nouns
        assert "TaskRunner" in nouns


class TestVocabularyMerge:
    """Tests for three-way merge in vocabulary.py (user > learned > context)."""

    def test_context_vocab_loaded(self, monkeypatch, tmp_path):
        from contextpulse_voice import vocabulary

        # Set up user vocab
        user_file = tmp_path / "vocabulary.json"
        user_file.write_text(json.dumps({"git hub": "GitHub"}))
        monkeypatch.setattr(vocabulary, "VOCAB_FILE", user_file)

        # No learned vocab
        learned_file = tmp_path / "vocabulary_learned.json"
        monkeypatch.setattr(vocabulary, "LEARNED_VOCAB_FILE", learned_file)

        # Context vocab
        context_file = tmp_path / "vocabulary_context.json"
        context_file.write_text(
            json.dumps({"context pulse": "ContextPulse", "task runner": "TaskRunner"})
        )
        monkeypatch.setattr(vocabulary, "CONTEXT_VOCAB_FILE", context_file)
        # Context entries apply when the directory/skills scan produces them.
        from contextpulse_voice import context_vocab
        monkeypatch.setattr(context_vocab, "scanned_keys",
                            lambda: frozenset({"context pulse", "task runner"}))

        data = vocabulary._load_vocabulary()
        assert data["git hub"] == "GitHub"
        assert data["context pulse"] == "ContextPulse"
        assert data["task runner"] == "TaskRunner"

    def test_user_overrides_context(self, monkeypatch, tmp_path):
        from contextpulse_voice import vocabulary

        user_file = tmp_path / "vocabulary.json"
        user_file.write_text(json.dumps({"context pulse": "CP"}))
        monkeypatch.setattr(vocabulary, "VOCAB_FILE", user_file)

        learned_file = tmp_path / "vocabulary_learned.json"
        monkeypatch.setattr(vocabulary, "LEARNED_VOCAB_FILE", learned_file)

        context_file = tmp_path / "vocabulary_context.json"
        context_file.write_text(json.dumps({"context pulse": "ContextPulse"}))
        monkeypatch.setattr(vocabulary, "CONTEXT_VOCAB_FILE", context_file)

        data = vocabulary._load_vocabulary()
        # User entry takes priority
        assert data["context pulse"] == "CP"

    def test_learned_overrides_context(self, monkeypatch, tmp_path):
        from contextpulse_voice import vocabulary

        user_file = tmp_path / "vocabulary.json"
        user_file.write_text(json.dumps({}))
        monkeypatch.setattr(vocabulary, "VOCAB_FILE", user_file)

        learned_file = tmp_path / "vocabulary_learned.json"
        learned_file.write_text(json.dumps({"context pulse": "ContextPulse-learned"}))
        monkeypatch.setattr(vocabulary, "LEARNED_VOCAB_FILE", learned_file)

        context_file = tmp_path / "vocabulary_context.json"
        context_file.write_text(json.dumps({"context pulse": "ContextPulse"}))
        monkeypatch.setattr(vocabulary, "CONTEXT_VOCAB_FILE", context_file)

        data = vocabulary._load_vocabulary()
        # Learned takes priority over context
        assert data["context pulse"] == "ContextPulse-learned"
