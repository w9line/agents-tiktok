import json
from types import SimpleNamespace

from agents_tiktok.__main__ import main


def test_discover_cli_accepts_brave_backend():
    from agents_tiktok.__main__ import build_parser

    args = build_parser().parse_args(["discover", "AI router", "--backend", "brave"])

    assert args.query == "AI router"
    assert args.backend == ["brave"]


def test_discover_cli_reports_partial_results_and_selected_backend(monkeypatch, capsys):
    seen = {}

    class FakeAdapter:
        def __init__(self, backends=None, *, limit, timeout):
            seen["backends"] = backends
            seen["limit"] = limit
            seen["timeout"] = timeout

        def discover(self, query):
            seen["query"] = query
            return SimpleNamespace(
                status="partial",
                as_dict=lambda: {
                    "status": "partial",
                    "result_count": 0,
                    "errors": ["duckduckgo: search_engine_challenge (HTTP 202)"],
                },
            )

    monkeypatch.setattr("agents_tiktok.__main__.IndexDiscoveryAdapter", FakeAdapter)
    code = main(
        ["--db", ":memory:", "discover", "coffee", "--backend", "bing", "--limit", "4", "--timeout", "3"]
    )

    output = json.loads(capsys.readouterr().out)
    assert code == 3
    assert seen == {"backends": ["bing"], "limit": 4, "timeout": 3.0, "query": "coffee"}
    assert output["status"] == "partial"
    assert output["errors"] == ["duckduckgo: search_engine_challenge (HTTP 202)"]


def test_live_cli_adapter_builds_browser_then_index_fallback(monkeypatch):
    from agents_tiktok.__main__ import _adapter, build_parser

    seen = {}
    sentinel = object()

    def fake_builder(**kwargs):
        seen.update(kwargs)
        return sentinel

    monkeypatch.setattr("agents_tiktok.__main__.build_discovery_router", fake_builder)
    args = build_parser().parse_args(
        [
            "run",
            "AI router",
            "--live",
            "--proxy",
            "http://127.0.0.1:10808",
            "--chromium",
            "/usr/bin/chromium",
            "--profile-dir",
            "/tmp/anonymous-profile",
            "--videos",
            "3",
            "--comments",
            "9",
        ]
    )

    assert _adapter(args) is sentinel
    assert seen == {
        "browser": True,
        "index": True,
        "proxy": "http://127.0.0.1:10808",
        "chromium_path": "/usr/bin/chromium",
        "profile_dir": "/tmp/anonymous-profile",
        "max_videos": 3,
        "max_comments_per_video": 9,
    }


def test_discover_cli_does_not_create_database_directory(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    class FakeAdapter:
        def __init__(self, backends=None, *, limit, timeout):
            pass

        def discover(self, query):
            return SimpleNamespace(status="empty", as_dict=lambda: {"status": "empty", "result_count": 0})

    monkeypatch.setattr("agents_tiktok.__main__.IndexDiscoveryAdapter", FakeAdapter)
    code = main(["discover", "coffee"])

    assert code == 0
    assert not (tmp_path / "data").exists()
