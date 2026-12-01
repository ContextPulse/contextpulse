# SPDX-License-Identifier: AGPL-3.0-or-later
from contextpulse_voice.audio_samples import keep_sample


def test_off_by_default(tmp_path):
    assert keep_sample(b"RIFF", 0, tmp_path / "s") is None
    assert not (tmp_path / "s").exists()


def test_stops_at_budget(tmp_path):
    folder = tmp_path / "s"
    kept = [keep_sample(b"RIFF%d" % i, 2, folder) for i in range(4)]
    assert [k is not None for k in kept] == [True, True, False, False]
    assert len(list(folder.glob("sample_*.wav"))) == 2


def test_same_clock_tick_does_not_overwrite(tmp_path, monkeypatch):
    """Windows' clock can return one time_ns() for two quick calls. Each kept
    clip must still get its own file, and the budget must still hold."""
    import contextpulse_voice.audio_samples as mod

    monkeypatch.setattr(mod.time, "time_ns", lambda: 1_700_000_000_000_000_000)
    folder = tmp_path / "s"
    kept = [keep_sample(b"RIFF%d" % i, 2, folder) for i in range(4)]
    assert [k is not None for k in kept] == [True, True, False, False]
    files = sorted(folder.glob("sample_*.wav"))
    assert len(files) == 2
    assert {f.read_bytes() for f in files} == {b"RIFF0", b"RIFF1"}


def test_empty_audio_not_saved(tmp_path):
    assert keep_sample(b"", 5, tmp_path) is None
