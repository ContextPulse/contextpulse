"""memory_recall: exact key (free) and query search (Pro, as memory_search is)."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

SECRET = "sk-ant-api03-" + "Q" * 24 + "x7" * 20


@pytest.fixture(autouse=True)
def _set_memory_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTEXTPULSE_MEMORY_DIR", str(tmp_path))
    import contextpulse_memory.mcp_server as mod

    mod._store = None
    yield
    if mod._store is not None:
        mod._store.close()
        mod._store = None


from contextpulse_memory.mcp_server import memory_recall, memory_store  # noqa: E402


def test_key_recall_is_unchanged_and_positional():
    memory_store("project/vendor", "Quillfeather won the payments rewrite", ttl_hours=0)
    out = json.loads(memory_recall("project/vendor"))
    assert out["found"] is True and "Quillfeather" in out["value"]


def test_missing_key_is_not_found():
    assert json.loads(memory_recall(key="nope")) == {"found": False, "key": "nope"}


@pytest.mark.parametrize("kw", [{}, {"key": " ", "query": ""}, {"key": "a", "query": "b"}])
def test_needs_exactly_one_of_key_or_query(kw):
    out = json.loads(memory_recall(**kw))
    assert out["found"] is False and "exactly one" in out["error"]


def test_query_search_is_pro_gated_like_memory_search():
    memory_store("n1", "Quillfeather vendor note", ttl_hours=0)
    with patch("contextpulse_memory.mcp_server.has_pro_access", return_value=False):
        out = json.loads(memory_recall(query="vendor"))
    assert "requires a ContextPulse Pro license" in out["error"]
    assert "results" not in out


def test_query_search_finds_by_words_with_pro():
    memory_store("n1", "Quillfeather won the payments rewrite", ttl_hours=0)
    memory_store("n2", "the garden needs water", ttl_hours=0)
    with patch("contextpulse_memory.mcp_server.has_pro_access", return_value=True):
        out = json.loads(memory_recall(query="payments rewrite"))
    assert out["mode"] == "hybrid" and out["count"] >= 1
    assert out["results"][0]["key"] == "n1"


def test_query_results_are_redacted():
    memory_store("n1", f"payments token {SECRET} note", ttl_hours=0)
    with patch("contextpulse_memory.mcp_server.has_pro_access", return_value=True):
        out = memory_recall(query="payments")
    assert SECRET not in out


def test_query_limit_is_bounded():
    for i in range(60):
        memory_store(f"k{i}", f"alpha note {i}", ttl_hours=0)
    with patch("contextpulse_memory.mcp_server.has_pro_access", return_value=True):
        out = json.loads(memory_recall(query="alpha", limit=500))
    assert out["count"] <= 50
