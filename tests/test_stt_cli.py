from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from agents_tiktok.__main__ import build_parser, main
from agents_tiktok.stt import TranscriptionSegment


@pytest.fixture()
def synthetic_tone(tmp_path: Path) -> Path:
    """One-second synthetic audio for local extraction plumbing; no speech inference."""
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


def test_transcribe_local_requires_explicit_model_path(capsys):
    with pytest.raises(SystemExit) as raised:
        build_parser().parse_args(["transcribe-local", "input.wav"])

    assert raised.value.code == 2
    assert "--model-path" in capsys.readouterr().err


def test_transcribe_local_missing_model_is_a_clear_json_error(synthetic_tone: Path, tmp_path: Path, capsys):
    code = main(
        [
            "--db",
            str(tmp_path / "unused" / "collection.sqlite3"),
            "transcribe-local",
            str(synthetic_tone),
            "--model-path",
            str(tmp_path / "not-installed-model"),
        ]
    )

    captured = capsys.readouterr()
    error = json.loads(captured.err)
    assert code == 1
    assert captured.out == ""
    assert error["error_type"] == "STTUnavailableError"
    assert "local faster-whisper model directory not found" in error["error"]
    assert not (tmp_path / "unused").exists()


def test_transcribe_local_missing_backend_is_a_clear_json_error(
    synthetic_tone: Path, tmp_path: Path, monkeypatch, capsys
):
    import sys

    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    model_dir = tmp_path / "present-local-model"
    model_dir.mkdir()

    code = main(
        ["transcribe-local", str(synthetic_tone), "--model-path", str(model_dir)]
    )

    captured = capsys.readouterr()
    error = json.loads(captured.err)
    assert code == 1
    assert captured.out == ""
    assert error["error_type"] == "STTUnavailableError"
    assert "faster-whisper is not installed" in error["error"]
    assert "optional 'stt' extra" in error["error"]


def test_transcribe_local_uses_injected_fake_backend_and_emits_timestamped_json(
    synthetic_tone: Path, tmp_path: Path, monkeypatch, capsys
):
    from agents_tiktok import stt

    model_dir = tmp_path / "fake-local-model"
    model_dir.mkdir()
    observed = {}

    class FakeBackend:
        method = "test-fake"
        model = "no-inference"

        def transcribe(self, audio_path: Path):
            observed["audio_path"] = audio_path
            assert audio_path.is_file()
            assert audio_path.suffix == ".wav"
            return iter([TranscriptionSegment(0.125, 0.875, "fake transcript")])

    def load_fake_model(path: Path):
        observed["model_path"] = path
        return FakeBackend()

    monkeypatch.setattr(stt, "_load_faster_whisper", load_fake_model)

    code = main(
        ["transcribe-local", str(synthetic_tone), "--model-path", str(model_dir)]
    )

    captured = capsys.readouterr()
    output = json.loads(captured.out)
    timestamp = datetime.fromisoformat(output["timestamp_utc"])
    assert code == 0
    assert captured.err == ""
    assert timestamp.tzinfo is not None
    assert output["source"] == str(synthetic_tone.resolve())
    assert output["method"] == "test-fake"
    assert output["model"] == "no-inference"
    assert output["text"] == "fake transcript"
    assert output["segments"] == [
        {"start_seconds": 0.125, "end_seconds": 0.875, "text": "fake transcript"}
    ]
    assert observed["model_path"] == model_dir.resolve()
    assert observed["audio_path"].suffix == ".wav"
