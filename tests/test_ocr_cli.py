from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from agents_tiktok import ocr
from agents_tiktok.ocr_cli import MAX_DURATION_SECONDS, MAX_FRAME_COUNT, main


def _json_error(captured) -> dict:
    assert captured.out == ""
    return json.loads(captured.err)


@pytest.mark.parametrize("count", ["1", str(MAX_FRAME_COUNT + 1), "nope"])
def test_ocr_local_rejects_invalid_frame_count_as_json(count: str, capsys):
    with pytest.raises(SystemExit) as raised:
        main(["clip.mp4", "--frames", count])

    error = _json_error(capsys.readouterr())
    assert raised.value.code == 2
    assert error["error_type"] == "ArgumentError"
    assert "frame count" in error["error"]


def test_ocr_local_help(capsys):
    with pytest.raises(SystemExit) as raised:
        main(["--help"])
    assert raised.value.code == 0
    assert "local video file" in capsys.readouterr().out


def test_ocr_local_rejects_invalid_language_as_json(capsys):
    with pytest.raises(SystemExit) as raised:
        main(["clip.mp4", "--lang", "rus;invalid"])

    error = _json_error(capsys.readouterr())
    assert raised.value.code == 2
    assert error["error_type"] == "ArgumentError"
    assert "language" in error["error"]


def test_ocr_local_russian_language_selects_tesseract_backend(tmp_path: Path, monkeypatch, capsys):
    media = tmp_path / "sample.mp4"
    media.write_bytes(b"local video placeholder")
    monkeypatch.setattr(ocr, "probe_duration", lambda *_args, **_kwargs: 1.0)
    observed = {}

    def fake_ocr_video(video_path, *, n_frames, backend):
        observed["backend"] = backend
        return ocr.VideoOcrResult(
            video_path=str(video_path),
            frames=(ocr.OcrFrame(0.0, "БЕСПЛАТНЫЙ ЧАТ"),),
            framerate_hz=0.0,
            duration_s=1.0,
            backend=backend.name,
        )

    monkeypatch.setattr(ocr, "ocr_video", fake_ocr_video)
    code = main([str(media), "--lang", "rus"])

    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["frames"][0]["text"] == "БЕСПЛАТНЫЙ ЧАТ"
    assert isinstance(observed["backend"], ocr.TesseractBinaryBackend)
    assert observed["backend"].lang == "rus"


def test_ocr_local_missing_file_is_json_and_does_not_probe(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setattr(ocr, "probe_duration", lambda *_args, **_kwargs: pytest.fail("must not probe"))

    code = main([str(tmp_path / "missing.mp4")])

    error = _json_error(capsys.readouterr())
    assert code == 1
    assert error["error_type"] == "OcrError"
    assert "local media file not found" in error["error"]


def test_ocr_local_rejects_url_without_fetching(monkeypatch, capsys):
    monkeypatch.setattr(ocr, "probe_duration", lambda *_args, **_kwargs: pytest.fail("must not fetch"))

    code = main(["https://example.invalid/video.mp4"])

    error = _json_error(capsys.readouterr())
    assert code == 1
    assert "local media file not found" in error["error"]


def test_ocr_local_input_size_bound_is_checked_before_probe(tmp_path: Path, monkeypatch, capsys):
    media = tmp_path / "large.mp4"
    media.write_bytes(b"video")
    monkeypatch.setattr("agents_tiktok.ocr_cli.MAX_INPUT_BYTES", 4)
    monkeypatch.setattr(ocr, "probe_duration", lambda *_args, **_kwargs: pytest.fail("must not probe"))

    code = main([str(media)])

    error = _json_error(capsys.readouterr())
    assert code == 1
    assert "exceeds input limit" in error["error"]


def test_ocr_local_duration_bound_is_checked_before_ocr(tmp_path: Path, monkeypatch, capsys):
    media = tmp_path / "long.mp4"
    media.write_bytes(b"video")
    monkeypatch.setattr(ocr, "probe_duration", lambda *_args, **_kwargs: MAX_DURATION_SECONDS + 1)
    monkeypatch.setattr(ocr, "ocr_video", lambda *_args, **_kwargs: pytest.fail("must not OCR"))

    code = main([str(media)])

    error = _json_error(capsys.readouterr())
    assert code == 1
    assert "exceeds duration limit" in error["error"]


def test_ocr_local_missing_engine_is_clear_json(tmp_path: Path, monkeypatch, capsys):
    media = tmp_path / "local.mp4"
    media.write_bytes(b"video")
    monkeypatch.setattr(ocr, "probe_duration", lambda *_args, **_kwargs: 1.0)

    def no_backend(*_args, **_kwargs):
        raise ocr.OcrError("no usable OCR backend; tesseract not found")

    monkeypatch.setattr(ocr, "pick_backend", no_backend)

    code = main([str(media)])

    error = _json_error(capsys.readouterr())
    assert code == 1
    assert error["error_type"] == "OcrError"
    assert "no usable OCR backend" in error["error"]


def test_ocr_local_injected_fake_backend_emits_timestamped_frames_and_errors(
    tmp_path: Path, monkeypatch, capsys
):
    media = tmp_path / "sample.mp4"
    media.write_bytes(b"local video placeholder")
    monkeypatch.setattr(ocr, "probe_duration", lambda *_args, **_kwargs: 4.0)
    frame_index = 0

    def fake_extractor(_video: str, _timestamp: float) -> Path:
        nonlocal frame_index
        frame_index += 1
        image = tmp_path / f"frame-{frame_index}.png"
        image.write_bytes(b"fake frame")
        return image

    monkeypatch.setattr(ocr, "_get_extractor", lambda **_kwargs: fake_extractor)

    class FakeBackend:
        name = "injected-test-backend"

        def __init__(self) -> None:
            self.calls = 0

        def available(self) -> tuple[bool, str]:
            return True, ""

        def recognize(self, _image_path: str | Path) -> tuple[str, float | None]:
            self.calls += 1
            if self.calls == 2:
                raise ocr.OcrError("synthetic frame OCR failure")
            return f"frame text {self.calls}", 0.75

    backend = FakeBackend()
    code = main([str(media), "--frames", "3"], backend=backend)

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    generated_at = datetime.fromisoformat(report["generation_timestamp_utc"])
    assert code == 0
    assert captured.err == ""
    assert generated_at.utcoffset() is not None
    assert report["source"] == str(media.resolve())
    assert report["duration_seconds"] == 4.0
    assert report["backend"] == "injected-test-backend"
    assert len(report["frames"]) == 3
    assert [frame["timestamp_seconds"] for frame in report["frames"]] == pytest.approx([0, 1.9, 3.8])
    assert report["frames"][0]["text"] == "frame text 1"
    assert report["frames"][1]["error"] == "synthetic frame OCR failure"
    assert report["errors"] == [
        {"timestamp_seconds": report["frames"][1]["timestamp_seconds"],
         "error": "synthetic frame OCR failure"}
    ]
    assert backend.calls == 3
    assert not list(tmp_path.glob("frame-*.png"))


def test_ffprobe_uses_local_protocol_allowlist(monkeypatch, tmp_path: Path):
    observed: list[str] = []

    def fake_run(command, **_kwargs):
        observed.extend(command)
        import subprocess

        return subprocess.CompletedProcess(command, 0, stdout="1.25\n", stderr="")

    monkeypatch.setattr(ocr, "_run", fake_run)
    assert ocr.probe_duration(tmp_path / "local.mp4") == 1.25
    assert "-protocol_whitelist" in observed
    assert observed[observed.index("-protocol_whitelist") + 1] == "file,pipe,crypto,data"
