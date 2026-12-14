"""Bounded bilingual query expansion with literal hashtag routing and provenance.

This module expands a research seed into natural-language and hashtag queries
without claiming a native TikTok hashtag endpoint. Hashtag strings remain a
separate query kind and are sent only to adapters that explicitly support
literal hashtag searches; otherwise that term is recorded as unavailable rather
than silently retried as a phrase.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

from .discovery_router import DiscoveryAdapterRouter, DiscoveryError
from .models import CollectionBatch, CommentRecord, VideoWithComments
from .sources import SEARCH_PROFILES, SourceAdapter

MAX_EXPANSION_TERMS = 48
MAX_EXPANSION_QUERY_LENGTH = 500
HASHTAG_NOTE = (
    "No dedicated TikTok hashtag endpoint is invoked. The literal hashtag is "
    "queried through an explicitly hashtag-capable search-index adapter; it is "
    "never silently converted into a phrase query."
)


class SearchTerm(dict):
    """JSON-friendly term record with stable per-expansion provenance."""

    @property
    def term_id(self) -> str:
        return str(self["term_id"])


def _language(text: str) -> str:
    has_ru = re.search(r"[А-Яа-яЁё]", text) is not None
    has_en = re.search(r"[A-Za-z]", text) is not None
    if has_ru and has_en:
        return "mixed"
    if has_ru:
        return "ru"
    if has_en:
        return "en"
    return "und"


_AI_RU = re.compile(r"(?i)искусственн\w*\s+интеллект\w*|нейросет\w*|\bии\b")
_AI_EN = re.compile(r"(?i)\bartificial\s+intelligence\b|\bai\b")
_ROUTER_AI_CONTEXT = re.compile(
    r"(?i)(?:фри\s+роутер\w*|free\s+routers?)"
)


def _has_ai_router_alias(query: str) -> bool:
    return _ROUTER_AI_CONTEXT.fullmatch(query.strip()) is not None


def _localized_topic(query: str, language: str) -> str:
    """Translate common AI/router aliases; otherwise preserve the user's subject."""
    if _has_ai_router_alias(query):
        return "ИИ" if language == "ru" else "AI"
    if language == "ru" and _AI_EN.search(query):
        return _AI_EN.sub("ИИ", query).strip()
    if language == "en" and _AI_RU.search(query):
        return _AI_RU.sub("AI", query).strip()
    return query.strip()


def _hashtag(text: str) -> str | None:
    slug = "".join(char for char in text if char.isalnum())
    if not slug:
        return None
    # Bound generated tags while preserving a stable, useful query token.
    return "#" + slug[:99]


