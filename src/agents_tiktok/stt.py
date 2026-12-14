"""Optional, bounded local-file speech-to-text support.

This module is deliberately independent of collection jobs, persistence and model
adapters. It accepts a local audio/video file only and never downloads weights:
production inference requires an explicit path to an already-present model.
"""

from __future__ import annotations

import itertools
import math
import shutil
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

SAMPLE_RATE_HZ = 16_000


class STTError(RuntimeError):
    """Base class for explicit local transcription failures."""


class STTUnavailableError(STTError):
    """The optional backend or a required local model is unavailable."""


class AudioExtractionError(STTError):
    """The local source could not be inspected or converted to bounded audio."""


class TranscriptionError(STTError):
    """The backend failed or returned an invalid segment."""


@dataclass(frozen=True, slots=True)
class STTConfig:
    """Resource limits for local-file conversion and inference."""

    max_input_bytes: int = 256 * 1024 * 1024
    max_duration_seconds: float = 15 * 60
    max_segments: int = 10_000
    ffmpeg_timeout_seconds: float = 60

    def __post_init__(self) -> None:
        if self.max_input_bytes < 1:
            raise ValueError("max_input_bytes must be positive")
        if not math.isfinite(self.max_duration_seconds) or self.max_duration_seconds <= 0:
            raise ValueError("max_duration_seconds must be finite and positive")
        if self.max_segments < 1:
            raise ValueError("max_segments must be positive")
        if not math.isfinite(self.ffmpeg_timeout_seconds) or self.ffmpeg_timeout_seconds <= 0:
            raise ValueError("ffmpeg_timeout_seconds must be finite and positive")


@dataclass(frozen=True, slots=True)
class TranscriptionSegment:
    start: float
    end: float
    text: str


@dataclass(frozen=True, slots=True)
class TranscriptionResult:
    text: str
    segments: tuple[TranscriptionSegment, ...]
    method: str
    model: str
    duration_seconds: float
    sample_rate_hz: int = SAMPLE_RATE_HZ


class Transcriber(Protocol):
    """Small backend contract; implementations receive extracted WAV audio."""

    method: str
    model: str

    def transcribe(self, audio_path: Path) -> Iterable[TranscriptionSegment]: ...


def _probe_duration(path: Path, timeout: float) -> float:
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        raise AudioExtractionError("ffprobe is required to inspect local audio")
    try:
        completed = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        duration = float(completed.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise AudioExtractionError(f"could not probe local media: {exc}") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise AudioExtractionError("local media has no valid, positive duration")
    return duration


def _extract_audio(source: Path, destination: Path, timeout: float) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise AudioExtractionError("ffmpeg is required to extract local audio")
    try:
        subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(source),
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(SAMPLE_RATE_HZ),
                "-c:a",
                "pcm_s16le",
                "-y",
                str(destination),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", None)
        suffix = f": {detail.strip()}" if detail and detail.strip() else ""
        raise AudioExtractionError(f"could not extract audio: {exc}{suffix}") from exc


def _load_faster_whisper(model_path: Path) -> Transcriber:
    if not model_path.exists() or not model_path.is_dir():
        raise STTUnavailableError(f"local faster-whisper model directory not found: {model_path}")
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise STTUnavailableError(
            "faster-whisper is not installed; install the optional 'stt' extra"
        ) from exc
    try:
        # A filesystem path, never a model registry name: CTranslate2 will not
        # resolve or download a named model on this path.
        model = WhisperModel(str(model_path), device="cpu", compute_type="int8")
    except Exception as exc:
        raise STTUnavailableError(f"could not load local faster-whisper model: {exc}") from exc

    class FasterWhisperTranscriber:
        method = "faster-whisper"
        model = model_path.name

        def transcribe(self, audio_path: Path) -> Iterable[TranscriptionSegment]:
            raw_segments, _info = model.transcribe(str(audio_path), vad_filter=True)
            for segment in raw_segments:
                yield TranscriptionSegment(
                    start=float(segment.start), end=float(segment.end), text=str(segment.text).strip()
                )

    return FasterWhisperTranscriber()


def transcribe_file(
    source: str | Path,
    *,
    model_path: str | Path | None = None,
    backend: Transcriber | None = None,
    config: STTConfig = STTConfig(),
) -> TranscriptionResult:
    """Transcribe a local media file using an optional, explicitly supplied backend.

    No backend or model is discovered or loaded until this function is called.
    The default backend only accepts an existing local model directory, so this
    function never downloads model weights. Pass ``backend`` to test or integrate
    a compatible local implementation without installing faster-whisper.
    """
    path = Path(source).expanduser().resolve()
    if not path.is_file():
        raise AudioExtractionError(f"local media file not found: {path}")
    try:
        input_bytes = path.stat().st_size
    except OSError as exc:
        raise AudioExtractionError(f"could not inspect local media file: {exc}") from exc
    if input_bytes > config.max_input_bytes:
        raise AudioExtractionError(
            f"local media exceeds input limit ({input_bytes} > {config.max_input_bytes} bytes)"
        )

    duration = _probe_duration(path, config.ffmpeg_timeout_seconds)
    if duration > config.max_duration_seconds:
        raise AudioExtractionError(
            f"local media exceeds duration limit ({duration:.3f} > "
            f"{config.max_duration_seconds:.3f} seconds)"
        )

    selected_backend = backend
    if selected_backend is None:
        if model_path is None:
            raise STTUnavailableError("provide a local model_path or an explicit transcriber backend")
        selected_backend = _load_faster_whisper(Path(model_path).expanduser().resolve())

    with tempfile.TemporaryDirectory(prefix="agents-tiktok-stt-") as temp_dir:
        wav_path = Path(temp_dir) / "audio.wav"
        _extract_audio(path, wav_path, config.ffmpeg_timeout_seconds)
        try:
            segments = tuple(itertools.islice(selected_backend.transcribe(wav_path), config.max_segments + 1))
        except STTError:
            raise
        except Exception as exc:
            raise TranscriptionError(f"local transcription backend failed: {exc}") from exc

    if len(segments) > config.max_segments:
        raise TranscriptionError(
            f"backend returned too many segments ({len(segments)} > {config.max_segments})"
        )
    validated: list[TranscriptionSegment] = []
    for segment in segments:
        try:
            start, end, text = float(segment.start), float(segment.end), str(segment.text).strip()
        except (AttributeError, TypeError, ValueError) as exc:
            raise TranscriptionError("backend returned an invalid segment") from exc
        if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end < start or end > duration:
            raise TranscriptionError(f"backend returned invalid segment timestamps: {start}..{end}")
        validated.append(TranscriptionSegment(start=start, end=end, text=text))

    return TranscriptionResult(
        text=" ".join(segment.text for segment in validated if segment.text),
        segments=tuple(validated),
        method=str(selected_backend.method),
        model=str(selected_backend.model),
        duration_seconds=duration,
    )
