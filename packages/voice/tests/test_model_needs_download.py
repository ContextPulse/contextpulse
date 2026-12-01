"""model_needs_download(): the question the daemon asks before voice starts.

It must answer without any network call, in both the installed (frozen) build,
which keeps its own model folder, and a source install, which uses the
HuggingFace cache.
"""

import sys

from contextpulse_voice import model_manager


def test_frozen_missing_model_needs_download(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(model_manager, "MODEL_DIR", tmp_path)
    assert model_manager.model_needs_download("small.en") is True


def test_frozen_present_model_does_not(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(model_manager, "MODEL_DIR", tmp_path)
    d = tmp_path / "faster-whisper-small.en"
    d.mkdir()
    (d / "model.bin").write_bytes(b"x")
    assert model_manager.model_needs_download("small.en") is False


def test_frozen_folder_without_model_bin_needs_download(tmp_path, monkeypatch):
    # An interrupted download leaves the folder but not model.bin.
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(model_manager, "MODEL_DIR", tmp_path)
    (tmp_path / "faster-whisper-small.en").mkdir()
    assert model_manager.model_needs_download("small.en") is True


def test_source_install_uses_the_cache_check(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(model_manager, "_cached_dev_model", lambda size: None)
    assert model_manager.model_needs_download("small.en") is True
    monkeypatch.setattr(model_manager, "_cached_dev_model", lambda size: "/cache/snap")
    assert model_manager.model_needs_download("small.en") is False