def _candidate_terms(query: str) -> list[dict[str, Any]]:
    source_language = _language(query)
    topic_ru = _localized_topic(query, "ru")
    topic_en = _localized_topic(query, "en")
    ai_translation_languages = {
        language
        for language, topic in (("ru", topic_ru), ("en", topic_en))
        if language != source_language and topic.casefold() != query.casefold()
    }
    if source_language in {"ru", "en"}:
        expansion_languages = (source_language, *sorted(ai_translation_languages))
    else:
        # Mixed-script and language-unknown seeds stay literal until a valid
        # translation can be established.
        expansion_languages = ()

    def topic_provenance(language: str) -> str:
        localized = topic_ru if language == "ru" else topic_en
        if localized.casefold() == query.casefold():
            return "seed_preserved"
        return "heuristic_ai_alias" if _has_ai_router_alias(query) else "heuristic_ai_translation"

    core: list[tuple[str, str, str]] = []
    if "ru" in expansion_languages and topic_ru:
        core.extend(
            [
                (f"бесплатный {topic_ru}", "ru", "ru_free"),
                (f"бесплатные апи {topic_ru}", "ru", "ru_free_api"),
                (f"безлимитные {topic_ru}", "ru", "ru_unlimited"),
                (f"абуз схема {topic_ru}", "ru", "ru_abuse_scheme"),
                (f"секретный апи {topic_ru}", "ru", "ru_secret_api"),
            ]
        )
    if "en" in expansion_languages and topic_en:
        core.extend(
            [
                (f"free {topic_en}", "en", "en_free"),
                (f"free API {topic_en}", "en", "en_free_api"),
                (f"unlimited {topic_en}", "en", "en_unlimited"),
                (f"abuse scheme {topic_en}", "en", "en_abuse_scheme"),
                (f"secret API {topic_en}", "en", "en_secret_api"),
            ]
        )
    extra: list[tuple[str, str, str]] = []
    if "ru" in expansion_languages and topic_ru:
        extra.extend(
            [
                (f"бесплатный доступ к {topic_ru}", "ru", "ru_free_access"),
                (f"без ограничений {topic_ru}", "ru", "ru_without_limits"),
            ]
        )
    if "en" in expansion_languages and topic_en:
        extra.extend(
            [
                (f"free access to {topic_en}", "en", "en_free_access"),
                (f"{topic_en} without limits", "en", "en_without_limits"),
            ]
        )

    phrases: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add_phrase(text: str, reason: str, provenance: str = "seed_preserved") -> None:
        value = text.strip()
        key = value.casefold()
        if value and key not in seen and len(value) <= MAX_EXPANSION_QUERY_LENGTH:
            seen.add(key)
            phrases.append(
                {
                    "text": value,
                    "kind": "phrase",
                    "language": _language(value),
                    "expansion_reason": reason,
                    "topic_translation": provenance,
                }
            )

    add_phrase(query, "seed")
    target_language = "en" if source_language == "ru" else "ru"
    translated_seed = (
        (topic_en if source_language == "ru" else topic_ru)
        if target_language in expansion_languages
        else query
    )
    if translated_seed.casefold() != query.strip().casefold():
        translation_provenance = topic_provenance(target_language)
        add_phrase(translated_seed, translation_provenance, translation_provenance)
    for text, language, reason in core:
        add_phrase(text, reason, topic_provenance(language))

    # Root hashtags are deliberately early so even the quick profile covers
    # both query modes. Remaining tags are derived from exact phrase variants.
    ordered: list[dict[str, Any]] = []
    phrase_lookup: dict[str, dict[str, Any]] = {item["text"].casefold(): item for item in phrases}

    def add_hashtag(phrase: dict[str, Any]) -> None:
        tag = _hashtag(str(phrase["text"]))
        if tag is None:
            return
        ordered.append(
            {
                "text": tag,
                "kind": "hashtag",
                "language": phrase["language"],
                "expansion_reason": "literal_hashtag_variant",
                "topic_translation": phrase["topic_translation"],
                "origin_phrase": phrase["text"],
            }
        )

    ordered.append(phrases[0])
    add_hashtag(phrases[0])
    if translated_seed.casefold() != query.strip().casefold():
        translated = phrase_lookup.get(translated_seed.casefold())
        if translated:
            ordered.append(translated)
            add_hashtag(translated)
    ordered.extend(phrases[2:] if translated_seed.casefold() != query.strip().casefold() else phrases[1:])

    used_phrases = {str(item["text"]).casefold() for item in ordered if item["kind"] == "phrase"}
    for text, language, reason in extra:
        if text.casefold() not in used_phrases and len(text) <= MAX_EXPANSION_QUERY_LENGTH:
            extra_phrase = {
                "text": text,
                "kind": "phrase",
                "language": _language(text),
                "expansion_reason": reason,
                "topic_translation": topic_provenance(language),
            }
            phrases.append(extra_phrase)
            ordered.append(extra_phrase)

    already_tagged = {
        str(item.get("origin_phrase", "")).casefold() for item in ordered if item["kind"] == "hashtag"
    }
    for phrase in phrases:
        if phrase["text"].casefold() not in already_tagged:
            add_hashtag(phrase)
    # Hashtags added in the last loop should be placed after all natural phrases.
    phrase_terms = [item for item in ordered if item["kind"] == "phrase"]
    tag_terms = [item for item in ordered if item["kind"] == "hashtag"]
    return phrase_terms[:2] + tag_terms[:2] + phrase_terms[2:] + tag_terms[2:]


