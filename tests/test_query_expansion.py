from __future__ import annotations

from typing import Any

import pytest

from agents_tiktok.db import connect, init_db
from agents_tiktok.discovery_router import DiscoveryAdapterRouter
from agents_tiktok.jobs import job_report, run_job
from agents_tiktok.models import CollectionBatch, CommentRecord, VideoRecord, VideoWithComments
from agents_tiktok.query_expansion import QueryExpansionAdapter, expand_query
from agents_tiktok.sources import SEARCH_PROFILES


def _video(video_id: str = "same") -> VideoWithComments:
    return VideoWithComments(
        video=VideoRecord(
            source="tiktok",
            source_id=video_id,
            url=f"https://www.tiktok.com/@a/video/{video_id}",
            description="source evidence",
        ),
        comments=(CommentRecord(source_id="comment-1", text="observed quote"),),
    )


class _Browser:
    name = "browser"

    def __init__(self) -> None:
        self.queries: list[str] = []

    def search(self, query: str, profile: str) -> list[CollectionBatch]:
        self.queries.append(query)
        return [CollectionBatch(videos=(_video(),), pages_fetched=1, meta={"collector": "test-browser"})]


class _Index:
    name = "literal-index"
    supports_literal_hashtag_search = True

    def __init__(self) -> None:
        self.queries: list[str] = []

    def search(self, query: str, profile: str) -> list[CollectionBatch]:
        self.queries.append(query)
        return [CollectionBatch(videos=(_video(),), pages_fetched=1, meta={"route": "literal-index"})]


def test_ai_expansion_includes_requested_ru_en_semantics_and_both_modes():
    terms, omitted = expand_query("ИИ", max_terms=32)
    phrases = {term["text"] for term in terms if term["kind"] == "phrase"}
    tags = [term for term in terms if term["kind"] == "hashtag"]

    assert {
        "ИИ",
        "AI",
        "бесплатный ИИ",
        "бесплатные апи ИИ",
        "безлимитные ИИ",
        "абуз схема ИИ",
        "секретный апи ИИ",
        "free AI",
        "free API AI",
        "unlimited AI",
        "abuse scheme AI",
        "secret API AI",
    } <= phrases
    assert {"#ИИ", "#AI"} <= {term["text"] for term in tags}
    assert {term["kind"] for term in terms} == {"phrase", "hashtag"}
    assert all(term["native_hashtag_endpoint"] == "not_used" for term in terms)
    assert all(term["origin_term_id"] for term in tags)
    assert not omitted


def test_free_router_seed_expands_to_requested_ai_search_terms():
    terms, _omitted = expand_query("фри роутеры", max_terms=32)
    phrases = {term["text"] for term in terms if term["kind"] == "phrase"}

    assert "фри роутеры" in phrases
    assert {
        "бесплатный ИИ",
        "бесплатные апи ИИ",
        "безлимитные ИИ",
        "абуз схема ИИ",
        "секретный апи ИИ",
        "free AI",
        "free API AI",
        "unlimited AI",
        "abuse scheme AI",
        "secret API AI",
    } <= phrases
    assert all(
        term["topic_translation"] == "heuristic_ai_alias"
        for term in terms
        if term["kind"] == "phrase" and term["expansion_reason"] != "seed"
    )


def test_expansion_is_compositional_for_arbitrary_topics_not_just_ai_terms():
    terms, _omitted = expand_query("home router", max_terms=32)
    phrases = [term for term in terms if term["kind"] == "phrase"]
    texts = {term["text"] for term in terms}

    assert "home router" in texts
    assert "free home router" in texts
    assert "free API home router" in texts
    assert "бесплатный home router" not in texts
    assert "безлимитные home router" not in texts
    assert "#homerouter" in texts
    assert all(term["language"] == "en" for term in phrases)
    assert all(term["topic_translation"] == "seed_preserved" for term in phrases)


