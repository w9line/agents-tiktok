import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agents_tiktok.stt import (
    AudioExtractionError,
    STTConfig,
    STTUnavailableError,
    TranscriptionError,
    TranscriptionSegment,
    transcribe_file,
)


@pytest.fixture()
def synthetic_tone(tmp_path: Path) -> Path:
    """One-second tone for ffmpeg plumbing only; it contains no speech."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg and ffprobe are required for local extraction tests")
    path = tmp_path / "synthetic-tone.wav"
    subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-c:a",
            "pcm_s16le",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=15,
    )
    return path


class FakeTranscriber:
    method = "test-fake"
    model = "no-model-inference"

    def __init__(self, segments=()):
        self.segments = segments
        self.audio_metadata = None

    def transcribe(self, audio_path: Path):
        probe = subprocess.run(
            [
                shutil.which("ffprobe"),
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=sample_rate,channels",
                "-of",
                "default=noprint_wrappers=1",
                str(audio_path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.audio_metadata = probe.stdout
        return iter(self.segments)


def test_extracts_local_audio_and_returns_timestamped_fake_result(synthetic_tone: Path):
    # The fixture is a pure synthetic tone and the injected backend emits a
    # marker; this verifies extraction/contracts, not speech recognition.
    fake = FakeTranscriber([TranscriptionSegment(0.1, 0.8, "fixture-only marker")])
    result = transcribe_file(synthetic_tone, backend=fake)

    assert result.text == "fixture-only marker"
    assert result.segments == (TranscriptionSegment(0.1, 0.8, "fixture-only marker"),)
    assert result.method == "test-fake"
    assert result.model == "no-model-inference"
    assert result.duration_seconds == pytest.approx(1.0, abs=0.1)
    assert result.sample_rate_hz == 16_000
    assert "sample_rate=16000" in fake.audio_metadata
    assert "channels=1" in fake.audio_metadata


def test_requires_explicit_backend_or_existing_local_model(synthetic_tone: Path):
    with pytest.raises(STTUnavailableError, match="local model_path or an explicit"):
        transcribe_file(synthetic_tone)


def test_optional_backend_missing_is_explicit_and_never_fetches_model(
    synthetic_tone: Path, tmp_path: Path, monkeypatch
):
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    model_dir = tmp_path / "not-downloaded-model"
    model_dir.mkdir()

    with pytest.raises(STTUnavailableError, match="optional 'stt' extra"):
        transcribe_file(synthetic_tone, model_path=model_dir)


def test_local_faster_whisper_adapter_uses_explicit_path_with_fake_module(
    synthetic_tone: Path, tmp_path: Path, monkeypatch
):
    model_dir = tmp_path / "local-model"
    model_dir.mkdir()
    observed = {}

    class FakeWhisperModel:
        def __init__(self, path, **kwargs):
            observed["path"] = path
            observed["kwargs"] = kwargs

        def transcribe(self, audio_path, **kwargs):
            observed["audio_path"] = audio_path
            observed["transcribe_kwargs"] = kwargs
            return iter([SimpleNamespace(start=0.1, end=0.4, text="test marker")]), object()

    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=FakeWhisperModel))
    result = transcribe_file(synthetic_tone, model_path=model_dir)

    assert observed["path"] == str(model_dir)
    assert observed["kwargs"] == {"device": "cpu", "compute_type": "int8"}
    assert observed["transcribe_kwargs"] == {"vad_filter": True}
    assert result.method == "faster-whisper"
    assert result.model == model_dir.name
    assert result.text == "test marker"


def test_duration_limit_rejects_before_backend(synthetic_tone: Path):
    class MustNotRun(FakeTranscriber):
        def transcribe(self, audio_path: Path):
            pytest.fail("backend should not run when the source exceeds its duration bound")

    with pytest.raises(AudioExtractionError, match="exceeds duration limit"):
        transcribe_file(
            synthetic_tone,
            backend=MustNotRun(),
            config=STTConfig(max_duration_seconds=0.5),
        )


def test_input_size_limit_rejects_local_file(synthetic_tone: Path):
    with pytest.raises(AudioExtractionError, match="exceeds input limit"):
        transcribe_file(synthetic_tone, backend=FakeTranscriber(), config=STTConfig(max_input_bytes=1))


def test_backend_failures_and_segment_bounds_are_explicit(synthetic_tone: Path):
    class BrokenBackend(FakeTranscriber):
        def transcribe(self, audio_path: Path):
            raise RuntimeError("synthetic backend failure")

    with pytest.raises(TranscriptionError, match="backend failed"):
        transcribe_file(synthetic_tone, backend=BrokenBackend())

    too_many = FakeTranscriber([TranscriptionSegment(0.1, 0.2, "x")] * 3)
    with pytest.raises(TranscriptionError, match="too many segments"):
        transcribe_file(synthetic_tone, backend=too_many, config=STTConfig(max_segments=2))

    invalid_time = FakeTranscriber([TranscriptionSegment(0.8, 1.2, "x")])
    with pytest.raises(TranscriptionError, match="invalid segment timestamps"):
        transcribe_file(synthetic_tone, backend=invalid_time)


def test_missing_or_unreadable_source_is_explicit(tmp_path: Path):
    with pytest.raises(AudioExtractionError, match="local media file not found"):
        transcribe_file(tmp_path / "missing.wav", backend=FakeTranscriber())
