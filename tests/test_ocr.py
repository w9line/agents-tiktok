"""Tests for the optional local OCR spike (src/agents_tiktok/ocr.py).

These tests are intentionally offline and do not require a real OCR engine unless
one is explicitly available on PATH or supplied via ``OCR_TESSERACT_BIN``. The
frame-extraction pipeline (ffprobe + ffmpeg) IS exercised with a real, tiny,
self-generated video; OCR runs against either the real ``tesseract`` binary
(when reachable) or a deterministic fake backend so the orchestration is always
covered.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from agents_tiktok import ocr


def _have(bin_: str) -> bool:
    return shutil.which(bin_) is not None


def _make_test_video(tmp_path: Path, seconds: float = 3.0) -> Path:
    """Render a tiny, deterministic text-overlay video with ffmpeg.

    Draws a solid grey background with large white text so a real OCR engine
    (when present) has a chance of reading it, and overlays a changing frame
    number so distinct samples yield distinct frames.
    """
    out = tmp_path / f"ocr_clip_{uuid.uuid4().hex[:8]}.mp4"
    vf = (
        "drawbox=x=0:y=0:w=iw:h=ih:color=darkgray:t=fill,"
        "drawtext=text='OCR SPIKETEST':fontcolor=white:fontsize=36:"
        "x=(w-text_w)/2:y=(h-text_h)/2:"
        "fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf,"
        "drawtext=text='%{n}':fontcolor=white:fontsize=24:x=16:y=16"
    )
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c=darkgray:s=320x200:d={seconds:.2f}",
        "-vf", vf,
        "-pix_fmt", "yuv420p",
        str(out),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not out.exists():
        pytest.skip(f"ffmpeg could not render fixture video: {r.stderr.strip()}")
    return out


# --------------------------------------------------------------------------- #
# Frame extraction (real ffmpeg/ffprobe)
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(not _have("ffmpeg"), reason="ffmpeg not available")
@pytest.mark.skipif(not _have("ffprobe"), reason="ffprobe not available")
class TestFrameExtraction:
    def test_probe_duration(self, tmp_path):
        v = _make_test_video(tmp_path, seconds=3.0)
        d = ocr.probe_duration(v)
        assert d is not None
        assert 2.5 <= d <= 3.5

    def test_probe_duration_missing_file(self, tmp_path):
        missing = tmp_path / "nope.mp4"
        with pytest.raises(ocr.OcrError):
            ocr.probe_duration(missing)

    def test_probe_duration_bad_binary(self, tmp_path):
        with pytest.raises(ocr.OcrError, match="binary not found"):
            ocr.probe_duration(tmp_path / "unused.mp4", ffprobe_path="/nonexistent/ffprobe")

    def test_extract_frame_real(self, tmp_path):
        v = _make_test_video(tmp_path)
        out = tmp_path / "frame.png"
        png = ocr.extract_frame(v, 1.0, out)
        assert png == out
        assert png.exists()
        assert png.stat().st_size > 0
        # PNG magic
        assert png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"

    def test_extract_frame_creates_parent(self, tmp_path):
        v = _make_test_video(tmp_path)
        out = tmp_path / "nested" / "deep" / "f.png"
        ocr.extract_frame(v, 1.0, out)
        assert out.exists()

    def test_extract_frame_missing_video(self, tmp_path):
        with pytest.raises(ocr.OcrError, match="ffmpeg frame extraction failed"):
            ocr.extract_frame(tmp_path / "gone.mp4", 0.0, tmp_path / "f.png")

    def test_extract_frame_bad_ffmpeg(self, tmp_path):
        with pytest.raises(ocr.OcrError, match="binary not found"):
            ocr.extract_frame(
                tmp_path / "unused.mp4", 0.0, tmp_path / "f.png", ffmpeg_path="/nonexistent/ffmpeg"
            )

    @pytest.mark.parametrize("timestamp", [-0.1, float("nan"), float("inf"), "not-a-number"])
    def test_extract_frame_rejects_bad_timestamp(self, tmp_path, timestamp):
        with pytest.raises(ocr.OcrError, match="timestamp"):
            ocr.extract_frame(tmp_path / "unused.mp4", timestamp, tmp_path / "f.png")

    def test_build_frame_extractor_isolated_tmp(self, tmp_path):
        """Each frame lands in a unique temp path outside the repo."""
        v = _make_test_video(tmp_path)
        extractor = ocr.build_frame_extractor()
        p1 = extractor(str(v), 0.5)
        p2 = extractor(str(v), 1.5)
        try:
            assert p1.exists() and p2.exists()
            assert p1 != p2
        finally:
            p1.unlink(missing_ok=True)
            p2.unlink(missing_ok=True)


def _tess_bin() -> str | None:
    env = os.environ.get("OCR_TESSERACT_BIN")
    if env and Path(env).exists():
        return env
    return shutil.which("tesseract")


def test_run_converts_subprocess_timeout(monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 1)

    monkeypatch.setattr(ocr.subprocess, "run", timeout)
    with pytest.raises(ocr.OcrError, match="timed out"):
        ocr._run(["slow-tool"], timeout=1)



class TestBackendDiscovery:
    def test_tesseract_binary_available_when_present(self):
        binary = _tess_bin()
        b = ocr.TesseractBinaryBackend(executable=binary)
        ok, reason = b.available()
        if binary:
            assert ok, reason
        else:
            assert not ok
            assert reason

    def test_tesseract_binary_bad_explicit_path(self):
        b = ocr.TesseractBinaryBackend(executable="/nonexistent/tesseract")
        ok, reason = b.available()
        assert not ok
        assert reason

    def test_tesseract_binary_reports_missing_language_data(self, monkeypatch):
        def fake_run(command, **_kwargs):
            if command[-1] == "--version":
                return subprocess.CompletedProcess(command, 0, stdout="tesseract 5.5.4", stderr="")
            if command[-1] == "--list-langs":
                return subprocess.CompletedProcess(
                    command, 0, stdout='List of available languages:\neng\n', stderr=""
                )
            pytest.fail(f"unexpected Tesseract command: {command}")

        monkeypatch.setattr(ocr, "_run", fake_run)
        backend = ocr.TesseractBinaryBackend(executable="/fake/tesseract", lang="rus")

        ok, reason = backend.available()

        assert not ok
        assert "language data missing: rus" in reason

    def test_ocr_video_rejects_unavailable_explicit_backend(self, tmp_path: Path, monkeypatch):
        video = tmp_path / "local.mp4"
        video.write_bytes(b"video")

        class UnavailableBackend:
            name = "missing-russian-data"

            def available(self) -> tuple[bool, str]:
                return False, "Tesseract language data missing: rus"

            def recognize(self, _image_path: str | Path) -> tuple[str, float | None]:
                pytest.fail("must not recognize with unavailable backend")
                raise AssertionError("unavailable backend must not recognize")

        monkeypatch.setattr(ocr, "_get_extractor", lambda **_kwargs: pytest.fail("must not extract"))

        with pytest.raises(ocr.OcrError, match="language data missing: rus"):
            ocr.ocr_video(video, n_frames=2, backend=UnavailableBackend())

    def test_pick_backend_raises_with_reasons_when_no_tesseract(self, monkeypatch):
        monkeypatch.setattr(ocr.shutil, "which", lambda *a, **k: None)
        monkeypatch.setattr(ocr, "_PytesseractBackend", lambda *a, **k: _UnusableBackend())
        with pytest.raises(ocr.OcrError, match="no usable OCR backend"):
            ocr.pick_backend(binary=None)


class _UnusableBackend:
    name = "fake-unusable"

    def available(self):
        return False, "intentionally unusable"

    def recognize(self, image_path):
        raise AssertionError("should not be called")


class FakeBackend:
    """Deterministic fake OCR: maps frame filename -> known text."""

    name = "fake-ocr"

    def __init__(self, text_by_png: dict[str, str] | None = None, default: str = "TEXT") -> None:
        self.text_by_png = text_by_png or {}
        self.default = default
        self.recognized: list[str] = []
        self.existed_during_recognition: list[bool] = []

    def available(self):
        return True, ""

    def recognize(self, image_path):
        p = Path(image_path)
        self.recognized.append(str(p))
        self.existed_during_recognition.append(p.is_file())
        return self.text_by_png.get(p.name, self.default), 0.99


# --------------------------------------------------------------------------- #
# Orchestration with a deterministic fake OCR backend
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(not (_have("ffmpeg") and _have("ffprobe")), reason="ffmpeg/ffprobe not available")
class TestVideoOcrFakeBackend:
    def test_full_pipeline_samples_expected_frames(self, tmp_path):
        v = _make_test_video(tmp_path, seconds=3.0)
        fake = FakeBackend()
        res = ocr.ocr_video(v, n_frames=4, backend=fake)
        assert len(res.frames) == 4
        # timestamps evenly spaced from 0 to ~3s
        ts = [f.timestamp_s for f in res.frames]
        assert ts[0] == pytest.approx(0.0, abs=0.01)
        assert res.duration_s is not None
        assert ts[-1] == pytest.approx(res.duration_s * 0.95, abs=0.02)
        assert res.framerate_hz == pytest.approx(3 / res.duration_s, rel=0.05)
        assert res.backend == "fake-ocr"
        assert all(f.text == "TEXT" for f in res.frames)
        assert res.text_frames
        assert res.error_count == 0
        # every sampled frame was actually written to a temp PNG
        assert len(fake.recognized) == 4
        assert all(fake.existed_during_recognition)
        assert all(not Path(p).exists() for p in fake.recognized)

    def test_n_frames_one_rejected(self):
        with pytest.raises(ocr.OcrError, match="n_frames"):
            ocr.ocr_video("unused.mp4", n_frames=1, backend=FakeBackend())

    def test_missing_video_rejected(self):
        with pytest.raises(ocr.OcrError, match="existing local file"):
            ocr.ocr_video("unused.mp4", backend=FakeBackend())

    def test_unknown_duration_preserves_requested_count_and_timestamps(self, tmp_path, monkeypatch):
        video = _make_test_video(tmp_path)
        monkeypatch.setattr(ocr, "probe_duration", lambda *args, **kwargs: None)

        def extractor(video_path, timestamp):
            frame = tmp_path / f"frame_{timestamp}.png"
            frame.write_bytes(b"deterministic test frame")
            return frame

        monkeypatch.setattr(ocr, "_get_extractor", lambda **kwargs: extractor)
        result = ocr.ocr_video(video, n_frames=6, backend=FakeBackend())
        assert [f.timestamp_s for f in result.frames] == [0.1, 1.0, 2.0, 5.0, 10.0, 15.0]
        assert len(result.frames) == 6
        assert result.framerate_hz == 0.0
        assert result.duration_s is None
        assert result.error_count == 0
        assert not list(tmp_path.glob("frame_*.png"))

    def test_joined_text(self, tmp_path):
        v = _make_test_video(tmp_path)
        fake = FakeBackend(default="HELLO")
        res = ocr.ocr_video(v, n_frames=3, backend=fake)
        assert res.joined_text("|") == "HELLO|HELLO|HELLO"

    def test_per_frame_error_recorded_with_timestamp(self, tmp_path, monkeypatch):
        v = _make_test_video(tmp_path)

        frame_paths = []

        class FailingFake(FakeBackend):
            def recognize(self, image_path):
                frame_paths.append(Path(image_path))
                assert Path(image_path).is_file()
                raise ocr.OcrError("boom at recognise")

        res = ocr.ocr_video(v, n_frames=3, backend=FailingFake(default="x"))
        assert len(res.frames) == 3
        assert res.error_count == 3
        assert len(res.errors) == 3
        assert all("boom" in e for e in res.errors)
        # timestamps still populated even on error frames
        assert all(f.timestamp_s >= 0 for f in res.frames)
        assert res.text_frames == ()
        assert all(not path.exists() for path in frame_paths)

    def test_errors_property_only_errors(self, tmp_path):
        v = _make_test_video(tmp_path)
        res = ocr.ocr_video(v, n_frames=2, backend=FakeBackend(default="ok"))
        assert res.error_count == 0
        assert res.errors == ()


# --------------------------------------------------------------------------- #
# Honest end-to-end OCR with the REAL tesseract binary (if reachable)
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(
    _tess_bin() is None,
    reason="tesseract binary not available; real text recognition unverified",
)
@pytest.mark.skipif(not (_have("ffmpeg") and _have("ffprobe")), reason="ffmpeg/ffprobe not available")
def test_end_to_end_real_tesseract(tmp_path):
    binary = _tess_bin()
    assert binary is not None
    b = ocr.TesseractBinaryBackend(executable=binary)
    v = _make_test_video(tmp_path, seconds=2.0)
    res = ocr.ocr_video(v, n_frames=3, backend=b)
    assert b.available()[0]
    assert len(res.frames) == 3
    assert res.error_count == 0
    assert "SPIKETEST" in res.joined_text().upper()


# --------------------------------------------------------------------------- #
# Temp-frame hygiene
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(not (_have("ffmpeg") and _have("ffprobe")), reason="ffmpeg/ffprobe not available")
def test_temp_frames_are_cleaned_up(tmp_path):
    video = _make_test_video(tmp_path)
    fake = FakeBackend(default="T")
    result = ocr.ocr_video(video, n_frames=2, backend=fake)
    assert result.error_count == 0
    assert len(fake.recognized) == 2
    assert all(fake.existed_during_recognition)
    assert all(not Path(path).exists() for path in fake.recognized)