def expand_query(query: str, *, max_terms: int) -> tuple[list[SearchTerm], list[dict[str, str]]]:
    """Return bounded bilingual phrase/tag terms and the omitted-term trace."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must not be empty")
    if len(query) > MAX_EXPANSION_QUERY_LENGTH:
        raise ValueError(f"query must be at most {MAX_EXPANSION_QUERY_LENGTH} characters")
    if (
        isinstance(max_terms, bool)
        or not isinstance(max_terms, int)
        or not 1 <= max_terms <= MAX_EXPANSION_TERMS
    ):
        raise ValueError(f"max_terms must be an integer between 1 and {MAX_EXPANSION_TERMS}")

    candidates = _candidate_terms(query.strip())
    selected = candidates[:max_terms]
    omitted = candidates[max_terms:]
    phrase_ids: dict[str, str] = {}
    result: list[SearchTerm] = []
    for index, item in enumerate(selected, start=1):
        term_id = f"q{index:02d}"
        origin_phrase = item.get("origin_phrase")
        origin_term_id = phrase_ids.get(str(origin_phrase).casefold()) if origin_phrase else None
        term = SearchTerm(
            term_id=term_id,
            source_query=query.strip(),
            text=item["text"],
            kind=item["kind"],
            language=item["language"],
            expansion_reason=item["expansion_reason"],
            topic_translation=item["topic_translation"],
            origin_term_id=origin_term_id,
            search_mode="literal_hashtag" if item["kind"] == "hashtag" else "natural_language_phrase",
            native_hashtag_endpoint="not_used",
            hashtag_route_note=HASHTAG_NOTE if item["kind"] == "hashtag" else None,
            adapter_route="hashtag_capable_index_only"
            if item["kind"] == "hashtag"
            else "configured_search_route",
        )
        result.append(term)
        if item["kind"] == "phrase":
            phrase_ids[str(item["text"]).casefold()] = term_id
    return result, [
        {"text": item["text"], "kind": item["kind"], "language": item["language"]} for item in omitted
    ]


def _query_sources(raw: dict[str, Any], term: SearchTerm) -> list[dict[str, Any]]:
    current = raw.get("query_sources", [])
    sources = [dict(item) for item in current if isinstance(item, dict)] if isinstance(current, list) else []
    reference = {
        "term_id": term.term_id,
        "source_query": term["source_query"],
        "text": term["text"],
        "kind": term["kind"],
        "language": term["language"],
        "expansion_reason": term["expansion_reason"],
    }
    if reference not in sources:
        sources.append(reference)
    return sources


def _merge_video(
    existing: VideoWithComments | None, incoming: VideoWithComments, term: SearchTerm
) -> VideoWithComments:
    video_raw = dict(incoming.video.raw) if isinstance(incoming.video.raw, dict) else {}
    video_raw["query_sources"] = _query_sources(video_raw, term)
    incoming_comments = []
    for comment in incoming.comments:
        comment_raw = dict(comment.raw) if isinstance(comment.raw, dict) else {}
        comment_raw["query_sources"] = _query_sources(comment_raw, term)
        incoming_comments.append(replace(comment, raw=comment_raw))
    incoming = replace(
        incoming,
        video=replace(incoming.video, raw=video_raw),
        comments=tuple(incoming_comments),
    )
    if existing is None:
        return incoming

    existing_raw = dict(existing.video.raw) if isinstance(existing.video.raw, dict) else {}
    existing_raw["query_sources"] = _query_sources(existing_raw, term)
    comments: dict[str, CommentRecord] = {comment.source_id: comment for comment in existing.comments}
    for comment in incoming.comments:
        old = comments.get(comment.source_id)
        comment_raw = dict(comment.raw) if isinstance(comment.raw, dict) else {}
        comment_sources = _query_sources(comment_raw, term)
        comment_raw["query_sources"] = comment_sources
        if old is not None:
            old_raw = dict(old.raw) if isinstance(old.raw, dict) else {}
            old_sources = _query_sources(old_raw, term)
            old_raw["query_sources"] = old_sources
            comment = replace(old, raw=old_raw)
        else:
            comment = replace(comment, raw=comment_raw)
        comments[comment.source_id] = comment
    merged_video = replace(existing.video, raw=existing_raw)
    return VideoWithComments(video=merged_video, comments=tuple(comments.values()))


def _compact_source_meta(meta: dict[str, Any]) -> dict[str, Any]:
    """Keep the source's actual route and pagination trace without duplicating hits."""
    result: dict[str, Any] = {}
    for key in (
        "collector",
        "tokscrape_version",
        "browser_mode",
        "proxy",
        "limits",
        "search_pages_attempted",
        "search_pages_fetched",
        "pagination_budget_reached",
        "api_calls",
    ):
        if key in meta:
            result[key] = meta[key]
    discovery = meta.get("discovery")
    if isinstance(discovery, dict):
        result["discovery"] = {
            key: discovery.get(key)
            for key in (
                "adapter",
                "query",
                "status",
                "requested_limit",
                "result_count",
                "pages_requested",
                "pages_succeeded",
                "coverage_note",
            )
            if key in discovery
        }
        result["discovery"]["backends"] = [
            {
                key: backend.get(key)
                for key in (
                    "backend",
                    "status",
                    "http_status",
                    "reason",
                    "error",
                    "requested_limit",
                    "result_count",
                    "elapsed_ms",
                )
                if key in backend
            }
            for backend in discovery.get("backends", [])
            if isinstance(backend, dict)
        ]
    route = meta.get("discovery_router")
    if isinstance(route, dict):
        result["discovery_router"] = {
            key: route.get(key)
            for key in (
                "selected_adapter",
                "fallback_used",
                "max_retries_per_adapter",
                "attempts",
                "pages_fetched_failed_attempts",
            )
            if key in route
        }
    return result


