# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""Custom vocabulary replacement — fixes common Whisper misrecognitions.

Three-layer vocabulary system (user > learned > context).
Hot-reloads on file change — corrections take effect without restart.
"""

import difflib
import json
import logging
import re
from pathlib import Path

from contextpulse_voice.config import (
    CONTEXT_VOCAB_FILE,
    LEARNED_VOCAB_FILE,
    VOCAB_FILE,
    VOICE_DATA_DIR,
)

logger = logging.getLogger(__name__)

# Default vocabulary: common tech terms Whisper frequently mangles.
_PUNCTUATION: dict[str, str] = {
    "period": ".",
    "full stop": ".",
    "comma": ",",
    "exclamation point": "!",
    "exclamation mark": "!",
    "question mark": "?",
    "colon": ":",
    "semicolon": ";",
    "semi colon": ";",
    "dash": " —",
    "hyphen": "-",
    "open parenthesis": "(",
    "close parenthesis": ")",
    "open bracket": "[",
    "close bracket": "]",
    "ellipsis": "...",
    "dot dot dot": "...",
    "new line": "\n",
    "newline": "\n",
    "new paragraph": "\n\n",
}

_DEFAULT_VOCABULARY: dict[str, str] = {
    "cube control": "kubectl",
    "cube cuttle": "kubectl",
    "cube c t l": "kubectl",
    "cube CTL": "kubectl",
    "kubernetes": "Kubernetes",
    "kubernetties": "Kubernetes",
    "post gress": "PostgreSQL",
    "post gress q l": "PostgreSQL",
    "postgres q l": "PostgreSQL",
    "postgres": "PostgreSQL",
    "my sequel": "MySQL",
    "engine x": "nginx",
    "engine ex": "nginx",
    "fast a p i": "FastAPI",
    "fast api": "FastAPI",
    "pie torch": "PyTorch",
    "pi torch": "PyTorch",
    "num pie": "NumPy",
    "num pi": "NumPy",
    "get hub": "GitHub",
    "git hub": "GitHub",
    "local host": "localhost",
    "pie test": "pytest",
    "pi test": "pytest",
    "redis": "Redis",
    "redus": "Redis",
    "docker": "Docker",
    "docker file": "Dockerfile",
    "dev ops": "DevOps",
    "graphql": "GraphQL",
    "graph q l": "GraphQL",
    "type script": "TypeScript",
    "java script": "JavaScript",
    "react js": "ReactJS",
    "next js": "Next.js",
    "node js": "Node.js",
    "web socket": "WebSocket",
    "web sockets": "WebSockets",
}

# Module-level cache with file modification tracking for hot-reload.
_compiled_patterns: list[tuple[re.Pattern[str], str]] | None = None
_vocab_mtime: float = 0.0
_learned_mtime: float = 0.0
_context_mtime: float = 0.0


def _ensure_vocab_file() -> Path:
    """Create the vocabulary JSON file with defaults if it doesn't exist."""
    VOICE_DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not VOCAB_FILE.exists():
        VOCAB_FILE.write_text(
            json.dumps(_DEFAULT_VOCABULARY, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        logger.info("Created default vocabulary file at %s", VOCAB_FILE)
    # Always create README if missing
    readme = VOICE_DATA_DIR / "vocabulary_README.txt"
    if not readme.exists():
        readme.write_text(
            "CONTEXTPULSE VOICE — CUSTOM VOCABULARY\n"
            "=======================================\n\n"
            "Edit vocabulary.json to add your own corrections.\n\n"
            "FORMAT:  \"what whisper hears\" : \"what you want\"\n\n"
            "EXAMPLE: If Whisper types 'Jonh' but you want 'John',\n"
            "         add:  \"Jonh\": \"John\"\n\n"
            "The LEFT side must match what Whisper actually outputs.\n"
            "To find out, dictate the word and check what appears.\n"
            "Then add a correction mapping that misspelling to the right word.\n\n"
            "Changes are picked up automatically — no restart needed.\n",
            encoding="utf-8",
        )
    return VOCAB_FILE


def _load_vocabulary() -> dict[str, str]:
    """Load the vocabulary dictionary from disk (user + learned)."""
    path = _ensure_vocab_file()
    try:
        # utf-8-sig: transparently strips a UTF-8 BOM if present (e.g. from
        # Windows Notepad, which this file's own README tells users to edit
        # with) and behaves identically to utf-8 when no BOM exists.
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            logger.warning("vocabulary.json is not a JSON object — using defaults")
            data = dict(_DEFAULT_VOCABULARY)
        logger.info("Loaded %d user vocabulary entries from %s", len(data), path)
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Failed to read vocabulary.json (%s) — using defaults", exc)
        data = dict(_DEFAULT_VOCABULARY)

    # Merge learned vocabulary (auto-discovered patterns)
    learned = usable_learned(_read_learned(), set(data.values()))
    for key, val in learned.items():
        if key not in data:   # user entries take priority over learned ones
            data[key] = val
    if learned:
        logger.info("Merged %d learned vocabulary entries", len(learned))

    # Merge context vocabulary (project names, proper nouns — lowest priority).
    # Only entries the directory/skills scan produces: the same file holds
    # phrases harvested from screen and clipboard text, and on his history
    # (2026-11-28, 6,574 dictations) those changed 278 dictations, nearly all
    # wrongly ("trading bots" -> "TradingBots", "the weekend" -> "TheWeekend").
    # They stay in the file as spelling hints for the model cleanup.
    if CONTEXT_VOCAB_FILE.exists():
        try:
            context = json.loads(CONTEXT_VOCAB_FILE.read_text(encoding="utf-8-sig"))
            if isinstance(context, dict):
                from contextpulse_voice.context_vocab import scanned_keys

                scanned = scanned_keys()
                count = 0
                for key, val in context.items():
                    if key not in data and key in scanned:
                        data[key] = val
                        count += 1
                if count:
                    logger.info("Merged %d context vocabulary entries", count)
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("Failed to read vocabulary_context.json: %s", exc)

    return data


def _read_learned() -> dict[str, str]:
    if not LEARNED_VOCAB_FILE.exists():
        return {}
    try:
        learned = json.loads(LEARNED_VOCAB_FILE.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Failed to read vocabulary_learned.json: %s", exc)
        return {}
    return learned if isinstance(learned, dict) else {}


_LEARNED_MIN_RATIO = 0.5


def usable_learned(learned: dict[str, str], attested: set[str]) -> dict[str, str]:
    """The learned entries that may rewrite dictations.

    The learner wrote some that only do harm. On his file (2026-11-29):
    fragments with another sentence's letters as the value (".":
    "/files/assets" turned every "3.5" into "3/files/assets5"), and phrases
    merely run together ("sales planning": "SalesPlanning", "claude code":
    "ClaudeCode", and a company name joined with its first letter still
    misheard). Kept: a key and value of real words whose letters
    nearly match, and a run-together name only when it is attested -- a
    project folder or a value of his own vocabulary -- as "ContextPulse" is.
    The same rule the context layer got on 2026-11-28 for harvested phrases.
    """
    from contextpulse_voice.context_vocab import project_names

    names = {_letters(v) for v in attested} | {_letters(p) for p in project_names()}
    out: dict[str, str] = {}
    for key, val in learned.items():
        if not (isinstance(key, str) and isinstance(val, str)):
            continue
        if not (re.search(r"[A-Za-z]{3}", key) and re.search(r"[A-Za-z]{3}", val)):
            continue
        k, v = _letters(key), _letters(val)
        if difflib.SequenceMatcher(None, k, v).ratio() < _LEARNED_MIN_RATIO:
            continue
        joined = k == v and " " in key.strip() and " " not in val.strip()
        if joined and v not in names:
            continue
        out[key] = val
    return out


def _user_vocab_values() -> set[str]:
    """Values of the user's own vocabulary.json: the names he chose himself."""
    if not VOCAB_FILE.exists():
        return set(_DEFAULT_VOCABULARY.values())
    try:
        data = json.loads(VOCAB_FILE.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Failed to read vocabulary.json for the learn filter (%s)", exc)
        return set(_DEFAULT_VOCABULARY.values())
    if not isinstance(data, dict):
        return set(_DEFAULT_VOCABULARY.values())
    return {v for v in data.values() if isinstance(v, str)}


def learnable(entries: dict[str, str], attested: set[str] | None = None) -> dict[str, str]:
    """The new learned entries worth writing to vocabulary_learned.json.

    Every learner (analyzer, session learner, cross-modal miner, typed
    corrections) calls this before it writes. It is the same rule the loader
    applies (usable_learned), so a learner can no longer store an entry the
    loader would refuse to apply: on his file (2026-11-29) 33 of 42 learned
    entries were such junk, among them "." -> "/files/assets".
    ``attested`` defaults to the values of his own vocabulary.json, as the
    loader uses.
    """
    if not entries:
        return {}
    if attested is None:
        attested = _user_vocab_values()
    kept = usable_learned(entries, attested)
    dropped = len(entries) - len(kept)
    if dropped:
        # Counts, not words: a learned pair is text he dictated or typed.
        logger.info("Learn filter: kept %d, refused %d unusable entries", len(kept), dropped)
    return kept


def _compile_patterns(vocab: dict[str, str]) -> list[tuple[re.Pattern[str], str]]:
    """Pre-compile word-boundary regex patterns for each vocabulary entry."""
    patterns: list[tuple[re.Pattern[str], str]] = []
    # Sort by key length descending so longer phrases match first.
    for key in sorted(vocab, key=len, reverse=True):
        pattern = re.compile(r"\b" + re.escape(key) + r"\b", re.IGNORECASE)
        patterns.append((pattern, vocab[key]))
    return patterns


def _get_patterns() -> list[tuple[re.Pattern[str], str]]:
    """Return cached compiled patterns, auto-reloading when any vocab file changes."""
    global _compiled_patterns, _vocab_mtime, _learned_mtime, _context_mtime

    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime if path.exists() else 0.0
        except OSError:
            return 0.0

    current_mtime = _mtime(VOCAB_FILE)
    current_learned = _mtime(LEARNED_VOCAB_FILE)
    current_context = _mtime(CONTEXT_VOCAB_FILE)

    if (_compiled_patterns is None
            or current_mtime != _vocab_mtime
            or current_learned != _learned_mtime
            or current_context != _context_mtime):
        _compiled_patterns = _compile_patterns(_load_vocabulary())
        _vocab_mtime = current_mtime
        _learned_mtime = current_learned
        _context_mtime = current_context
        if _vocab_mtime > 0:
            logger.info(
                "Vocabulary loaded (user=%.0f, learned=%.0f, context=%.0f)",
                _vocab_mtime, _learned_mtime, _context_mtime,
            )
    return _compiled_patterns


def reload_vocabulary() -> None:
    """Force-reload vocabulary from disk (call after editing the JSON file)."""
    global _compiled_patterns
    _compiled_patterns = _compile_patterns(_load_vocabulary())
    logger.info("Vocabulary reloaded")


def get_all_entries() -> dict[str, str]:
    """Return all vocabulary entries (user + learned). Used by MCP tools."""
    return _load_vocabulary()


def get_learned_entries() -> dict[str, str]:
    """Return only auto-learned entries. Used by MCP tools."""
    if not LEARNED_VOCAB_FILE.exists():
        return {}
    try:
        data = json.loads(LEARNED_VOCAB_FILE.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _apply_punctuation(text: str) -> str:
    """Replace spoken punctuation words with actual punctuation characters."""
    for word, punct in sorted(_PUNCTUATION.items(), key=lambda x: len(x[0]), reverse=True):
        pattern = re.compile(r"[,;:.!?\s]*\b" + re.escape(word) + r"\b[,;:.!?]*", re.IGNORECASE)
        text = pattern.sub(punct, text)
        pattern = re.compile(r"^" + re.escape(word) + r"\b", re.IGNORECASE)
        text = pattern.sub(punct, text)

    # Protect ellipsis from being mangled
    text = text.replace("...", "\x00ELLIPSIS\x00")

    # Clean up redundant punctuation
    text = re.sub(r"[,;]+([.!?:;\n])", r"\1", text)
    text = re.sub(r"([!?])[.,]+", r"\1", text)
    text = re.sub(r"\.([!?])", r"\1", text)
    text = re.sub(r"([.!?])[.,;:]+", r"\1", text)
    text = re.sub(r"([.!?:;,]) +([.!?:;,])", r"\2", text)

    # Restore ellipsis
    text = text.replace("\x00ELLIPSIS\x00", "...")

    # Add space after punctuation if missing
    text = re.sub(r"([.!?:;,])([A-Za-z])", r"\1 \2", text)
    text = re.sub(r"(\() ", r"\1", text)

    text = text.rstrip()
    text = re.sub(r"^ +", "", text)
    text = re.sub(r"\n ", "\n", text)
    return text


def apply_punctuation(text: str) -> str:
    """Replace spoken punctuation words with symbols (run BEFORE LLM cleanup)."""
    if not text:
        return text
    return _apply_punctuation(text)


# ── Near-miss matching against the known terms ────────────────────────
#
# The vocabulary maps exact mis-hearings to terms. A mis-hearing nobody has
# written down yet ("Context Pulls") is caught here instead: a 1-3 word span
# whose letters nearly equal a known term is replaced by it.

SNAP_CUTOFF = 0.9          # difflib ratio a span needs to be replaced
NEAR_CUTOFF = 0.75         # ... to count as "near a known term" for routing
_MIN_TERM_CHARS = 6        # shorter terms match too many ordinary words
# A multi-word span may not start or end on one of these, or "of Closet"
# would become one term and swallow "of".
_STOP = frozenset({
    "a", "an", "the", "of", "at", "in", "on", "to", "via", "my", "our", "we", "i",
    "and", "or", "for", "with", "is", "it", "jv", "your", "this", "that",
})
_WORD = re.compile(r"^([^A-Za-z']*)([A-Za-z][A-Za-z']*)([^A-Za-z']*)$")


def _letters(word: str) -> str:
    return re.sub(r"[^a-z]", "", word.lower())


def _only_an_ending_apart(core: str, key: str) -> bool:
    """One is the other plus letters at the end: "websocket"/"WebSockets",
    "bird house"/"BirdHouseCo". An inflection or a longer name, not a
    mis-hearing, so it is never replaced (measured on his history). Also
    letters added in front ("garden"/"MyGarden") and the same stem
    with a different short ending ("cooktrades"/"CookTrader")."""
    if core == key:
        return False
    if key.startswith(core) or core.startswith(key) or key.endswith(core) or core.endswith(key):
        return True
    # "cooktrades"/"cooktrader": the same stem with a different short ending.
    i = 0
    while i < min(len(core), len(key)) and core[i] == key[i]:
        i += 1
    return core[i:] in _ENDINGS and key[i:] in _ENDINGS


_ENDINGS = frozenset({"s", "es", "r", "er", "d", "ed", "ing", "ers"})


_TERM_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_WORD_CUTOFF = 0.8


def _swaps_a_word(parts: list[str], term: str) -> bool:
    """A span word that is a different word from the term's word in its place.

    "any planner" is not a mis-hearing of DayPlanner, nor "new notebook" of
    OneNotebook: one word is right and the other is another word altogether.
    Only checked when the span has as many words as the term.
    """
    words = [w.lower() for w in _TERM_WORD.findall(term)]
    if len(words) != len(parts):
        return False
    return any(difflib.SequenceMatcher(None, a, b).ratio() < _WORD_CUTOFF
               for a, b in zip(parts, words, strict=True))


class TermIndex:
    """The known terms, keyed by their letters with spaces and case removed."""

    def __init__(self, terms: list[str] | set[str], common: frozenset[str] = frozenset()) -> None:
        # Ordinary English words: a single one is never replaced, or "closest"
        # becomes the project "Closet" (one letter apart).
        self.common = common
        self.keyed: dict[str, str] = {}
        for t in sorted(terms):
            key = _letters(t)
            if len(key) >= _MIN_TERM_CHARS and key not in self.keyed:
                self.keyed[key] = t
        # By length, so a span is compared only with keys a ratio >= cutoff
        # allows: 2*min/(a+b) >= cutoff bounds the length difference.
        self._by_len: dict[int, list[str]] = {}
        for k in self.keyed:
            self._by_len.setdefault(len(k), []).append(k)

    @property
    def terms(self) -> list[str]:
        return list(self.keyed.values())

    def _close(self, core: str, cutoff: float, n: int = 1) -> list[str]:
        lo = int(len(core) * cutoff / (2 - cutoff))
        hi = int(len(core) * (2 - cutoff) / cutoff) + 1
        pool = [k for ln in range(lo, hi + 1) for k in self._by_len.get(ln, ())]
        return difflib.get_close_matches(core, pool, n=n, cutoff=cutoff) if pool else []

    def snap(self, text: str, cutoff: float = SNAP_CUTOFF) -> str:
        """Replace each 1-3 word span that nearly matches a known term with the term.

        Only plain words are considered (letters and apostrophes, with
        punctuation around them kept), so paths, addresses, numbers and code
        are never rewritten. A word that already spells a term, in any case,
        or its plural, is left alone.
        """
        if not text or not self.keyed:
            return text
        toks = text.split(" ")
        parsed = [_WORD.match(t) for t in toks]
        out: list[str] = []
        i = 0
        while i < len(toks):
            done = False
            for n in (3, 2, 1):
                span = parsed[i:i + n]
                if len(span) < n or any(m is None for m in span):
                    continue
                # Inner punctuation ("Tom, Jim") ends a span: only the first
                # word may have a prefix, only the last a suffix.
                if any(m.group(3) for m in span[:-1]) or any(m.group(1) for m in span[1:]):
                    continue
                parts = [m.group(2).lower().replace("'", "") for m in span]
                core = "".join(parts)
                if len(core) < _MIN_TERM_CHARS:
                    continue
                if n > 1 and (any(p in self.keyed for p in parts)
                              or any(p in _STOP for p in parts)):
                    continue
                if n == 1 and (core in self.keyed or core.removesuffix("s") in self.keyed
                               or core.removesuffix("es") in self.keyed or core in self.common):
                    break
                m = self._close(core, cutoff)
                if m and (_only_an_ending_apart(core, m[0])
                          or (n > 1 and _swaps_a_word(parts, self.keyed[m[0]]))):
                    continue
                if m and (n > 1 or m[0] != core):
                    out.append(span[0].group(1) + self.keyed[m[0]] + span[-1].group(3))
                    i += n
                    done = True
                    break
            if not done:
                out.append(toks[i])
                i += 1
        return " ".join(out)

    def near(self, text: str, cutoff: float = NEAR_CUTOFF) -> bool:
        """Whether some 1-3 word span of *text* is near, but not equal to, a known term."""
        toks = [_letters(t) for t in text.split()]
        for n in (1, 2, 3):
            for i in range(len(toks) - n + 1):
                parts = toks[i:i + n]
                # A span holding a term already spelled right ("fixed
                # ContextPulse") is not a mis-hearing of it.
                if n > 1 and (any(p in self.keyed for p in parts)
                              or parts[0] in _STOP or parts[-1] in _STOP):
                    continue
                core = "".join(parts)
                if len(core) < _MIN_TERM_CHARS - 1 or core in self.keyed:
                    continue
                if any(not _only_an_ending_apart(core, k) for k in self._close(core, cutoff)):
                    return True
        return False

    def candidates(self, text: str, k: int = 15, floor: float = 0.6) -> list[str]:
        """The *k* known terms most similar to some 1-3 word span of *text*."""
        toks = [_letters(t) for t in text.split()]
        spans = {"".join(toks[i:i + n]) for n in (1, 2, 3) for i in range(len(toks) - n + 1)}
        best: dict[str, float] = {}
        for x in (s for s in spans if len(s) >= 3):
            for key in self._close(x, floor, n=k):
                r = difflib.SequenceMatcher(None, key, x).ratio()
                if r > best.get(key, 0.0):
                    best[key] = r
        ranked = sorted(best, key=lambda key: (-best[key], key))
        return [self.keyed[key] for key in ranked[:k]]


_index_cache: tuple[tuple[float, ...], TermIndex] | None = None


def _file_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime if path.exists() else 0.0
    except OSError:
        return 0.0


def _layer_values(path: Path) -> set[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Could not read %s for the known terms: %s", path.name, exc)
        return set()
    return {v for v in data.values() if isinstance(v, str)} if isinstance(data, dict) else set()


def _tokenizer_candidates() -> list[Path]:
    """Whisper tokenizer files on this machine, English-only models first.

    The model cannot transcribe without one, so wherever the voice module
    runs, one of these exists (the HuggingFace cache in development, the
    app's model folder when frozen).
    """
    from contextpulse_voice.config import MODEL_DIR

    roots = [MODEL_DIR]
    try:
        from huggingface_hub.constants import HF_HUB_CACHE

        roots.append(Path(HF_HUB_CACHE))
    except ImportError:
        pass
    found: list[Path] = []
    for root in roots:
        if root.is_dir():
            found += sorted(root.glob("*faster-whisper-*/**/tokenizer.json"))
    return sorted(found, key=lambda p: (".en" not in str(p), str(p)))


def load_common_words(paths: list[Path]) -> frozenset[str]:
    """Ordinary English words: the lowercase whole-word tokens of Whisper's tokenizer.

    A word Whisper's byte-pair vocabulary holds as one token after a space
    ("Ġclosest") is frequent in English text; a capitalised token ("ĠGoogle")
    is a name, not counted. Reads the first file that parses.
    """
    for path in paths:
        try:
            vocab = json.loads(path.read_text(encoding="utf-8"))["model"]["vocab"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.debug("No common words from %s: %s", path, type(exc).__name__)
            continue
        words = {t[1:] for t in vocab if t.startswith("Ġ") and len(t) > 2}
        return frozenset(w for w in words if w.isascii() and w.isalpha() and w.islower())
    return frozenset()


_common_cache: frozenset[str] | None = None


def common_words() -> frozenset[str]:
    """load_common_words over this machine's tokenizers, read once per process."""
    global _common_cache
    if _common_cache is None:
        try:
            candidates = _tokenizer_candidates()
        except OSError as exc:   # an unreadable cache folder must not break a paste
            logger.warning("Tokenizer lookup failed: %s", type(exc).__name__)
            candidates = []
        _common_cache = load_common_words(candidates)
        if not _common_cache:
            logger.warning("No Whisper tokenizer found; single common words may be "
                           "snapped to near terms")
    return _common_cache


def known_terms() -> set[str]:
    """Terms the near-miss matcher and the model router know.

    The user and learned vocabulary (terms he chose or corrected to) and the
    CamelCase project names the context scan derives from directory names.
    NOT the rest of the context vocabulary: it also holds phrases harvested
    from screen text, and on his history (2026-11-28) those turned "project"
    into "ProJects" and "account" into "AceCount" -- most of the replacements
    the full vocabulary made were false.
    """
    from contextpulse_voice.context_vocab import project_names

    _ensure_vocab_file()
    user = _layer_values(VOCAB_FILE)
    terms = user | set(usable_learned(_read_learned(), user).values()) | set(project_names())
    return {t for t in terms if re.search(r"[A-Za-z]{3}", t)}


def term_index() -> TermIndex:
    """The TermIndex over known_terms(), rebuilt when a vocabulary file changes.

    Also when the projects folder changes, so a new project folder is a
    term without a restart.
    """
    from contextpulse_voice.context_vocab import projects_root

    global _index_cache
    stamp = (_file_mtime(VOCAB_FILE), _file_mtime(LEARNED_VOCAB_FILE), _file_mtime(CONTEXT_VOCAB_FILE),
             _file_mtime(projects_root()))
    if _index_cache is None or _index_cache[0] != stamp:
        _index_cache = (stamp, TermIndex(known_terms(), common_words()))
    return _index_cache[1]


def apply_vocabulary(text: str) -> str:
    """Replace known misrecognitions with correct terms (run AFTER LLM cleanup).

    This runs as the final pipeline step so the LLM cannot undo replacements.
    The exact mappings run first, then the near-miss match against the terms.
    """
    if not text:
        return text
    for pattern, replacement in _get_patterns():
        text = pattern.sub(replacement, text)
    return term_index().snap(text)
