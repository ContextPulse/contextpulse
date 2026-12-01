"""PCM WAV is decoded in-process, not by PyAV.

faster-whisper 1.2.1's decode_audio() calls av.open(..., metadata_errors=...),
which PyAV 19 no longer accepts. A fresh install resolves PyAV 19, so every
whole-clip transcription raised TypeError (install smoke run 46286443485:
'open() got an unexpected keyword argument metadata_errors'). The recorder only
ever produces 16-bit PCM WAV, so the transcriber reads that itself and hands
faster-whisper float32 samples at 16 kHz; anything else still goes to PyAV.
"""

from __future__ import annotations

import io
import wave
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from contextpulse_voice import transcriber as tr
from contextpulse_voice.transcriber import LocalTranscriber


def _wav(samples: np.ndarray, rate: int = 16000, channels: int = 1, width: int = 2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(samples.tobytes())
    return buf.getvalue()


def test_mono_16k_pcm16_decodes_to_float32_in_range():
    pcm = np.array([0, 16384, -16384, 32767, -32768], dtype=np.int16)
    out = tr._pcm_wav_samples(_wav(pcm))
    assert out.dtype == np.float32
    np.testing.assert_allclose(out, pcm.astype(np.float32) / 32768.0)


def test_stereo_is_averaged_to_mono():
    frames = np.array([[1000, 3000], [-2000, 0]], dtype=np.int16)  # interleaved L,R
    out = tr._pcm_wav_samples(_wav(frames.reshape(-1), channels=2))
    np.testing.assert_allclose(out, np.array([2000, -1000], dtype=np.float32) / 32768.0)


@pytest.mark.parametrize("rate", [8000, 22050, 44100, 48000])
def test_other_rates_are_resampled_to_16k(rate):
    seconds = 0.5
    pcm = (np.sin(np.linspace(0, 2 * np.pi * 220 * seconds, int(rate * seconds))) * 8000).astype(np.int16)
    out = tr._pcm_wav_samples(_wav(pcm, rate=rate))
    assert abs(len(out) - int(16000 * seconds)) <= 1
    assert out.dtype == np.float32


@pytest.mark.parametrize(
    "data",
    [
        b"fake_wav_bytes",
        b"",
        b"RIFF\x00\x00\x00\x00WAVE",  # header only, no fmt chunk
        _wav(np.zeros(4, dtype=np.uint8), width=1),  # 8-bit: not ours, leave to PyAV
    ],
)
def test_anything_else_returns_none(data):
    assert tr._pcm_wav_samples(data) is None


def _model_input(wav_bytes: bytes):
    with (
        patch("contextpulse_voice.transcriber.sys") as mock_sys,
        patch("contextpulse_voice.model_manager.get_model_path", return_value="fake"),
        patch("faster_whisper.WhisperModel") as MockModel,
    ):
        mock_sys.platform = "linux"
        model = MockModel.return_value
        model.transcribe.return_value = ([], MagicMock(duration=0.1, language="en"))
        LocalTranscriber(model_size="small").transcribe(wav_bytes)
        return model.transcribe.call_args.args[0]


def test_transcribe_hands_faster_whisper_samples_not_a_file_for_pcm_wav():
    pcm = np.array([0, 100, -100, 200], dtype=np.int16)
    audio = _model_input(_wav(pcm))
    assert isinstance(audio, np.ndarray)
    np.testing.assert_allclose(audio, pcm.astype(np.float32) / 32768.0)


def test_transcribe_still_hands_other_bytes_to_faster_whisper_as_a_file():
    audio = _model_input(b"fake_wav_bytes")
    assert isinstance(audio, io.BytesIO)
