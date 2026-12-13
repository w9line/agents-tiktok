"""Command line entry point: ``python -m agents_tiktok``."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .api import serve
from .db import connect, init_db
from .discovery import BACKEND_FACTORIES, IndexDiscoveryAdapter
from .jobs import job_report, run_job
from .mcp_server import serve_stdio
from .repository import Repository
from .sources import FixtureTransport, TikTokAdapter, TikTokCommentClient, TikTokCommentsAdapter


def _default_db() -> str:
    return os.environ.get("AGENTS_TIKTOK_DB", "data/agents_tiktok.sqlite3")


def _open(path: str):
    conn = connect(path)
    init_db(conn)
    return conn


def cmd_init(args: argparse.Namespace) -> int:
    conn = _open(args.db)
    print(json.dumps({"db": args.db, "counts": Repository(conn).counts()}, indent=2))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    if not args.fixture:
        print(
            "error: no live collector is implemented; pass --fixture to replay a local payload.\n"
            "       This project does not claim working TikTok access.",
            file=sys.stderr,
        )
        return 2
    conn = _open(args.db)
    adapter = TikTokAdapter(FixtureTransport(args.fixture))
    outcome = run_job(conn, adapter, query=args.query, profile=args.profile)
    print(json.dumps(outcome.as_dict(), indent=2))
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


def cmd_status(args: argparse.Namespace) -> int:
    conn = _open(args.db)
    report = job_report(conn, args.run_id)
    if report is None:
        print(f"job {args.run_id} not found", file=sys.stderr)
        return 1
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
    if not args.fixture:
        print("error: --fixture is required; no live collector exists yet.", file=sys.stderr)
        return 2
    conn = _open(args.db)
    adapter = TikTokAdapter(FixtureTransport(args.fixture))
    httpd = serve(conn, lambda: adapter, host=args.host, port=args.port, verbose=args.verbose)
    print(f"serving on http://{args.host}:{args.port} (fixture-backed, not live TikTok)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    if not args.fixture:
        print("error: --fixture is required; no live TikTok collector exists.", file=sys.stderr)
        return 2
    conn = _open(args.db)
    adapter = TikTokAdapter(FixtureTransport(args.fixture))
    try:
        serve_stdio(conn, lambda: adapter)
    finally:
        conn.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agents-tiktok", description="Provenance-first TikTok research corpus")
    p.add_argument("--db", default=_default_db(), help="SQLite path (default: %(default)s)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="create the database and schema")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("run", help="execute a collection job from a local fixture")
    s.add_argument("query")
    s.add_argument("--profile", default="quick", choices=["quick", "wide", "very_deep"])
    s.add_argument("--fixture", help="path to a JSON fixture payload")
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
    s.add_argument("--fixture", help="path to a JSON fixture payload")
    s.add_argument("--verbose", action="store_true")
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("mcp", help="run the MCP stdio server (fixture-backed)")
    s.add_argument("--fixture", help="path to a local JSON fixture payload (required; no live collector)")
    s.set_defaults(func=cmd_mcp)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.db != ":memory:" and args.command != "discover":
        Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
