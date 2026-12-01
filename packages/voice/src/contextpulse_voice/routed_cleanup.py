# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""Model cleanup for only the sentences the rules cannot fix.

The 2026-11-28 cleanup study measured the improved rules at Q 71.9 in about
10 ms and Haiku with the known terms at Q 73.2 in about 0.5 s a sentence. The
model's only clear win was self-corrections ("Tom, no wait, Jim"), and it
damaged more of the text it was given. So a sentence goes to the model only
when the rules flag it: it holds a self-correction phrase, or a word near one
of the known terms. Everything else keeps the rule text.

This is the SentenceCleaner the streaming session runs while the speaker is
still talking; the paste never waits on it for more than
streaming.CLEANER_WAIT_S.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from contextpulse_voice.cleanup import (
    SELF_CORRECTION,
    TERMS_SYSTEM_PROMPT,
    clean_basic,
    clean_with_backend,
)
from contextpulse_voice.llm_backend import LLMResult
from contextpulse_voice.vocabulary import TermIndex, term_index

logger = logging.getLogger(__name__)

# Known terms sent with a sentence: the nearest ones only, not the vocabulary.
CANDIDATE_TERMS = 15
# A routed call that is not back by release is not used; this only bounds the
# background thread.
CALL_TIMEOUT_S = 10.0


def route_reason(sentence: str, index: TermIndex) -> str:
    """Why *sentence* should go to the model, or "" to keep the rule text."""
    if SELF_CORRECTION.search(sentence):
        return "self-correction phrase"
    if index.near(sentence):
        return "near a known term"
    return ""


class RoutedSentenceCleaner:
    """SentenceCleaner: the model for flagged sentences, nothing for the rest.

    Uses Haiku 4.5 through the Anthropic API when a key is set (the faster
    route), otherwise the configured backend. Returns None, meaning "keep the
    rule-cleaned sentence", for an unflagged sentence and for any model
    failure, so a failure never costs the speaker a sentence.
    """

    def __init__(
        self,
        *,
        api_key_fn: Callable[[], str],
        backend_fn: Callable[[], str],
        index_fn: Callable[[], TermIndex] = term_index,
        complete_fn: Callable[..., LLMResult] | None = None,
        timeout: float = CALL_TIMEOUT_S,
    ) -> None:
        self._api_key_fn = api_key_fn
        self._backend_fn = backend_fn
        self._index_fn = index_fn
        self._complete_fn = complete_fn
        self._timeout = timeout
        self._lock = threading.Lock()
        self.routed = 0
        self.kept = 0

    def __call__(self, sentence: str) -> str | None:
        index = self._index_fn()
        basic = clean_basic(sentence, strip_lead=False)
        why = route_reason(basic, index)
        with self._lock:
            if why:
                self.routed += 1
            else:
                self.kept += 1
        if not why:
            return None
        api_key = self._api_key_fn()
        backend = "api" if api_key else self._backend_fn()
        out = clean_with_backend(
            basic, backend=backend, api_key=api_key, timeout=self._timeout,
            complete_fn=self._complete_fn, system_prompt=TERMS_SYSTEM_PROMPT,
            known_terms=index.candidates(basic, k=CANDIDATE_TERMS),
        )
        # Lengths and the reason only, never the sentence.
        logger.info("Routed sentence (%s, %d chars) to the model: %s", why, len(basic),
                    "used" if out.llm_ok else f"not used ({out.reason.split(':', 1)[0][:40]})")
        return out.text if out.llm_ok else None
