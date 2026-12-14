from __future__ import annotations

import json
from pathlib import Path

from agents_tiktok.models import VideoRecord
from agents_tiktok.public_ui import search_corpus
from agents_tiktok.repository import Repository
from scripts.import_index_candidates import import_candidates


def _observation(query: str, *, result_url: str = "https://www.tiktok.com/discover/example") -> dict:
    return {
        "query": query,
        "lang": "en",
        "title": "Indexed title, not verified",
        "snippet": "Indexed snippet, not verified @moelueker",
        "result_url": result_url,
        "url_location": "snippet",
        "retrieval_source": "web_search_index",
    }


def _candidate(
    video_id: str = "7498863387430964511",
    handle: str = "moelueker",
    *,
    url: str | None = None,
    observations: list[dict] | None = None,
) -> dict:
    return {
        "video_id": video_id,
        "handle": handle,
        "url": url or f"https://www.tiktok.com/@{handle}/video/{video_id}",
        "retrieval_source": "web_search_index",
        "observations": observations or [_observation("site:tiktok.com example")],
        "scope_note": (
            "Public web-index candidate only; not native TikTok search or "
            "content/comment verification."
        ),
    }


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def test_rejects_mismatched_video_id_and_non_direct_url(conn, tmp_path):
    mismatch = _candidate(url="https://www.tiktok.com/@moelueker/video/7498863387430964512")
    non_direct = _candidate(video_id="7500783348764151083", handle="otheruser")
    non_direct["url"] = "https://www.tiktok.com/discover/example"
    input_path = tmp_path / "candidates.jsonl"
    _write_jsonl(input_path, [mismatch, non_direct])

    report = import_candidates(conn, input_path)

    assert report["invalid"] == 2
    assert report["inserted"] == 0
    assert conn.execute("SELECT COUNT(*) FROM video").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM comment").fetchone()[0] == 0
    run_status = conn.execute(
        "SELECT status FROM collection_run WHERE id = ?", (report["run_id"],)
    ).fetchone()
    assert run_status is not None and run_status[0] == "partial"


def test_deduplicates_by_id_preserves_observations_and_indexes_honest_evidence(conn, tmp_path):
    first = _candidate(observations=[_observation("query one")])
    second = _candidate(observations=[_observation("query two", result_url="https://www.tiktok.com/discover/second")])
    input_path = tmp_path / "candidates.jsonl"
    _write_jsonl(input_path, [first, second])

    report = import_candidates(conn, input_path)

    assert report["inserted"] == 1
    assert report["unchanged"] == 0
    assert report["duplicates"] == 1
    assert report["invalid"] == 0
    assert report["observations_preserved"] == 2
    assert report["evidence_created"] == 1
    assert report["comments_inserted"] == 0
    assert report["comments_fetched"] is False

    video = conn.execute("SELECT * FROM video WHERE source_id = ?", (first["video_id"],)).fetchone()
    assert video is not None
    assert video["url"] == first["url"]
    assert video["description"].startswith("[Unverified web-search-index snippet]")
    assert "Indexed title, not verified" in video["description"]
    assert "Indexed snippet, not verified" in video["description"]
    assert len(video["description"]) <= 1200
    raw = json.loads(video["raw_json"])
    assert raw["provenance"] == {
        "kind": "index",
        "strategy": "web_search_index",
        "native_tiktok_search": False,
    }
    assert raw["content_verification"] == "not_performed"
    assert raw["comments_fetched"] is False
    assert [item["query"] for item in raw["index_observations"]] == ["query one", "query two"]
    assert all(item["verified"] is False for item in raw["index_observations"])
    assert all(
        "title_unverified" in item and "snippet_unverified" in item
        for item in raw["index_observations"]
    )

    public = search_corpus(conn, "Indexed snippet")
    assert public["count"] == 1
    result = public["results"][0]
    assert "[Unverified web-search-index snippet]" in result["description"]
    assert "Indexed snippet, not verified" in result["description"]
    assert result["matched_in"] == ["description"]
    assert result["url"] is None
    assert "@moelueker" not in result["description"]
    assert "author" not in result and "handle" not in result
    assert "source_id" not in result and "raw_json" not in result

    run = Repository(conn).get_run(report["run_id"])
    assert run["source"] == "index"
    assert run["meta"]["provenance"]["kind"] == "index"
    assert run["meta"]["provenance"]["strategy"] == "web_search_index"
    assert run["meta"]["provenance"]["native_tiktok_search"] is False
    assert run["meta"]["content_verification"] == "not_performed"
    assert run["meta"]["comments_fetched"] is False
    evidence = conn.execute("SELECT * FROM evidence WHERE run_id = ?", (report["run_id"],)).fetchall()
    assert len(evidence) == 1
    assert evidence[0]["source"] == "web_search_index"
    assert evidence[0]["source_url"] == "https://www.tiktok.com/discover/example"
    assert "unverified" in evidence[0]["quote"]
    assert conn.execute("SELECT COUNT(*) FROM comment").fetchone()[0] == 0