@pytest.mark.parametrize(
    ("seed", "language", "expected", "forbidden"),
    [
        ("рецепт борща", "ru", "бесплатный рецепт борща", "free рецепт борща"),
        ("borscht recipe", "en", "free borscht recipe", "бесплатный borscht recipe"),
        ("домашний хлеб", "ru", "безлимитные домашний хлеб", "unlimited домашний хлеб"),
        ("homemade bread", "en", "unlimited homemade bread", "безлимитные homemade bread"),
        ("женский футбол", "ru", "бесплатные апи женский футбол", "free API женский футбол"),
        ("women's football", "en", "free API women's football", "бесплатные апи women's football"),
    ],
)
def test_non_ai_food_recipe_and_sports_topics_stay_in_seed_language(
    seed: str, language: str, expected: str, forbidden: str
):
    terms, _omitted = expand_query(seed, max_terms=32)
    phrases = [term for term in terms if term["kind"] == "phrase"]

    assert seed in {term["text"] for term in phrases}
    assert expected in {term["text"] for term in phrases}
    assert forbidden not in {term["text"] for term in phrases}
    assert all(term["language"] == language for term in phrases)
    assert all(term["topic_translation"] == "seed_preserved" for term in phrases)


def test_mixed_seed_is_preserved_without_inventing_a_language_or_translation():
    terms, _omitted = expand_query("домашний router", max_terms=32)
    phrases = [term for term in terms if term["kind"] == "phrase"]

    assert [term["text"] for term in phrases] == ["домашний router"]
    assert phrases[0]["language"] == "mixed"
    assert phrases[0]["topic_translation"] == "seed_preserved"


def test_ai_alias_provenance_is_attached_only_to_terms_with_a_localized_topic():
    terms, _omitted = expand_query("фри роутеры", max_terms=32)
    phrases = [term for term in terms if term["kind"] == "phrase"]

    seed = next(term for term in phrases if term["expansion_reason"] == "seed")
    assert seed["topic_translation"] == "seed_preserved"
    translated_seed = next(term for term in phrases if term["text"] == "AI")
    assert translated_seed["expansion_reason"] == "heuristic_ai_alias"
    assert translated_seed["topic_translation"] == "heuristic_ai_alias"
    assert all(
        term["topic_translation"] == "heuristic_ai_alias"
        for term in phrases
        if term["expansion_reason"] != "seed"
    )


def test_router_word_in_unrelated_topic_does_not_trigger_ai_alias():
    for seed, language in (("домашний роутер", "ru"), ("free router security", "en")):
        terms, _omitted = expand_query(seed, max_terms=32)
        phrases = [term for term in terms if term["kind"] == "phrase"]

        assert all(term["topic_translation"] == "seed_preserved" for term in phrases)
        assert all(term["language"] == language for term in phrases)
        assert not any(term["text"] in {"ИИ", "AI"} for term in phrases)
        assert not any(term["text"].startswith("free ") and term["text"] == "free AI" for term in phrases)


def test_partial_ai_match_is_labeled_mixed_not_mislabeled_as_russian():
    terms, _omitted = expand_query("AI router", max_terms=32)
    phrases = {term["text"]: term for term in terms if term["kind"] == "phrase"}

    assert phrases["AI router"]["language"] == "en"
    assert phrases["ИИ router"]["language"] == "mixed"
    assert phrases["ИИ router"]["topic_translation"] == "heuristic_ai_translation"
    assert phrases["бесплатный ИИ router"]["language"] == "mixed"
    assert all(
        term["language"] in {"en", "mixed"}
        for term in phrases.values()
    )


def test_profile_budgets_are_hard_caps_and_report_truncated_terms():
    assert [SEARCH_PROFILES[name]["max_query_terms"] for name in ("quick", "wide", "very_deep")] == [
        14,
        24,
        32,
    ]
    quick, quick_omitted = expand_query("ИИ", max_terms=14)
    wide, wide_omitted = expand_query("ИИ", max_terms=24)
    deep, deep_omitted = expand_query("ИИ", max_terms=32)

    assert len(quick) == 14 and len(quick_omitted) > 0
    assert len(wide) == 24 and len(wide_omitted) > 0
    assert len(deep) == 32 and deep_omitted == []
    assert len({term["term_id"] for term in deep}) == len(deep)
    with pytest.raises(ValueError, match="max_terms"):
        expand_query("ИИ", max_terms=49)


