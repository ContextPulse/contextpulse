"""The MCP tool profile: seven core tools by default, every tool under "full".

Registration runs against the real package servers, not stubs, so a tool that
is renamed or moves package shows up here as a missing core tool.
"""

from __future__ import annotations

import contextpulse_core.config as cfg
import contextpulse_core.mcp_unified as u
import pytest
from mcp.server.fastmcp import FastMCP

CORE = {
    "facts_about",
    "context_at",
    "search_history",
    "get_screen_text",
    "get_screenshot",
    "memory_store",
    "memory_recall",
}


def _register(monkeypatch, profile=None, knowledge=False) -> set[str]:
    def fake_get(key, default=None):
        if key == "tool_profile":
            return default if profile is None else profile
        if key == "knowledge_enabled":
            return knowledge
        return default

    monkeypatch.setattr(u, "mcp_app", FastMCP("test"))
    monkeypatch.setattr(cfg, "get", fake_get)
    u._register_all()
    return set(u.mcp_app._tool_manager._tools)


def test_core_tools_constant_is_the_seven():
    assert set(u.CORE_TOOLS) == CORE and len(u.CORE_TOOLS) == 7


def test_default_profile_serves_exactly_the_core_tools(monkeypatch):
    assert _register(monkeypatch) == CORE


def test_full_profile_serves_every_tool(monkeypatch):
    names = _register(monkeypatch, profile="full")
    assert CORE < names
    assert {"search_all_events", "get_recent_transcriptions", "memory_search"} <= names
    assert len(names) == 37, sorted(names)


@pytest.mark.parametrize("raw", ["FULL", " full "])
def test_profile_value_is_normalised(monkeypatch, raw):
    assert len(_register(monkeypatch, profile=raw)) == 37


@pytest.mark.parametrize("raw", ["everything", "", None, 3])
def test_unknown_profile_falls_back_to_core(monkeypatch, raw):
    names = _register(monkeypatch, profile=raw if raw is not None else "")
    assert names == CORE


def test_core_profile_with_knowledge_backend_keeps_recall_names(monkeypatch):
    names = _register(monkeypatch, knowledge=True)
    assert {"facts_about", "context_at"} <= names
    assert "kg_timeline" not in names and "search_knowledge" not in names


def test_env_variable_selects_the_profile(monkeypatch):
    monkeypatch.setenv("CONTEXTPULSE_TOOL_PROFILE", "full")
    assert cfg.load_config()["tool_profile"] == "full"


def test_instructions_name_only_core_tools():
    import re

    named = set(re.findall(r"\b([a-z]+(?:_[a-z]+)+)\b", u.SERVER_INSTRUCTIONS))
    assert named, "the instructions should name tools"
    assert named <= CORE, named - CORE
    assert "unverified" in u.SERVER_INSTRUCTIONS.lower()
