# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""The improved rule cleanup, the near-miss term matcher and the model router.

Ported from the 2026-11-28 cleanup study (rules Q 71.9 at ~10 ms). The
hand-written cases are the study's own self-correction and disfluency set.
"""

from __future__ import annotations

import time

import pytest
from contextpulse_voice import vocabulary
from contextpulse_voice.cleanup import (
    TERMS_SYSTEM_PROMPT,
    clean_basic,
    drop_repeats,
    strip_leading_filler,
)
from contextpulse_voice.llm_backend import LLMResult
from contextpulse_voice.routed_cleanup import RoutedSentenceCleaner, route_reason
from contextpulse_voice.vocabulary import TermIndex

# ── repeats and stutters ───────────────────────────────────────────────


@pytest.mark.parametrize(("raw", "want"), [
    ("we, we should", "we should"),
    ("the the the cache", "the cache"),
    ("I, I think", "I think"),
    ("we should, we should ship", "we should ship"),
    ("can you, can you check", "can you check"),
])
def test_repeats_and_stutters_collapse(raw, want):
    assert drop_repeats(raw) == want


@pytest.mark.parametrize("raw", [
    "what it is is a test",
    "he had had enough",
    "I know that that works",
    "dial 5 5 5 1 2",
    "version 2 2 of it",
])
def test_doubles_that_are_correct_english_or_numbers_are_kept(raw):
    assert drop_repeats(raw) == raw


# Whisper writes a pause as an ellipsis or a full stop, so "I, I think we
# should, we should ship it" comes back as "I... I think we should. We should
# ship it today." (2026-11-28 bench, synthetic speech).
@pytest.mark.parametrize(("raw", "want"), [
    ("I... I think", "I think"),
    ("I…I think", "I think"),
    ("we should... we should ship", "we should ship"),
    ("the… the cache", "the cache"),
    ("we should. We should ship it", "we should ship it"),
    ("I think we should. We should ship it today.", "I think we should ship it today."),
])
def test_repeats_across_an_ellipsis_or_a_restart_stop_collapse(raw, want):
    assert drop_repeats(raw) == want


def test_whisper_punctuated_restart_is_cleaned_end_to_end():
    raw = "I... I think we should. We should ship it today."
    assert clean_basic(raw) == "I think we should ship it today."


@pytest.mark.parametrize("raw", [
    "Yes. Yes.",                       # emphasis, nothing follows
    "It works. It works.",             # a repeated sentence, not a restart
    "I said no. No means no.",         # one word across a stop is emphasis
    "Run the tests. The tests pass.",  # the stop ends a sentence; halves differ
    "Is that right. That is right.",   # halves differ
    "Fix the cache. The cache is slow.",  # determiner-led: a new subject
])
def test_a_full_stop_between_sentences_is_not_merged(raw):
    assert drop_repeats(raw) == raw


# ── the leading filler ─────────────────────────────────────────────────


@pytest.mark.parametrize(("raw", "want"), [
    ("So, the cache is slow.", "The cache is slow."),
    ("okay, let's ship it.", "Let's ship it."),
    ("Well, it works.", "It works."),
    ("Alright, done.", "Done."),
])
def test_one_leading_filler_is_dropped(raw, want):
    assert strip_leading_filler(raw) == want


@pytest.mark.parametrize("raw", [
    "Well water is cold.",       # "well" needs a comma to be a filler
    "All right angles are 90.",
    "So.",                       # nothing after it to keep
])
def test_a_leading_word_that_is_not_a_filler_is_kept(raw):
    assert strip_leading_filler(raw) == raw


def test_only_one_leading_filler_goes():
    assert strip_leading_filler("So, okay, we start.") == "Okay, we start."


# ── clean_basic end to end (the study's hand cases) ────────────────────


@pytest.mark.parametrize(("raw", "want"), [
    ("I, I think we should, we should ship it today.", "I think we should ship it today."),
    ("So, um, the main thing is, uh, the cache is too slow.", "The main thing is the cache is too slow."),
    ("Can you, can you check the logs from last night?", "Can you check the logs from last night?"),
    ("Um, so basically, uh, the test passed on Windows.", "The test passed on Windows."),
])
def test_clean_basic_removes_the_disfluencies(raw, want):
    assert clean_basic(raw) == want


def test_clean_basic_can_leave_the_lead_for_a_later_pass():
    assert clean_basic("So, the cache.", strip_lead=False) == "So, the cache."


def test_clean_basic_still_handles_empty_and_tiny_input():
    assert clean_basic("") == ""
    assert clean_basic("ok") == "Ok."


# ── the near-miss matcher ──────────────────────────────────────────────

IDX = TermIndex(["ContextPulse", "CookTrader", "NoteGrid", "Mycroft", "Trading", "Kubernetes"])


@pytest.mark.parametrize(("text", "want"), [
    ("I fixed contex pulse today.", "I fixed ContextPulse today."),
    ("open note grid now", "open NoteGrid now"),
    ("open jot feild now", "open jot feild now"),  # a transposition scores 0.875, under the cutoff
    ("(contex pulse).", "(ContextPulse)."),
    ("deploy to kubernetis.", "deploy to Kubernetes."),
])
def test_a_near_miss_of_a_known_term_is_replaced(text, want):
    assert IDX.snap(text) == want


@pytest.mark.parametrize("text", [
    "my croft is here",            # would swallow "my"
    "the ContextPulses are up",    # plural of a term
    "trading is fun",              # already the term, lower case kept
    "see C:/contex/pulse now",     # a path is not words
    "mail contex@pulse.com",       # nor is an address
    "contex, pulse",               # punctuation inside the span
    "hello world",
    "",
])
def test_the_matcher_leaves_everything_else_alone(text):
    assert IDX.snap(text) == text


def test_an_empty_index_changes_nothing():
    assert TermIndex([]).snap("contex pulse") == "contex pulse"


def test_terms_shorter_than_six_letters_are_not_indexed():
    assert "cat" not in TermIndex(["Cat", "Docker"]).keyed
    assert "docker" in TermIndex(["Cat", "Docker"]).keyed


def test_near_flags_a_near_miss_but_not_the_exact_term_or_plain_words():
    assert IDX.near("I fixed contex pulse")
    assert not IDX.near("I fixed ContextPulse")
    assert not IDX.near("I went to the shop")


def test_candidates_are_the_nearest_terms_first_and_capped():
    c = IDX.candidates("contex pulse and cook trades", k=2)
    assert len(c) == 2
    assert set(c) == {"ContextPulse", "CookTrader"}
    assert IDX.candidates("zzz qqq", k=15) == []


def test_snap_is_fast_on_a_big_vocabulary():
    big = TermIndex([f"Term{chr(97 + i % 26)}{chr(97 + i // 26 % 26)}word{i}" for i in range(2500)])
    text = " ".join(["we should check the deployment pipeline before lunch"] * 6)
    t0 = time.perf_counter()
    big.snap(text)
    assert time.perf_counter() - t0 < 0.25


def test_apply_vocabulary_runs_exact_mappings_then_the_matcher():
    saved = vocabulary._compiled_patterns
    try:
        vocabulary._compiled_patterns = vocabulary._compile_patterns(
            {"note grid": "NoteGrid", "contex pulse": "ContextPulse"})
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(vocabulary, "_get_patterns", lambda: vocabulary._compiled_patterns)
            mp.setattr(vocabulary, "term_index", lambda: TermIndex(["ContextPulse", "NoteGrid"]))
            assert vocabulary.apply_vocabulary("open note grid and context pulls.") == \
                "open NoteGrid and ContextPulse."
    finally:
        vocabulary._compiled_patterns = saved


# ── routing ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("sentence", "why"), [
    ("Send it to Tom, no wait, to Jim.", "self-correction phrase"),
    ("The meeting is at three, I mean four.", "self-correction phrase"),
    ("I pushed contex pulse.", "near a known term"),
    ("I pushed the fix.", ""),
    ("I pushed ContextPulse.", ""),
])
def test_route_reason(sentence, why):
    assert route_reason(sentence, IDX) == why


class FakeComplete:
    def __init__(self, result: LLMResult | None = None) -> None:
        self.calls: list[dict] = []
        self.result = result or LLMResult(ok=True, text="Send it to Jim.", backend="api")

    def __call__(self, system, user, **kw):
        self.calls.append({"system": system, "user": user, **kw})
        return self.result


def _cleaner(complete, key="sk-test", backend="claude-cli"):
    return RoutedSentenceCleaner(api_key_fn=lambda: key, backend_fn=lambda: backend,
                                 index_fn=lambda: IDX, complete_fn=complete)


def test_an_unflagged_sentence_never_reaches_the_model():
    fc = FakeComplete()
    c = _cleaner(fc)
    assert c("I pushed the fix.") is None
    assert fc.calls == []
    assert (c.routed, c.kept) == (0, 1)


def test_a_flagged_sentence_goes_to_haiku_over_the_api_with_the_nearest_terms():
    fc = FakeComplete()
    out = _cleaner(fc)("Send it to Tom, no wait, to Jim in contex pulse.")
    assert out == "Send it to Jim."
    (call,) = fc.calls
    assert call["backend"] == "api" and call["model"] == "haiku"
    assert call["system"] == TERMS_SYSTEM_PROMPT
    head, _, body = call["user"].partition("\n\n")
    assert head.startswith("KNOWN TERMS: ")
    terms = head.removeprefix("KNOWN TERMS: ").split(", ")
    assert terms[0] == "ContextPulse" and len(terms) <= 15
    assert body.startswith("Dictation: ")


def test_without_an_api_key_the_configured_backend_is_used():
    fc = FakeComplete()
    _cleaner(fc, key="", backend="claude-cli")("Tom, no wait, Jim.")
    assert fc.calls[0]["backend"] == "claude-cli"


def test_a_model_failure_keeps_the_rule_sentence():
    fc = FakeComplete(LLMResult(ok=False, text="", backend="api", error="api Timeout"))
    assert _cleaner(fc)("Tom, no wait, Jim.") is None


def test_a_sentence_with_a_secret_is_never_sent():
    fc = FakeComplete()
    assert _cleaner(fc)("Actually my key is sk-ant-api03-" + "a" * 40 + ".") is None
    assert fc.calls == []


def test_only_the_nearest_fifteen_terms_are_sent_not_the_vocabulary():
    many = TermIndex([f"Contextpuls{chr(97 + i)}" for i in range(26)] + ["Unrelatedterm"])
    fc = FakeComplete()
    RoutedSentenceCleaner(api_key_fn=lambda: "k", backend_fn=lambda: "auto",
                          index_fn=lambda: many, complete_fn=fc)("Actually contextpuls is up.")
    terms = fc.calls[0]["user"].partition("\n\n")[0].removeprefix("KNOWN TERMS: ").split(", ")
    assert len(terms) == 15
    assert "Unrelatedterm" not in terms


@pytest.mark.parametrize("text", ["the websocket is open", "fix the bird house"])
def test_a_term_that_only_adds_an_ending_is_not_a_match(text):
    # Both were false matches on his history: an inflection or a longer name.
    assert TermIndex(["WebSockets", "BirdHouseCo"]).snap(text) == text


def test_known_terms_skip_harvested_context_phrases(tmp_path, monkeypatch):
    import json as _json
    user, learned, ctx = tmp_path / "v.json", tmp_path / "l.json", tmp_path / "c.json"
    user.write_text(_json.dumps({"note grid": "NoteGrid"}), encoding="utf-8")
    learned.write_text(_json.dumps({"cok trader": "CookTrader"}), encoding="utf-8")
    ctx.write_text(_json.dumps({"ace count": "AceCount"}), encoding="utf-8")
    (tmp_path / "proj" / "ContextPulse").mkdir(parents=True)
    (tmp_path / "proj" / "notes").mkdir()
    from contextpulse_voice import context_vocab
    monkeypatch.setattr(vocabulary, "VOCAB_FILE", user)
    monkeypatch.setattr(vocabulary, "LEARNED_VOCAB_FILE", learned)
    monkeypatch.setattr(vocabulary, "CONTEXT_VOCAB_FILE", ctx)
    monkeypatch.setattr(vocabulary, "_ensure_vocab_file", lambda: user)
    real = context_vocab.project_names
    monkeypatch.setattr(context_vocab, "project_names", lambda: real(tmp_path / "proj"))
    assert vocabulary.known_terms() == {"NoteGrid", "CookTrader", "ContextPulse"}


# ── guards from the full-history false-match run (2026-11-28, 6,574 dictations) ──

@pytest.mark.parametrize(("terms", "text"), [
    (["DayTrading"], "any trading today"),        # a whole different word, not a mis-hearing
    (["DayTrading"], "daily trading volume"),
    (["OnePassword"], "set a new password"),
    (["MyGreenhouse"], "the greenhouse is warm"),  # the term only adds a word in front
    (["CookTrader"], "three cook trades"),       # an inflection of the term
    (["CoinTrader"], "two coin trades"),
    (["TypeScript"], "what type of script"),       # a stop word inside the span
])
def test_the_false_matches_found_on_his_history_are_refused(terms, text):
    assert TermIndex(terms).snap(text) == text


@pytest.mark.parametrize(("terms", "text", "want"), [
    (["PremierDryerVent"], "call premiere dryer event now", "call PremierDryerVent now"),
    (["ClaudeDesktop"], "open claud desktop", "open ClaudeDesktop"),
    (["CookTrader"], "the cok trader runs", "the CookTrader runs"),
    (["ContextPulse"], "context bulse is up", "ContextPulse is up"),
])
def test_real_mis_hearings_still_match_after_the_guards(terms, text, want):
    assert TermIndex(terms).snap(text) == want


def test_project_names_are_plain_camelcase_directories_only(tmp_path):
    from contextpulse_voice import context_vocab
    for d in ("BrightHarbor", "BrightHarbor-wt", "BH-wt-sample", "notes", "Trading-phase2"):
        (tmp_path / d).mkdir()
    assert context_vocab.project_names(tmp_path) == ["BrightHarbor"]


def test_harvested_context_phrases_are_not_applied_as_exact_patterns(tmp_path, monkeypatch):
    import json as _json

    from contextpulse_voice import context_vocab
    user, learned, ctx = tmp_path / "v.json", tmp_path / "l.json", tmp_path / "c.json"
    user.write_text(_json.dumps({"note grid": "NoteGrid"}), encoding="utf-8")
    learned.write_text("{}", encoding="utf-8")
    ctx.write_text(_json.dumps({"context pulse": "ContextPulse", "trading bots": "TradingBots",
                                "the weekend": "TheWeekend"}), encoding="utf-8")
    monkeypatch.setattr(vocabulary, "VOCAB_FILE", user)
    monkeypatch.setattr(vocabulary, "LEARNED_VOCAB_FILE", learned)
    monkeypatch.setattr(vocabulary, "CONTEXT_VOCAB_FILE", ctx)
    monkeypatch.setattr(vocabulary, "_ensure_vocab_file", lambda: user)
    monkeypatch.setattr(context_vocab, "scanned_keys", lambda: frozenset({"context pulse"}))
    vocab = vocabulary._load_vocabulary()
    assert vocab["context pulse"] == "ContextPulse"
    assert "trading bots" not in vocab and "the weekend" not in vocab
    assert vocab["note grid"] == "NoteGrid"


def test_scanned_keys_is_computed_once_and_refreshed_by_a_rebuild(tmp_path, monkeypatch):
    from contextpulse_voice import context_vocab
    calls = []
    monkeypatch.setattr(context_vocab, "_scan_keys_cache", None)
    monkeypatch.setattr(context_vocab, "_scan_names",
                        lambda: calls.append(1) or frozenset({"context pulse"}))
    assert context_vocab.scanned_keys() == frozenset({"context pulse"})
    assert context_vocab.scanned_keys() == frozenset({"context pulse"})
    assert len(calls) == 1
    monkeypatch.setattr(context_vocab, "VOICE_DATA_DIR", tmp_path)
    monkeypatch.setattr(context_vocab, "CONTEXT_VOCAB_FILE", tmp_path / "c.json")
    monkeypatch.setattr(context_vocab, "build_context_vocabulary",
                        lambda *a, **k: {"note grid": "NoteGrid"})
    context_vocab.rebuild_context_vocabulary()
    assert context_vocab.scanned_keys() == frozenset({"note grid"})


def test_a_rejected_harvested_phrase_is_not_logged(tmp_path, monkeypatch, caplog):
    import logging as _logging

    from contextpulse_voice import context_vocab
    monkeypatch.setattr(context_vocab, "VOICE_DATA_DIR", tmp_path)
    monkeypatch.setattr(context_vocab, "CONTEXT_VOCAB_FILE", tmp_path / "c.json")
    with caplog.at_level(_logging.DEBUG, logger=context_vocab.logger.name):
        context_vocab.merge_terms_to_context_vocab(
            [{"phrase": "so i have secretwordxyz here now", "term": "SoIHaveSecretwordxyz"}])
    assert "secretwordxyz" not in caplog.text.lower()


def test_a_failed_context_scan_applies_no_context_entries_and_never_raises(monkeypatch):
    from contextpulse_voice import context_vocab

    def boom(*a, **k):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(context_vocab, "_scan_keys_cache", None)
    monkeypatch.setattr(context_vocab, "_scan_names", boom)
    assert context_vocab.scanned_keys() == frozenset()
    assert context_vocab.scanned_keys() == frozenset()   # cached, not rescanned per paste


def test_a_model_failure_reason_is_logged_without_its_text(caplog):
    import logging as _logging

    class Fail:
        def __call__(self, system, user, **kw):
            return LLMResult(ok=False, text="", backend="api", error="claude-cli is_error: SECRETREPLYTEXT here")

    with caplog.at_level(_logging.INFO):
        out = _cleaner(Fail())("Actually contextpuls is up.")
    assert out is None
    assert "SECRETREPLYTEXT" not in caplog.text


# ── review fixes, 2026-11-28 ───────────────────────────────────────────


@pytest.mark.parametrize("raw", [
    "So far the tests pass.",
    "So many files changed.",
    "Okay computer is an album.",
    "So-called experts agree.",
])
def test_a_leading_so_before_a_real_word_is_kept(raw):
    assert strip_leading_filler(raw) == raw
    assert clean_basic(raw) == raw


@pytest.mark.parametrize(("raw", "want"), [
    ("So uh the cache is slow.", "The cache is slow."),     # a hesitation is a pause
    ("Okay. Let's ship it.", "Let's ship it."),
    ("So... the cache is slow.", "The cache is slow."),
])
def test_a_leading_filler_before_a_pause_is_dropped(raw, want):
    assert clean_basic(raw) == want


def test_the_lead_comma_survives_a_sentence_wise_clean_for_the_later_strip():
    first = clean_basic("So, um, the cache.", strip_lead=False)
    assert first == "So, the cache."
    assert strip_leading_filler(first) == "The cache."


def test_a_common_english_word_is_never_snapped_to_a_short_term():
    idx = TermIndex(["Closet", "NoteGrid"], common=frozenset({"closest", "the"}))
    assert idx.snap("the closest one") == "the closest one"
    assert idx.snap("Closest match.") == "Closest match."
    assert idx.snap("notegrd works") == "NoteGrid works"    # a non-word still snaps


def test_common_words_are_read_from_the_whisper_tokenizer(tmp_path):
    tok = tmp_path / "tokenizer.json"
    tok.write_text('{"model": {"vocab": {"\u0120closest": 1, "\u0120the": 2, '
                   '"\u0120Google": 3, "closest": 4, "\u0120ab1": 5, "\u0120x": 6}}}',
                   encoding="utf-8")
    words = vocabulary.load_common_words([tok])
    assert "closest" in words and "the" in words
    assert "google" not in words          # a capitalised token is a name, not a common word
    assert "ab1" not in words and "x" not in words


def test_no_tokenizer_found_gives_an_empty_common_set(tmp_path):
    assert vocabulary.load_common_words([tmp_path / "missing.json"]) == frozenset()


def test_term_index_uses_the_common_words(tmp_path, monkeypatch):
    user = tmp_path / "u.json"
    user.write_text('{"x y": "Closet"}', encoding="utf-8")
    monkeypatch.setattr(vocabulary, "VOCAB_FILE", user)
    monkeypatch.setattr(vocabulary, "LEARNED_VOCAB_FILE", tmp_path / "l.json")
    monkeypatch.setattr(vocabulary, "CONTEXT_VOCAB_FILE", tmp_path / "c.json")
    monkeypatch.setattr(vocabulary, "_ensure_vocab_file", lambda: user)
    monkeypatch.setattr(vocabulary, "common_words", lambda: frozenset({"closest"}))
    monkeypatch.setattr(vocabulary, "_index_cache", None)
    from contextpulse_voice import context_vocab
    monkeypatch.setattr(context_vocab, "projects_root", lambda: tmp_path / "nope")
    assert vocabulary.term_index().snap("the closest one") == "the closest one"


def test_scanned_keys_rescan_when_another_process_rewrites_the_file(tmp_path, monkeypatch):
    import os

    from contextpulse_voice import context_vocab
    ctx = tmp_path / "c.json"
    ctx.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(context_vocab, "CONTEXT_VOCAB_FILE", ctx)
    monkeypatch.setattr(context_vocab, "_scan_keys_cache", None)
    found = [{"context pulse"}]
    monkeypatch.setattr(context_vocab, "_scan_names", lambda: frozenset(found[0]))
    assert context_vocab.scanned_keys() == frozenset({"context pulse"})
    found[0] = {"context pulse", "new thing"}
    assert context_vocab.scanned_keys() == frozenset({"context pulse"})   # cached
    st = ctx.stat()
    os.utime(ctx, (st.st_atime, st.st_mtime + 5))   # the MCP server's rebuild
    assert context_vocab.scanned_keys() == frozenset({"context pulse", "new thing"})


def test_a_new_project_folder_reaches_the_term_index_without_a_restart(tmp_path, monkeypatch):
    import os

    from contextpulse_voice import context_vocab
    root = tmp_path / "Projects"
    (root / "ContextPulse").mkdir(parents=True)
    user = tmp_path / "u.json"
    user.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(vocabulary, "VOCAB_FILE", user)
    monkeypatch.setattr(vocabulary, "LEARNED_VOCAB_FILE", tmp_path / "l.json")
    monkeypatch.setattr(vocabulary, "CONTEXT_VOCAB_FILE", tmp_path / "c.json")
    monkeypatch.setattr(vocabulary, "_ensure_vocab_file", lambda: user)
    monkeypatch.setattr(vocabulary, "common_words", lambda: frozenset())
    monkeypatch.setattr(vocabulary, "_index_cache", None)
    monkeypatch.setattr(context_vocab, "projects_root", lambda: root)
    assert "NoteGrid" not in vocabulary.term_index().terms
    (root / "NoteGrid").mkdir()
    st = root.stat()
    os.utime(root, (st.st_atime, st.st_mtime + 5))
    assert "NoteGrid" in vocabulary.term_index().terms


def test_an_unreadable_tokenizer_folder_does_not_break_a_paste(monkeypatch):
    def boom():
        raise PermissionError("denied")

    monkeypatch.undo()   # use the real common_words, not the conftest stub
    monkeypatch.setattr(vocabulary, "_tokenizer_candidates", boom)
    monkeypatch.setattr(vocabulary, "_common_cache", None)
    assert vocabulary.common_words() == frozenset()