def _expanded_phrase_adapter(adapter: SourceAdapter) -> SourceAdapter | None:
    candidates: Sequence[Any]
    if isinstance(adapter, DiscoveryAdapterRouter):
        candidates = adapter.adapters
    else:
        nested = getattr(adapter, "adapters", None)
        candidates = nested if isinstance(nested, (list, tuple)) else (adapter,)
    for candidate in candidates:
        if getattr(candidate, "supports_expanded_phrase_search", False):
            return candidate
    if getattr(adapter, "supports_expanded_phrase_search", False):
        return adapter
    return None


def _hashtag_adapter(adapter: SourceAdapter) -> SourceAdapter | None:
    candidates: Sequence[Any]
    if isinstance(adapter, DiscoveryAdapterRouter):
        candidates = adapter.adapters
    else:
        nested = getattr(adapter, "adapters", None)
        candidates = nested if isinstance(nested, (list, tuple)) else (adapter,)
    for candidate in candidates:
        if getattr(candidate, "supports_literal_hashtag_search", False):
            return candidate
    if getattr(adapter, "supports_literal_hashtag_search", False):
        return adapter
    return None


ProgressCallback = Callable[[dict[str, Any]], None]


class QueryExpansionAdapter:
    """Run bounded RU/EN phrase and hashtag terms through an existing source route."""

    def __init__(self, adapter: SourceAdapter) -> None:
        if not callable(getattr(adapter, "search", None)):
            raise TypeError("adapter must provide search(query, profile)")
        self.inner_adapter = adapter
        self.name = str(getattr(adapter, "name", "query-expansion"))
        self._hashtag_adapter = _hashtag_adapter(adapter)
        self._phrase_adapter = _expanded_phrase_adapter(adapter)
        self.supports_literal_hashtag_search = self._hashtag_adapter is not None

    @property
    def adapters(self):
        """Compatibility view for callers inspecting the configured route."""
        return getattr(self.inner_adapter, "adapters", ())

    def __getattr__(self, name: str) -> Any:
        """Preserve read-only route configuration attributes for diagnostics/tests."""
        return getattr(self.inner_adapter, name)

    def search(self, query: str, profile: str) -> list[CollectionBatch]:
        return self.search_with_progress(query, profile)

    def search_with_progress(
        self,
        query: str,
        profile: str,
        *,
        progress_callback: ProgressCallback | None = None,
    ) -> list[CollectionBatch]:
        if profile not in SEARCH_PROFILES:
            raise ValueError(f"unknown profile: {profile}")
        cfg = SEARCH_PROFILES[profile]
        terms, omitted = expand_query(query, max_terms=cfg["max_query_terms"])
        unique_videos: dict[tuple[str, str], VideoWithComments] = {}
        term_reports: list[dict[str, Any]] = []
        errors: list[str] = []
        pages_fetched = 0
        for index, term in enumerate(terms, start=1):
            term_pages = 0
            term_batches: list[CollectionBatch] = []
            term_errors: list[str] = []
            selected_adapter: SourceAdapter | None = self.inner_adapter
            if term["kind"] == "hashtag":
                selected_adapter = self._hashtag_adapter
                if selected_adapter is None:
                    term_errors.append(
                        "no dedicated hashtag endpoint or literal-hashtag adapter is configured; "
                        "phrase fallback was not attempted"
                    )
                else:
                    term["adapter_route"] = "literal_hashtag_search_index"
            elif term["expansion_reason"] != "seed" and self._phrase_adapter is not None:
                selected_adapter = self._phrase_adapter
                term["adapter_route"] = "expanded_phrase_search_index"
            else:
                term["adapter_route"] = "configured_seed_search_route"

            if selected_adapter is not None:
                try:
                    result = selected_adapter.search(term["text"], profile)
                    if not isinstance(result, (list, tuple)) or not result:
                        raise RuntimeError("adapter returned no batches; query result is unverified")
                    term_batches = list(result)
                    if not all(isinstance(batch, CollectionBatch) for batch in term_batches):
                        raise RuntimeError("adapter returned a malformed batch")
                    term_pages = sum(
                        batch.pages_fetched
                        + int(batch.meta.get("discovery_router", {}).get("pages_fetched_failed_attempts", 0))
                        for batch in term_batches
                    )
                    term_errors.extend(error for batch in term_batches for error in batch.errors)
                    term_videos = sum(len(batch.videos) for batch in term_batches)
                    if term_pages == 0 and term_videos == 0 and not term_errors:
                        term_errors.append("adapter reported zero pages; empty result is unverified")
                except DiscoveryError as exc:
                    term_pages = exc.pages_fetched
                    term_errors.append(f"{type(exc).__name__}: {exc}")
                    term_reports.append(
                        {
                            **term,
                            "status": "unavailable",
                            "pages_fetched": term_pages,
                            "videos_found": 0,
                            "errors": term_errors[:10],
                            "source_meta": {"attempts": list(exc.attempts)},
                        }
                    )
                    pages_fetched += term_pages
                    errors.extend(term_errors)
                    _emit_progress(
                        progress_callback,
                        terms,
                        index,
                        pages_fetched,
                        len(unique_videos),
                        term,
                        "unavailable",
                        len(errors),
                    )
                    continue
                except Exception as exc:  # noqa: BLE001 - term failure is persisted, then later terms continue
                    term_errors.append(f"{type(exc).__name__}: {str(exc)[:400]}")

            term_video_count = 0
            for batch in term_batches:
                for item in batch.videos:
                    key = (item.video.source, item.video.source_id)
                    current = unique_videos.get(key)
                    unique_videos[key] = _merge_video(current, item, term)
                    term_video_count += 1

            if term_errors:
                if term_video_count:
                    term_status = "partial"
                else:
                    term_status = "unavailable"
            elif term_video_count:
                term_status = "ok"
            else:
                term_status = "empty"
            pages_fetched += term_pages
            errors.extend(term_errors)
            source_meta = [_compact_source_meta(batch.meta) for batch in term_batches]
            term_reports.append(
                {
                    **term,
                    "status": term_status,
                    "pages_fetched": term_pages,
                    "videos_found": term_video_count,
                    "errors": term_errors[:10],
                    "source_meta": source_meta,
                }
            )
            _emit_progress(
                progress_callback,
                terms,
                index,
                pages_fetched,
                len(unique_videos),
                term,
                term_status,
                len(errors),
            )

        expansion_meta = {
            "version": "bilingual-query-expansion/1",
            "source_query": query.strip(),
            "profile": profile,
            "term_budget": cfg["max_query_terms"],
            "terms_planned": len(terms),
            "terms_completed": len(term_reports),
            "budget_truncated": bool(omitted),
            "omitted_terms": omitted,
            "terms": term_reports,
            "pages_fetched": pages_fetched,
            "unique_videos": len(unique_videos),
            "native_hashtag_endpoint": "not_used",
            "hashtag_route_note": HASHTAG_NOTE,
            "errors": errors[:100],
            "errors_truncated": len(errors) > 100,
        }
        if omitted:
            expansion_meta["coverage_note"] = (
                "Query expansion was truncated at the configured profile term budget; "
                "omitted terms are listed and were not searched."
            )
        return [
            CollectionBatch(
                videos=tuple(unique_videos.values()),
                pages_fetched=pages_fetched,
                errors=tuple(errors[:100]),
                meta={"query_expansion": expansion_meta, "profile": profile},
            )
        ]


def _emit_progress(
    callback: ProgressCallback | None,
    terms: Sequence[SearchTerm],
    completed: int,
    pages: int,
    videos: int,
    last_term: SearchTerm,
    status: str,
    error_count: int,
) -> None:
    if callback is None:
        return
    callback(
        {
            "version": "bilingual-query-expansion/1",
            "terms_planned": len(terms),
            "terms_completed": completed,
            "terms_remaining": len(terms) - completed,
            "pages_fetched": pages,
            "unique_videos": videos,
            "last_term": dict(last_term),
            "last_term_status": status,
            "errors_so_far": error_count,
        }
    )
