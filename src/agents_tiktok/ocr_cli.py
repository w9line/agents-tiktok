"""Bounded, local-only command-line interface to the existing video OCR path."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn

from . import ocr

DEFAULT_FRAME_COUNT = 8
MIN_FRAME_COUNT = 2
MAX_FRAME_COUNT = 32
MAX_INPUT_BYTES = 256 * 1024 * 1024
MAX_DURATION_SECONDS = 15 * 60


class _JsonArgumentParser(argparse.ArgumentParser):
    """Keep CLI usage errors machine-readable too."""

    def error(self, message: str) -> NoReturn:
        print(json.dumps({"error_type": "ArgumentError", "error": message}), file=sys.stderr)
        self.exit(2)


def _frame_count(value: str) -> int:
    try:
        count = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("frame count must be an integer") from exc
    if not MIN_FRAME_COUNT <= count <= MAX_FRAME_COUNT:
        raise argparse.ArgumentTypeError(
            f"frame count must be between {MIN_FRAME_COUNT} and {MAX_FRAME_COUNT}"
        )
    return count


def _language(value: str) -> str:
    if not value or len(value) > 64 or not all(
        char.isascii() and (char.isalnum() or char in "_+") for char in value
    ):
        raise argparse.ArgumentTypeError("language must contain only ASCII letters, digits, '_' or '+'")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = _JsonArgumentParser(
        prog="ocr-local",
        description="Extract timestamped on-screen text from a bounded local video file.",
    )
    parser.add_argument("media", help="path to an existing local video file; URLs are not accepted")
    parser.add_argument(
        "--frames",
        type=_frame_count,
        default=DEFAULT_FRAME_COUNT,
        metavar="N",
        help=(
            f"evenly spaced frames to OCR ({MIN_FRAME_COUNT}..{MAX_FRAME_COUNT}; "
            f"default: {DEFAULT_FRAME_COUNT})"
        ),
    )
    parser.add_argument(
        "--lang",
        type=_language,
        default="eng",
        help=(
            "Tesseract language codes (for example eng, rus, or eng+rus); "
            "requires local language data"
        ),
    )
    return parser


def _error(exc: Exception) -> int:
    print(
        json.dumps({"error_type": type(exc).__name__, "error": str(exc)}, ensure_ascii=False),
        file=sys.stderr,
    )
    return 1


def _run_local_ocr(media: str, frame_count: int, *, backend: ocr.OcrBackend | None = None) -> dict:
    """Validate local resource bounds and return the timestamped OCR report."""
    path = Path(media).expanduser()
    try:
        path = path.resolve(strict=True)
    except OSError as exc:
        raise ocr.OcrError(f"local media file not found: {path}") from exc
    if not path.is_file():
        raise ocr.OcrError(f"local media path is not a regular file: {path}")

    try:
        input_bytes = path.stat().st_size
    except OSError as exc:
        raise ocr.OcrError(f"could not inspect local media file: {exc}") from exc
    if input_bytes > MAX_INPUT_BYTES:
        raise ocr.OcrError(
            f"local media exceeds input limit ({input_bytes} > {MAX_INPUT_BYTES} bytes)"
        )

    duration = ocr.probe_duration(path)
    if duration is None:
        raise ocr.OcrError("local media has no valid, positive duration")
    if duration > MAX_DURATION_SECONDS:
        raise ocr.OcrError(
            f"local media exceeds duration limit ({duration:.3f} > {MAX_DURATION_SECONDS:.3f} seconds)"
        )

    result = ocr.ocr_video(path, n_frames=frame_count, backend=backend)
    frames = [
        {
            "timestamp_seconds": frame.timestamp_s,
            "text": frame.text,
            "confidence": frame.confidence,
            "error": frame.error,
        }
        for frame in result.frames
    ]
    return {
        "generation_timestamp_utc": datetime.now(UTC).isoformat(),
        "source": str(path),
        "duration_seconds": result.duration_s,
        "framerate_hz": result.framerate_hz,
        "backend": result.backend,
        "frames": frames,
        "errors": [
            {"timestamp_seconds": frame.timestamp_s, "error": frame.error}
            for frame in result.frames
            if frame.error
        ],
    }


def main(argv: Sequence[str] | None = None, *, backend: ocr.OcrBackend | None = None) -> int:
    args = build_parser().parse_args(argv)
    if backend is None and args.lang != "eng":
        backend = ocr.TesseractBinaryBackend(lang=args.lang)
    try:
        report = _run_local_ocr(args.media, args.frames, backend=backend)
    except ocr.OcrError as exc:
        return _error(exc)
    except Exception as exc:  # noqa: BLE001 - command failures should remain JSON, not tracebacks
        return _error(exc)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through the console entrypoint
    raise SystemExit(main())
