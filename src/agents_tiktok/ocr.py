"""Optional local OCR extraction for video files (spike).

Isolated, dependency-lazy module for reading on-screen text out of a local video
file. It is deliberately decoupled from the rest of the codebase:

* It never touches the DB schema, collectors, jobs or model adapters.
* It never downloads media and never calls any TikTok endpoint; it operates only
  on a caller-provided local file path.
* All dependencies (ffmpeg/ffprobe, an OCR engine) are probed at point of use so
  importing this module never fails on a machine without them.

The pipeline is: probe the video duration with ``ffprobe`` -> sample a fixed
number of frames at evenly spaced timestamps with ``ffmpeg`` -> run each frame
through an OCR backend -> return a :class:`VideoOcrResult` that keeps every
timestamp and any per-frame error.

Two OCR backends are supported, resolved at runtime:

* ``TesseractBinaryBackend`` - shells out to the ``tesseract`` executable
  (fastest, no Python deps). Discovery order: ``shutil.which`` on ``PATH``,
  then a caller-supplied explicit path (for Nix-era absolute store paths).
* ``PytesseractBackend`` - uses the ``pytesseract`` Python package if it is
  installed. Tried after the binary backend.

Only the explicit binary backend can be exercised end-to-end in this repo's CI
environment; anything that cannot be exercised reports the exact reason as a
skipped test.
"""

from __future__ import annotations

import math
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

# A callable that extracts one frame as a PNG to a temp path.
FrameExtractor = Callable[[str, float], Path]


class OcrError(RuntimeError):
    """Raised when OCR could not run at all (no backend, no ffmpeg, bad file)."""


@dataclass(frozen=True)
class OcrFrame:
    """OCR output for a single sampled frame."""

    timestamp_s: float
    text: str
    confidence: float | None = None
    error: str | None = None


@dataclass(frozen=True)
class VideoOcrResult:
    """Full OCR result for a video, preserving timestamps and errors."""

    video_path: str
    frames: tuple[OcrFrame, ...] = ()
    framerate_hz: float = 0.0
    duration_s: float | None = None
    backend: str = ""

    @property
    def errors(self) -> tuple[str, ...]:
        """Only the errors, in frame order."""
        return tuple(f.error for f in self.frames if f.error)

    @property
    def error_count(self) -> int:
        return len(self.errors)

    @property
    def text_frames(self) -> tuple[OcrFrame, ...]:
        """Frames that produced any text, in frame order."""
        return tuple(f for f in self.frames if f.text)

    def joined_text(self, separator: str = "\n") -> str:
        """Concatenate all recognized text (useful for a transcript blob)."""
        return separator.join(f.text for f in self.frames if f.text)