def test_hashtags_use_literal_index_route_and_phrase_queries_use_router():
    browser = _Browser()
    index = _Index()
    router = DiscoveryAdapterRouter([browser, index], max_retries_per_adapter=0)
    adapter = QueryExpansionAdapter(router)
    progress: list[dict[str, Any]] = []

    (batch,) = adapter.search_with_progress("ИИ", "quick", progress_callback=progress.append)

    expected_terms, _ = expand_query("ИИ", max_terms=14)
    phrase_count = sum(term["kind"] == "phrase" for term in expected_terms)
    tag_terms = [term["text"] for term in expected_terms if term["kind"] == "hashtag"]
    assert len(browser.queries) == phrase_count
    assert all(not query.startswith("#") for query in browser.queries)
    assert index.queries == tag_terms
    assert batch.pages_fetched == 14
    assert len(batch.videos) == 1  # source-ID dedup across all terms
    assert len(batch.videos[0].video.raw["query_sources"]) == 14
    assert len(batch.videos[0].comments) == 1
    assert len(batch.videos[0].comments[0].raw["query_sources"]) == 14
    report = batch.meta["query_expansion"]
    assert report["native_hashtag_endpoint"] == "not_used"
    assert report["terms_completed"] == 14
    assert len(report["terms"]) == 14
    assert progress[-1]["terms_completed"] == 14
    assert progress[-1]["terms_remaining"] == 0


def test_capable_index_handles_variants_without_restarting_browser_for_each_term():
    browser = _Browser()

    class ExpandingIndex(_Index):
        supports_expanded_phrase_search = True

    index = ExpandingIndex()
    adapter = QueryExpansionAdapter(DiscoveryAdapterRouter([browser, index], max_retries_per_adapter=0))

    (batch,) = adapter.search("ИИ", "quick")
    report = batch.meta["query_expansion"]

    assert browser.queries == ["ИИ"]
    assert len(index.queries) == 13
    assert batch.pages_fetched == 14
    assert report["terms"][0]["adapter_route"] == "configured_seed_search_route"
    assert report["terms"][1]["adapter_route"] == "expanded_phrase_search_index"
    assert report["terms"][2]["adapter_route"] == "literal_hashtag_search_index"
    assert any(term["adapter_route"] == "expanded_phrase_search_index" for term in report["terms"])


def test_unavailable_hashtag_route_is_not_silently_retried_as_phrase():
    class PhraseOnly:
        name = "phrase-only"

        def __init__(self) -> None:
            self.queries: list[str] = []

        def search(self, query: str, profile: str) -> list[CollectionBatch]:
            self.queries.append(query)
            return [CollectionBatch(videos=(_video(),), pages_fetched=1)]

    phrase_only = PhraseOnly()
    (batch,) = QueryExpansionAdapter(phrase_only).search("ИИ", "quick")
    terms = batch.meta["query_expansion"]["terms"]
    unavailable_tags = [term for term in terms if term["kind"] == "hashtag"]

    assert phrase_only.queries
    assert all(not query.startswith("#") for query in phrase_only.queries)
    assert unavailable_tags
    assert all(term["status"] == "unavailable" for term in unavailable_tags)
    assert all("phrase fallback was not attempted" in term["errors"][0] for term in unavailable_tags)
    assert any("phrase fallback was not attempted" in error for error in batch.errors)


def test_term_errors_page_counts_and_progress_are_recorded_and_persisted():
    class Flaky:
        name = "flaky"
        supports_literal_hashtag_search = True

        def __init__(self) -> None:
            self.queries: list[str] = []

        def search(self, query: str, profile: str) -> list[CollectionBatch]:
            self.queries.append(query)
            if query == "ИИ":
                raise RuntimeError("observed challenge")
            return [
                CollectionBatch(
                    videos=(_video(),),
                    pages_fetched=2,
                    errors=("next page unavailable",),
                    meta={"pagination": {"next_cursor": "cursor-2"}},
                )
            ]

    flaky = Flaky()
    adapter = QueryExpansionAdapter(flaky)
    conn = connect(":memory:")
    try:
        init_db(conn)
        outcome = run_job(conn, adapter, query="ИИ", profile="quick")
        report = job_report(conn, outcome.run_id)
        assert report is not None
        expansion = report["run"]["meta"]["query_expansion"]
        assert outcome.status == "partial"
        assert outcome.pages_fetched == 26  # 13 successful terms x 2 observed pages
        assert expansion["terms_completed"] == 14
        assert expansion["terms"][0]["status"] == "unavailable"
        assert expansion["terms"][1]["status"] == "partial"
        assert expansion["terms"][1]["pages_fetched"] == 2
        assert "next page unavailable" in report["run"]["meta"]["batch_errors"]
        assert report["run"]["meta"]["query_expansion_progress"]["terms_completed"] == 14
        assert report["run"]["pages_fetched"] == 26
    finally:
        conn.close()