def test_description_uses_best_snippet_with_bound_and_preserves_full_observation(conn, tmp_path):
    long_snippet = "rareindexedphrase " + "indexword " * 300
    observations = [
        _observation("short result"),
        {
            **_observation("longer result"),
            "title": "Best preserved title",
            "snippet": long_snippet,
        },
    ]
    input_path = tmp_path / "candidates.jsonl"
    _write_jsonl(input_path, [_candidate(observations=observations)])

    report = import_candidates(conn, input_path)

    video = conn.execute(
        "SELECT description, raw_json FROM video WHERE source_id = ?",
        ("7498863387430964511",),
    ).fetchone()
    assert video is not None
    assert len(video["description"]) == 1200
    assert video["description"].startswith("[Unverified web-search-index snippet]")
    assert "Best preserved title" in video["description"]
    assert "rareindexedphrase" in video["description"]
    assert "Indexed snippet, not verified" not in video["description"]
    raw = json.loads(video["raw_json"])
    assert raw["index_observations"][1]["snippet_unverified"] == long_snippet
    assert raw["content_verification"] == "not_performed"
    assert raw["provenance"]["native_tiktok_search"] is False
    assert report["comments_inserted"] == 0
    assert conn.execute("SELECT COUNT(*) FROM comment").fetchone()[0] == 0


def test_reimport_is_idempotent_for_video_rows(conn, tmp_path):
    input_path = tmp_path / "candidates.jsonl"
    _write_jsonl(input_path, [_candidate()])

    first = import_candidates(conn, input_path)
    second = import_candidates(conn, input_path)

    assert first["inserted"] == 1
    assert first["unchanged"] == 0
    assert second["inserted"] == 0
    assert second["updated"] == 0
    assert second["unchanged"] == 1
    assert conn.execute("SELECT COUNT(*) FROM video WHERE source = 'tiktok'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM comment").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM evidence WHERE object_type = 'video'").fetchone()[0] == 2


def test_existing_video_metadata_is_preserved_and_import_observations_are_idempotent(conn, tmp_path):
    candidate = _candidate()
    Repository(conn).upsert_video(
        VideoRecord(
            source="tiktok",
            source_id=candidate["video_id"],
            url=candidate["url"],
            author=candidate["handle"],
            description="Previously collected description",
            published_at="2025-01-01T00:00:00Z",
            raw={"existing_source": "native_collection"},
        )
    )
    input_path = tmp_path / "candidates.jsonl"
    _write_jsonl(input_path, [candidate])

    first = import_candidates(conn, input_path)
    second = import_candidates(conn, input_path)

    assert first["unchanged"] == 1
    assert second["unchanged"] == 1
    video = conn.execute("SELECT * FROM video WHERE source_id = ?", (candidate["video_id"],)).fetchone()
    assert video is not None
    assert video["description"] == "Previously collected description"
    assert video["published_at"] == "2025-01-01T00:00:00Z"
    raw = json.loads(video["raw_json"])
    assert raw["existing_source"] == "native_collection"
    indexed = raw["index_candidate_import"]
    assert indexed["provenance"]["strategy"] == "web_search_index"
    assert len(indexed["index_observations"]) == 1
    assert conn.execute("SELECT COUNT(*) FROM comment").fetchone()[0] == 0


def test_rejects_non_index_observation_provenance(conn, tmp_path):
    candidate = _candidate()
    candidate["observations"][0]["retrieval_source"] = "native_tiktok_search"
    input_path = tmp_path / "candidates.jsonl"
    _write_jsonl(input_path, [candidate])

    report = import_candidates(conn, input_path)

    assert report["invalid"] == 1
    assert report["inserted"] == 0
    assert conn.execute("SELECT COUNT(*) FROM video").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM comment").fetchone()[0] == 0