def _run(cmd: Sequence[str], *, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError as e:
        raise OcrError(f"subprocess binary not found: {cmd[0]}") from e
    except subprocess.TimeoutExpired as e:
        raise OcrError(f"subprocess timed out after {timeout}s: {cmd[0]}") from e


# --------------------------------------------------------------------------- #
# ffmpeg frame extraction
# --------------------------------------------------------------------------- #
def probe_duration(video_path: str | Path, ffprobe_path: str = "ffprobe") -> float | None:
    """Return video duration in seconds via ``ffprobe``, or ``None`` if unknown.

    Raises :class:`OcrError` if ffprobe is missing or the probe fails entirely.
    """
    # Explicitly limit FFmpeg's input protocols: even a local playlist file can
    # otherwise reference remote media. OCR accepts local files only.
    r = _run([ffprobe_path, "-protocol_whitelist", "file,pipe,crypto,data",
              "-v", "error", "-show_entries", "format=duration",
              "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)])
    if r.returncode != 0:
        raise OcrError(f"ffprobe failed ({r.returncode}): {r.stderr.strip() or r.stdout.strip()}")
    try:
        value = float(r.stdout.strip())
    except ValueError:
        return None  # blank / non-numeric duration
    if not math.isfinite(value) or value <= 0.0:
        return None  # reject zero, negative, NaN and infinity
    return value


def extract_frame(video_path: str | Path, timestamp_s: float, out_png: str | Path,
                  ffmpeg_path: str = "ffmpeg") -> Path:
    """Extract the exact frame at ``timestamp_s`` from ``video_path`` to a PNG.

    Uses ``ffmpeg -ss <ts> -i <video> -frames:v 1 out.png`` (seek-then-decode is
    accurate for a single frame and cheap). Returns the output path.
    """
    try:
        timestamp_s = float(timestamp_s)
    except (TypeError, ValueError) as e:
        raise OcrError(f"frame timestamp must be a finite non-negative number, got {timestamp_s!r}") from e
    if not math.isfinite(timestamp_s) or timestamp_s < 0:
        raise OcrError(f"frame timestamp must be finite and non-negative, got {timestamp_s!r}")
    out = Path(out_png)
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg_path, "-nostdin", "-protocol_whitelist", "file,pipe,crypto,data",
           "-y", "-ss", f"{timestamp_s:.3f}", "-i", str(video_path),
           "-frames:v", "1", str(out)]
    try:
        r = _run(cmd)
    except OcrError:
        out.unlink(missing_ok=True)
        raise
    if r.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        out.unlink(missing_ok=True)
        raise OcrError(f"ffmpeg frame extraction failed at t={timestamp_s:.3f}: "
                       f"{r.stderr.strip() or r.stdout.strip() or 'no output file'}")
    return out


def build_frame_extractor(ffmpeg_path: str = "ffmpeg") -> Callable[[str, float], Path]:
    """Return a reusable ``(video_path, timestamp_s) -> PNG path`` callable."""

    def extract(video_path: str, timestamp_s: float) -> Path:
        tmp = Path(tempfile.gettempdir()) / f"agents_tiktok_ocr_{uuid.uuid4().hex}.png"
        return extract_frame(video_path, timestamp_s, tmp, ffmpeg_path=ffmpeg_path)

    return extract


_default_extractor: FrameExtractor | None = None


def _get_extractor(ffmpeg_path: str = "ffmpeg") -> FrameExtractor:
    global _default_extractor
    if _default_extractor is None or ffmpeg_path != "ffmpeg":
        _default_extractor = build_frame_extractor(ffmpeg_path)
    return _default_extractor


# --------------------------------------------------------------------------- #
# OCR backends
# --------------------------------------------------------------------------- #
class OcrBackend(Protocol):
    name: str

    def available(self) -> tuple[bool, str]:
        """Return ``(available, reason)``; reason explains an unavailable backend."""
        ...

    def recognize(self, image_path: str | Path) -> tuple[str, float | None]:
        """Return ``(text, confidence)`` for one image. Raise OcrError on failure."""
        ...


@dataclass
class TesseractBinaryBackend:
    """Shell out to the ``tesseract`` executable."""

    executable: str | None = None  # explicit path; falls back to shutil.which
    lang: str = "eng"
    psm: int = 6

    def __post_init__(self) -> None:
        self.name = f"tesseract-binary({self.executable or 'PATH'},lang={self.lang})"

    def _resolve(self) -> tuple[str, str]:
        """Return ``(command, wobbling reason)``; raise OcrError when unavailable."""
        exe = self.executable or shutil.which("tesseract")
        if not exe:
            raise OcrError("tesseract executable not found on PATH (and no explicit path given)")
        return exe, ""

    def available(self) -> tuple[bool, str]:
        return self._available()

    def _available(self) -> tuple[bool, str]:  # noqa: N802 - internal, no state
        try:
            exe, _ = self._resolve()
        except OcrError as e:
            return False, str(e)
        try:
            r = _run([exe, "--version"], timeout=30)
        except OcrError as e:
            return False, str(e)
        if r.returncode != 0:
            return False, f"tesseract --version failed ({r.returncode}): {r.stderr.strip()}"
        try:
            language_result = _run([exe, "--list-langs"], timeout=30)
        except OcrError as e:
            return False, str(e)
        if language_result.returncode != 0:
            return False, f"tesseract --list-langs failed ({language_result.returncode})"
        available_languages = {
            line.strip()
            for line in language_result.stdout.splitlines()
            if line.strip()
            and all(char.isascii() and (char.isalnum() or char == "_") for char in line.strip())
        }
        requested_languages = self.lang.split("+")
        if any(not language for language in requested_languages):
            return False, "Tesseract language codes must not be empty"
        missing_languages = sorted(set(requested_languages) - available_languages)
        if missing_languages:
            return False, f"Tesseract language data missing: {', '.join(missing_languages)}"
        return True, ""

    def recognize(self, image_path: str | Path) -> tuple[str, float | None]:
        exe, _ = self._resolve()
        r = _run([exe, str(image_path), "stdout", "-l", self.lang, "--psm", str(self.psm)])
        if r.returncode != 0:
            raise OcrError(f"tesseract failed ({r.returncode}): {r.stderr.strip() or r.stdout.strip()}")
        return r.stdout.strip(), None  # plain text mode exposes no confidence


# --------------------------------------------------------------------------- #
# Orchestrator
# --------------------------------------------------------------------------- #
def ocr_backends(binary: str | None = None) -> tuple[OcrBackend, ...]:
    """Ordered candidate backends. ``binary`` pins the tesseract executable."""
    candidates: list[OcrBackend] = [TesseractBinaryBackend(executable=binary)]
    try:
        import pytesseract  # noqa: F401  (probe only; not imported at module top)
    except ImportError:
        pass
    else:
        candidates.append(_PytesseractBackend())
    return tuple(candidates)


def pick_backend(binary: str | None = None) -> OcrBackend:
    """Return the first usable backend, else raise OcrError with the reasons."""
    backends = ocr_backends(binary)
    reasons: list[str] = []
    for b in backends:
        ok, reason = b.available()
        if ok:
            return b
        reasons.append(f"{b.name}: {reason or 'unavailable'}")
    raise OcrError("no usable OCR backend; " + "; ".join(reasons))


class _PytesseractBackend:
    """PIL/pytesseract backend; constructed only if pytesseract imports."""

    name = "pytesseract"

    def __init__(self, lang: str = "eng") -> None:
        import pytesseract  # local import: this object only exists when importable
        self._mod = pytesseract
        self._lang = lang

    def available(self) -> tuple[bool, str]:
        import shutil
        if not shutil.which("tesseract"):
            return False, "pytesseract needs the tesseract binary, not found on PATH"
        return True, ""

    def recognize(self, image_path: str | Path) -> tuple[str, float | None]:
        try:
            data = self._mod.image_to_data(str(image_path), lang=self._lang, output_type="dict")
        except Exception as e:  # noqa: BLE001 - surface any engine error to caller
            raise OcrError(f"pytesseract failed: {e}") from e
        words: list[str] = []
        conf: list[float] = []
        for w, c in zip(data.get("text", []), data.get("conf", []), strict=False):
            c = float(c) if str(c).replace(".", "").isdigit() else 0.0
            if w and c >= 0:
                words.append(str(w))
                conf.append(c)
        text = " ".join(words).strip()
        mean_conf = (sum(conf) / len(conf)) if conf else None
        return text, mean_conf


def ocr_video(video_path: str | Path, *,
              n_frames: int = 8,
              ffmpeg_path: str = "ffmpeg",
              ffprobe_path: str = "ffprobe",
              backend: OcrBackend | None = None,
              binary: str | None = None) -> VideoOcrResult:
    """Run OCR over a local video file and return timestamped per-frame results.

    Args:
        video_path: Absolute path to a local video file (never downloaded here).
        n_frames: How many evenly spaced frames to sample (>= 2 for spacing).
        ffmpeg_path/ffprobe_path: Overrides for the ffmpeg/ffprobe binaries.
        backend: Pre-built backend; else the first usable one is auto-picked.
        binary: Explicit ``tesseract`` executable path (used when ``backend`` is
            omitted). Lets callers pin a Nix store or alternate path.

    Raises:
        OcrError: no usable backend, or ffmpeg extraction fails.
    """
    video_path = str(video_path)
    if isinstance(n_frames, bool) or not isinstance(n_frames, int) or n_frames < 2:
        raise OcrError("n_frames must be an integer >= 2")
    if not video_path.strip() or not Path(video_path).is_file():
        raise OcrError(f"video_path must name an existing local file: {video_path!r}")
    if backend is None:
        b = pick_backend(binary=binary)
    else:
        b = backend
        available, reason = b.available()
        if not available:
            raise OcrError(reason or f"OCR backend unavailable: {b.name}")
    extractor = _get_extractor(ffmpeg_path=ffmpeg_path)

    duration = None
    try:
        duration = probe_duration(video_path, ffprobe_path=ffprobe_path)
    except OcrError:
        duration = None  # tolerate unknown duration; sample attempt may still work

    frames: list[OcrFrame] = []
    framerate_hz = 0.0
    if duration and n_frames >= 2:
        # Stay safely before the last presentation timestamp; container duration
        # commonly includes a boundary after the final decodable video frame.
        end = max(0.0, duration - max(0.1, duration * 0.05))
        framerate_hz = (n_frames - 1) / duration
        timestamps = ((end * i) / (n_frames - 1) for i in range(n_frames))
    else:
        # Unknown duration: preserve the requested sample count at marker points.
        markers = (0.1, 1.0, 2.0, 5.0, 10.0)
        timestamps = tuple(markers[i] if i < len(markers) else 10.0 + 5.0 * (i - 4)
                           for i in range(n_frames))

    for ts in timestamps:
        ts = float(ts)
        try:
            png = extractor(video_path, ts)
            try:
                text, conf = b.recognize(png)
            finally:
                # Remove the temporary frame once OCR has consumed it.
                Path(png).unlink(missing_ok=True)
        except OcrError as e:
            frames.append(OcrFrame(timestamp_s=ts, text="", confidence=None, error=str(e)))
            continue
        frames.append(OcrFrame(timestamp_s=ts, text=text, confidence=conf))

    return VideoOcrResult(
        video_path=video_path,
        frames=tuple(frames),
        framerate_hz=framerate_hz,
        duration_s=duration,
        backend=b.name,
    )