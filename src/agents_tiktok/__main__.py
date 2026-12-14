"""Command line entry point: ``python -m agents_tiktok``."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from .api import serve
from .comment_backfill import BackfillLimits, TikTokCommentBackfill
from .db import connect, init_db
from .discovery import BACKEND_FACTORIES, IndexDiscoveryAdapter, build_discovery_router
from .hashtag import TikTokHashtagAdapter
from .jobs import job_report, run_job
from .mcp_server import serve_stdio
from .provenance import LIVE, CollectionAdapter, fixture_adapter, live_adapter
from .public_ui import BoundedThreadingHTTPServer, open_readonly
from .public_ui import make_handler as make_public_handler
from .repository import Repository
from .sources import FixtureTransport, TikTokAdapter, TikTokCommentClient, TikTokCommentsAdapter
from .stt import STTError, transcribe_file


def _default_db() -> str:
    return os.environ.get("AGENTS_TIKTOK_DB", "data/agents_tiktok.sqlite3")


def _open(path: str):
    conn = connect(path)
    init_db(conn)
    return conn


def _live_options(args):
    """Browser/index options shared by every live-capable surface."""
    return {
        "proxy": args.proxy,
        "chromium_path": args.chromium,
        "profile_dir": args.profile_dir,
        "max_videos": args.videos,
        "max_comments_per_video": args.comments,
    }


def _adapter(args):
    if args.live:
        return build_discovery_router(browser=True, index=True, **_live_options(args))
    if args.fixture:
        return TikTokAdapter(FixtureTransport(args.fixture))
    return None


def _collection_adapter(args) -> CollectionAdapter | None:
    """Provenance-bound adapter for the shared ``--live`` / ``--fixture`` choice.

    The live entry rebuilds its router per job: one Chromium profile is shared,
    so a stale router (and its retry state) must not leak between background
    jobs. Provenance is declared here and re-verified when the adapter is built.
    """
    if args.live:
        options = _live_options(args)
        return live_adapter(description="mcp:live browser+index", **options)
    if args.fixture:
        return fixture_adapter(args.fixture)
    return None


def _source_arguments(parser: argparse.ArgumentParser) -> None:
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--fixture", help="path to a local JSON fixture payload")
    source.add_argument("--live", action="store_true", help="search public TikTok using headless Chromium")
    parser.add_argument("--proxy", default=os.environ.get("TIKTOK_PROXY"), help="optional browser proxy URL")
    parser.add_argument(
        "--chromium",
        default=os.environ.get("TIKTOK_CHROMIUM_PATH"),
        help="Chromium executable path",
    )
    parser.add_argument(
        "--profile-dir",
        default=os.environ.get("TIKTOK_PROFILE_DIR"),
        help="anonymous persistent browser profile; default ~/.cache/agents-tiktok/browser-profile",
    )
    parser.add_argument(
        "--videos",
        type=int,
        help="optional per-query video cap (cannot exceed profile limit)",
    )
    parser.add_argument("--comments", type=int, help="optional per-video comment cap (0 disables comments)")


def cmd_init(args: argparse.Namespace) -> int:
    conn = _open(args.db)
    print(json.dumps({"db": args.db, "counts": Repository(conn).counts()}, indent=2))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    adapter = _adapter(args)
    if adapter is None:
        print(
            "error: choose --live or --fixture for a collection source.\n"
            '       Live collection requires the optional dependencies: pip install ".[live]".',
            file=sys.stderr,
        )
        return 2
    conn = _open(args.db)
    outcome = run_job(conn, adapter, query=args.query, profile=args.profile)
    print(json.dumps(outcome.as_dict(), indent=2, ensure_ascii=False))
    return 0 if outcome.status in ("succeeded", "partial") else 1


def cmd_collect_video(args: argparse.Namespace) -> int:
    conn = _open(args.db)
    client = TikTokCommentClient(proxy_url=args.proxy or None)
    adapter = TikTokCommentsAdapter(
        client,
        max_comment_pages=args.max_comment_pages,
        max_reply_threads=args.max_reply_threads,
        max_reply_pages_per_thread=args.max_reply_pages_per_thread,
    )
    outcome = run_job(conn, adapter, query=args.video_id, profile=args.profile)
    print(json.dumps(outcome.as_dict(), indent=2, ensure_ascii=False))
    return 0 if outcome.status in ("succeeded", "partial") else 1


def cmd_comment_backfill(args: argparse.Namespace) -> int:
    """Operator-only, explicit-live backfill of comments for stored TikTok videos."""
    conn = _open(args.db)
    limits = BackfillLimits(
        max_api_pages=args.max_api_pages,
        max_total_comments=args.max_total_comments,
        max_elapsed_seconds=args.max_elapsed_seconds,
        max_comments_per_video=args.max_comments_per_video,
        max_pages_per_video=args.max_pages_per_video,
        page_size=args.page_size,
        min_request_interval=args.min_request_interval,
        request_timeout=args.timeout,
    )
    try:
        report = TikTokCommentBackfill(
            conn,
            limits=limits,
            checkpoint_path=args.checkpoint,
            timeout=args.timeout,
        ).run()
    except (ValueError, RuntimeError) as exc:
        print(json.dumps({"status": "failed", "error": f"{type(exc).__name__}: {exc}"}), file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(json.dumps(report.as_dict(), indent=2, ensure_ascii=False))
    return 0 if report.status == "succeeded" else 1


def cmd_collect_hashtag(args: argparse.Namespace) -> int:
    """Explicitly opted-in, bounded native hashtag collection."""
    adapter = TikTokHashtagAdapter(
        proxy=args.proxy or None,
        chromium_path=args.chromium or None,
        profile_dir=args.profile_dir or None,
        max_videos=args.videos,
        max_pages=args.pages,
        timeout=args.timeout,
    )
    conn = _open(args.db)
    outcome = run_job(conn, adapter, query=args.hashtag, profile="quick")
    print(json.dumps(outcome.as_dict(), indent=2, ensure_ascii=False))
    return 0 if outcome.status in ("succeeded", "partial") else 1


def cmd_status(args: argparse.Namespace) -> int:
    conn = _open(args.db)
    report = job_report(conn, args.run_id)
    if report is None:
        print(f"job {args.run_id} not found", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def cmd_transcribe_local(args: argparse.Namespace) -> int:
    """Transcribe one bounded local media file using an explicit local model."""
    try:
        result = transcribe_file(args.media, model_path=args.model_path)
    except STTError as exc:
        print(
            json.dumps({"error": str(exc), "error_type": type(exc).__name__}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1

    report = {
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "source": str(Path(args.media).expanduser().resolve()),
        "method": result.method,
        "model": result.model,
        "duration_seconds": result.duration_seconds,
        "sample_rate_hz": result.sample_rate_hz,
        "text": result.text,
        "segments": [
            {"start_seconds": segment.start, "end_seconds": segment.end, "text": segment.text}
            for segment in result.segments
        ],
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def cmd_discover(args: argparse.Namespace) -> int:
    try:
        if args.backend:
            adapter = IndexDiscoveryAdapter(args.backend, limit=args.limit, timeout=args.timeout)
        else:
            adapter = IndexDiscoveryAdapter(limit=args.limit, timeout=args.timeout)
        report = adapter.discover(args.query)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report.as_dict(), indent=2, ensure_ascii=False))
    if report.status == "unavailable":
        return 1
    if report.status == "partial":
        return 3
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    adapter = _adapter(args)
    if adapter is None:
        print("error: choose --live or --fixture for a collection source.", file=sys.stderr)
        return 2
    conn = _open(args.db)
    httpd = serve(
        conn,
        lambda: adapter,
        host=args.host,
        port=args.port,
        verbose=args.verbose,
        source=LIVE if args.live else "fixture",
        # A browser-backed adapter instance is shared by the factory; serialize
        # live jobs rather than invoking it concurrently from multiple workers.
        max_concurrency=1 if args.live else 2,
        # very_deep's collection budget is 30 minutes; leave a bounded 100s for
        # browser startup/teardown without letting the source run unbounded.
        job_timeout=1900.0 if args.live else None,
    )
    source = "live TikTok browser with search-index fallback" if args.live else "local fixture"
    print(f"serving on http://{args.host}:{args.port} ({source}-backed)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        httpd.job_runner.shutdown()  # type: ignore[attr-defined]
    return 0


def cmd_public_ui(args: argparse.Namespace) -> int:
    """Serve the anonymous read-only UI for the existing collected corpus."""
    try:
        conn = open_readonly(args.db)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: cannot open corpus read-only: {exc}", file=sys.stderr)
        return 2
    try:
        httpd = BoundedThreadingHTTPServer(
            (args.host, args.port),
            make_public_handler(conn),
        )
    except OSError as exc:
        conn.close()
        print(f"error: cannot bind public UI: {exc}", file=sys.stderr)
        return 2
    print(f"read-only public UI listening on http://{args.host}:{args.port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        conn.close()
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    try:
        adapter = _collection_adapter(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if adapter is None:
        print(
            "error: choose --live or --fixture for the MCP collection source.\n"
            '       Live collection requires the optional dependencies: pip install ".[live]".',
            file=sys.stderr,
        )
        return 2
    try:
        adapter.provenance()
    except (TypeError, ValueError) as exc:
        # A selected live route that cannot be built is a configuration error,
        # reported before the protocol starts rather than as a fixture fallback.
        print(f"error: cannot configure the {adapter.kind} MCP source: {exc}", file=sys.stderr)
        return 2
    conn = _open(args.db)
    try:
        serve_stdio(conn, adapter)
    finally:
        conn.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agents-tiktok", description="Provenance-first TikTok research corpus")
    p.add_argument("--db", default=_default_db(), help="SQLite path (default: %(default)s)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="create the database and schema")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("run", help="execute a bounded live or fixture-backed collection job")
    s.add_argument("query")
    s.add_argument("--profile", default="quick", choices=["quick", "wide", "very_deep"])
    _source_arguments(s)
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("collect-video", help="collect bounded TikTok comments and replies for a video ID")
    s.add_argument("video_id", help="numeric TikTok aweme/video ID (search is not performed)")
    s.add_argument("--profile", default="quick", choices=["quick", "wide", "very_deep"])
    s.add_argument(
        "--max-comment-pages", type=int, help="optional cap at or below the selected profile limit"
    )
    s.add_argument(
        "--max-reply-threads", type=int, help="optional cap at or below the selected profile limit"
    )
    s.add_argument(
        "--max-reply-pages-per-thread", type=int, help="optional cap at or below the selected profile limit"
    )
    s.add_argument(
        "--proxy", default=os.environ.get("TIKTOK_PROXY_URL"), help="HTTP(S) proxy (or TIKTOK_PROXY_URL)"
    )
    s.set_defaults(func=cmd_collect_video)

    s = sub.add_parser(
        "comment-backfill",
        help="backfill comments from public TikTok pages for already-stored TikTok videos",
    )
    s.add_argument(
        "--live", action="store_true", required=True, help="explicit opt-in to live TikTok API reads"
    )
    s.add_argument("--checkpoint", help="checkpoint JSON path (default: next to the SQLite database)")
    s.add_argument("--max-api-pages", type=int, default=620)
    s.add_argument("--max-total-comments", type=int, default=30000)
    s.add_argument("--max-elapsed-seconds", type=float, default=1800.0)
    s.add_argument("--max-comments-per-video", type=int, default=1000)
    s.add_argument("--max-pages-per-video", type=int, default=20)
    s.add_argument("--page-size", type=int, default=20)
    s.add_argument("--min-request-interval", type=float, default=1.0)
    s.add_argument("--timeout", type=float, default=15.0)
    s.set_defaults(func=cmd_comment_backfill)

    s = sub.add_parser(
        "collect-hashtag",
        help="collect a bounded native TikTok hashtag feed (visible browser/Xvfb required)",
    )
    s.add_argument("hashtag", help="one hashtag name, with optional leading #")
    s.add_argument("--live", action="store_true", required=True, help="explicit opt-in to live TikTok access")
    s.add_argument("--videos", type=int, default=10, help="maximum videos to retain (1-100; default: 10)")
    s.add_argument("--pages", type=int, default=2, help="maximum native item-list pages (1-5; default: 2)")
    s.add_argument("--timeout", type=float, default=35.0, help="overall timeout in seconds (1-60)")
    s.add_argument(
        "--proxy",
        default=os.environ.get("TIKTOK_PROXY") or os.environ.get("TIKTOK_PROXY_URL"),
        help="optional VPN/browser proxy (or TIKTOK_PROXY / TIKTOK_PROXY_URL)",
    )
    s.add_argument(
        "--chromium",
        default=os.environ.get("TIKTOK_CHROMIUM_PATH"),
        help="optional host Chromium executable path",
    )
    s.add_argument(
        "--profile-dir",
        default=os.environ.get("TIKTOK_PROFILE_DIR"),
        help="optional isolated profile (may contain cookies; do not share it)",
    )
    s.set_defaults(func=cmd_collect_hashtag)

    s = sub.add_parser(
        "transcribe-local",
        help="transcribe a bounded local media file using an existing local faster-whisper model",
        description=(
            "Transcribe one local audio/video file only. Requires an existing local faster-whisper model "
            "directory; model names are not resolved and weights or TikTok media are never downloaded. "
            "Input size and duration are bounded by the local STT defaults."
        ),
    )
    s.add_argument("media", help="path to a local audio/video file (no URL fetching)")
    s.add_argument(
        "--model-path",
        required=True,
        help="path to an existing local faster-whisper model directory (no model download)",
    )
    s.set_defaults(func=cmd_transcribe_local)

    s = sub.add_parser("discover", help="discover TikTok videos through public search indexes")
    s.add_argument("query")
    s.add_argument(
        "--backend",
        action="append",
        choices=sorted(BACKEND_FACTORIES),
        help="index backend; repeat to select multiple (default: all configured)",
    )
    s.add_argument("--limit", type=int, default=10, help="maximum canonical video URLs (1-20)")
    s.add_argument("--timeout", type=float, default=12.0, help="per-index request timeout seconds (1-60)")
    s.set_defaults(func=cmd_discover)

    s = sub.add_parser("status", help="show one job's status and coverage")
    s.add_argument("run_id", type=int)
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("serve", help="run the HTTP API")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8080)
    _source_arguments(s)
    s.add_argument("--verbose", action="store_true")
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser(
        "public-ui",
        help="serve the anonymous read-only UI for the existing collected corpus",
    )
    s.add_argument("--host", default="127.0.0.1", help="bind address (keep loopback behind a reverse proxy)")
    s.add_argument("--port", type=int, default=8001)
    s.set_defaults(func=cmd_public_ui)

    s = sub.add_parser("mcp", help="run the MCP stdio server over a live or fixture source")
    _source_arguments(s)
    s.set_defaults(func=cmd_mcp)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.db != ":memory:" and args.command not in {"discover", "public-ui", "transcribe-local"}:
        Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
