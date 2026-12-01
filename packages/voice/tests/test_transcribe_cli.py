"""`ContextPulseCLI.exe --transcribe FILE`: transcribe a WAV with the installed model.

The installed (PyInstaller) build has no Python, so before this a user could not
check that the voice model downloads and works without a microphone and a hotkey,
and the install smoke test (scripts/install_smoke_test.ps1) had nothing to call.
"""

from __future__ import annotations

import io
import wave
from unittest.mock import MagicMock

import pytest
from contextpulse_voice import transcribe_cli as tc


def _wav(path, seconds: float = 0.5) -> None:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(16000 * seconds))
    path.write_bytes(buf.getvalue())


@pytest.mark.parametrize(
    "argv, expected",
    [
        (["--transcribe", "a.wav"], True),
        (["--transcribe=a.wav"], True),
        (["--transcribe"], True),
        (["--license-status"], False),
        ([], False),
        (["--transcriber", "x"], False),
    ],
)
def test_handles(argv, expected):
    assert tc.handles(argv) is expected


@pytest.fixture
def fake_transcriber(monkeypatch):
    inst = MagicMock()
    inst.transcribe.return_value = "the quick brown fox"
    cls = MagicMock(return_value=inst)
    monkeypatch.setattr(tc, "_transcriber_class", lambda: cls)
    monkeypatch.setattr(tc, "get_voice_config", lambda: {"whisper_model": "small", "language": "en"})
    return cls, inst


def test_prints_text_and_exits_zero(tmp_path, fake_transcriber, capsys):
    cls, inst = fake_transcriber
    wav = tmp_path / "a.wav"
    _wav(wav)
    assert tc.main(["--transcribe", str(wav)]) == 0
    assert capsys.readouterr().out.strip() == "the quick brown fox"
    cls.assert_called_once_with(model_size="small", language="en")
    assert inst.transcribe.call_args.args[0] == wav.read_bytes()


def test_model_flag_overrides_config(tmp_path, fake_transcriber):
    cls, _ = fake_transcriber
    wav = tmp_path / "a.wav"
    _wav(wav)
    assert tc.main([f"--transcribe={wav}", "--model", "base"]) == 0
    assert cls.call_args.kwargs["model_size"] == "base"


def test_empty_transcript_exits_one(tmp_path, fake_transcriber, capsys):
    _, inst = fake_transcriber
    inst.transcribe.return_value = "   "
    wav = tmp_path / "a.wav"
    _wav(wav)
    assert tc.main(["--transcribe", str(wav)]) == 1
    assert "no speech" in capsys.readouterr().err.lower()


def test_missing_file_exits_two_without_loading_model(tmp_path, fake_transcriber, capsys):
    cls, _ = fake_transcriber
    assert tc.main(["--transcribe", str(tmp_path / "nope.wav")]) == 2
    cls.assert_not_called()
    assert "not found" in capsys.readouterr().err.lower()


def test_not_a_wav_exits_two_without_loading_model(tmp_path, fake_transcriber, capsys):
    cls, _ = fake_transcriber
    f = tmp_path / "a.mp3"
    f.write_bytes(b"ID3\x03\x00not a wav")
    assert tc.main(["--transcribe", str(f)]) == 2
    cls.assert_not_called()
    assert "wav" in capsys.readouterr().err.lower()


def test_model_failure_exits_three(tmp_path, fake_transcriber, capsys):
    cls, _ = fake_transcriber
    cls.side_effect = RuntimeError("Could not download Whisper 'small' model.")
    wav = tmp_path / "a.wav"
    _wav(wav)
    assert tc.main(["--transcribe", str(wav)]) == 3
    assert "could not download" in capsys.readouterr().err.lower()


def test_usage_error_returns_code_instead_of_raising(capsys):
    assert tc.main(["--transcribe"]) == 2
