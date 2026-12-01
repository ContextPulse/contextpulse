"""A source install must not contact huggingface.co when the Whisper model is already cached.

Before this fix, get_model_path() returned the bare size name ("small") outside the frozen EXE,
and faster-whisper resolved it with huggingface_hub.snapshot_download(local_files_only=False),
which asks the Hub for the model revision on every daemon start. The daemon log held 95 such
requests with the model on disk each time (contextpulse.log*, counted 2026-11-26). The public
README says ContextPulse sends nothing off the machine until an opt-in network feature is on.

These tests run the real huggingface_hub cache lookup against a fake cache in tmp_path, with
every outbound socket connection refused, so any network attempt fails the test.
"""

import socket
from pathlib import Path

import pytest
from contextpulse_voice import model_manager
from huggingface_hub import constants

COMMIT = "a" * 40


def _fake_cache(root: Path, size: str, *, with_model: bool = True) -> Path:
    """Lay out a Hub cache entry the way snapshot_download writes one."""
    repo = root / f"models--Systran--faster-whisper-{size}"
    (repo / "refs").mkdir(parents=True)
    (repo / "refs" / "main").write_text(COMMIT)
    snap = repo / "snapshots" / COMMIT
    snap.mkdir(parents=True)
    if with_model:
        (snap / "model.bin").write_bytes(b"x")
    return snap


@pytest.fixture
def no_network(monkeypatch):
    attempts: list[object] = []

    def refuse(self, address):  # noqa: ANN001
        attempts.append(address)
        raise OSError(f"test refused network connection to {address!r}")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    return attempts


@pytest.fixture
def hub_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(constants, "HF_HUB_CACHE", str(tmp_path))
    monkeypatch.delattr(model_manager.sys, "frozen", raising=False)
    return tmp_path


def test_get_model_path_cached_model_returns_local_snapshot(hub_cache, no_network):
    snap = _fake_cache(hub_cache, "small")
    assert Path(model_manager.get_model_path("small")) == snap
    assert no_network == []


def test_get_model_path_uncached_model_returns_size_name_for_first_download(hub_cache, no_network):
    # Nothing cached: hand the name back so faster-whisper downloads it, as before.
    assert model_manager.get_model_path("small") == "small"
    assert no_network == []


def test_get_model_path_snapshot_without_model_bin_is_not_trusted(hub_cache, no_network):
    # snapshot_download returns a snapshot folder without checking its files.
    _fake_cache(hub_cache, "small", with_model=False)
    assert model_manager.get_model_path("small") == "small"
    assert no_network == []


def test_get_model_path_other_size_cached_does_not_match(hub_cache, no_network):
    _fake_cache(hub_cache, "base")
    assert model_manager.get_model_path("small") == "small"


def test_get_model_path_frozen_still_uses_app_model_dir(tmp_path, monkeypatch, no_network):
    monkeypatch.setattr(model_manager.sys, "frozen", True, raising=False)
    monkeypatch.setattr(model_manager, "MODEL_DIR", tmp_path)
    model_dir = tmp_path / "faster-whisper-small"
    model_dir.mkdir()
    (model_dir / "model.bin").write_bytes(b"x")
    assert model_manager.get_model_path("small") == str(model_dir)
    assert no_network == []
