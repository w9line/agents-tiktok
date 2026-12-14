"""Bounded TikTok video discovery through configurable public search indexes.

This adapter queries search-engine result pages only. It does not call TikTok's
search API, fetch/verify the video page, or claim complete or current coverage.
The default HTTP transport uses urllib's configured proxy environment (including
an explicitly configured VPN proxy) and never silently substitutes fixtures.
"""

from __future__ import annotations

import base64
import binascii
import html
import json
import math
import os
import re
import ssl
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Literal, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlsplit
from urllib.request import Request, urlopen

from .discovery_router import MAX_ADAPTERS as MAX_ADAPTERS
from .discovery_router import MAX_RETRIES_PER_ADAPTER as MAX_RETRIES_PER_ADAPTER
from .discovery_router import DiscoveryAdapterError as DiscoveryAdapterError
from .discovery_router import DiscoveryAdapterRouter as DiscoveryAdapterRouter
from .discovery_router import DiscoveryError as DiscoveryError
from .models import CollectionBatch, VideoRecord, VideoWithComments
from .sources import SEARCH_PROFILES, SourceAdapter

MAX_QUERY_LENGTH = 500
MAX_RESULTS = 20
MAX_RESPONSE_BYTES = 2_000_000
MAX_TIMEOUT_SECONDS = 60.0

Status = Literal["ok", "empty", "partial", "unavailable"]
BackendStatus = Literal["ok", "empty", "unavailable"]

VIDEO_PATH = re.compile(r"^/@([^/]+)/video/(\d+)(?:/|$)", re.IGNORECASE)
CHALLENGE = re.compile(
    r"anomaly\.js|captcha|select all (?:the )?squares|bots use duckduckgo|"
    r"unusual traffic|our systems have detected",
    re.IGNORECASE,
)
BRAVE_LAYOUT = re.compile(
    r'title:"(?:\\.|[^"\\])*",url:"(?:\\.|[^"\\])*",'
    r'full_title:void 0,description:"(?:\\.|[^"\\])*"',
    re.S,
)
BRAVE_RESULT = re.compile(
    r'title:"((?:\\.|[^"\\])*)",url:"((?:\\.|[^"\\])*)",'
    r'full_title:void 0,description:"((?:\\.|[^"\\])*)"'
    r'(?:(?!title:").)*?original:"((?:\\.|[^"\\])*)"',
    re.S,
)


@dataclass(frozen=True)
class FetchResponse:
    """Small HTTP response value, injectable for deterministic offline tests."""

    status: int
    body: bytes


Fetcher = Callable[[Request, float], FetchResponse]


def _default_ssl_context() -> ssl.SSLContext:
    """Use explicit CA config or the host's standard bundle, never disable checks."""
    configured = os.environ.get("SSL_CERT_FILE")
    if configured:
        return ssl.create_default_context(cafile=configured)
    defaults = ssl.get_default_verify_paths()
    if defaults.cafile and os.path.isfile(defaults.cafile):
        return ssl.create_default_context(cafile=defaults.cafile)
    system_bundle = "/etc/ssl/certs/ca-certificates.crt"
    if os.path.isfile(system_bundle):
        return ssl.create_default_context(cafile=system_bundle)
    return ssl.create_default_context()


def _urlopen_fetcher(request: Request, timeout: float) -> FetchResponse:
    try:
        with urlopen(request, timeout=timeout, context=_default_ssl_context()) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
            return FetchResponse(response.status, body)
    except HTTPError as exc:
        return FetchResponse(exc.code, exc.read(MAX_RESPONSE_BYTES + 1))


def _validate_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit must be an integer")
    if not 1 <= limit <= MAX_RESULTS:
        raise ValueError(f"limit must be between 1 and {MAX_RESULTS}")


def _validate_timeout(timeout: float) -> None:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout):
        raise ValueError("timeout must be a finite number between 1 and 60 seconds")
    if not 1 <= timeout <= MAX_TIMEOUT_SECONDS:
        raise ValueError(f"timeout must be between 1 and {MAX_TIMEOUT_SECONDS:g} seconds")


def _validate_query_options(query: str, limit: int, timeout: float) -> None:
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must not be empty")
    if len(query) > MAX_QUERY_LENGTH:
        raise ValueError(f"query must be at most {MAX_QUERY_LENGTH} characters")
    _validate_limit(limit)
    _validate_timeout(timeout)


def _scoped_query(query: str) -> str:
    """Restrict ordinary queries to TikTok without duplicating an explicit site filter."""
    if re.search(r"\bsite:\s*(?:www\.)?tiktok\.com\b", query, re.IGNORECASE):
        return query
    return f"site:tiktok.com {query}"


def _unwrap_search_redirect(raw_url: str, base_url: str) -> str | None:
    """Unwrap common DDG and Bing result redirect URLs without following them."""
    candidate = html.unescape(raw_url.strip())
    for _ in range(3):
        try:
            parsed = urlsplit(urljoin(base_url, candidate))
        except ValueError:
            return None
        host = (parsed.hostname or "").lower().removeprefix("www.")
        params = parse_qs(parsed.query)
        target: str | None = None
        if host.endswith("duckduckgo.com"):
            target = (params.get("uddg") or [None])[0]
        elif host == "bing.com":
            value = (params.get("u") or [None])[0]
            if value and value.startswith("a1"):
                encoded = value[2:]
                try:
                    padded = encoded + "=" * (-len(encoded) % 4)
                    target = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
                except (ValueError, UnicodeDecodeError, binascii.Error):
                    target = None
            elif value and value.startswith(("http://", "https://")):
                target = value
        if not target:
            return candidate
        candidate = html.unescape(target)
    return candidate


def canonical_video_url(raw_url: str, *, base_url: str = "https://www.bing.com/") -> str | None:
    """Return a tracking-free canonical TikTok video URL, or None for other links.

    Short links are intentionally rejected: resolving them would fetch outside
    the index response and would turn an unconfirmed redirect into a video hit.
    """
    target = _unwrap_search_redirect(raw_url, base_url)
    if not target:
        return None
    try:
        parsed = urlsplit(urljoin(base_url, target))
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or parsed.username or parsed.password:
        return None
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host not in {"tiktok.com", "m.tiktok.com"}:
        return None
    match = VIDEO_PATH.match(unquote(parsed.path))
    if not match:
        return None
    username, video_id = match.groups()
    return f"https://www.tiktok.com/@{username}/video/{video_id}"


@dataclass(frozen=True)
class SearchHit:
    url: str
    title: str = ""
    snippet: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"url": self.url, "title": self.title, "snippet": self.snippet}


def _decode_brave_text(value: str) -> str:
    """Decode the JSON-style strings embedded in Brave's public HTML results."""
    try:
        value = json.loads('"' + value + '"')
    except (json.JSONDecodeError, TypeError):
        pass
    value = html.unescape(value)
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _parse_brave_results(body: str, limit: int) -> tuple[bool, list[SearchHit]]:
    """Parse only Brave's observed result objects and their original URLs."""
    recognized = bool(BRAVE_LAYOUT.search(body))
    hits: list[SearchHit] = []
    seen: set[str] = set()
    for match in BRAVE_RESULT.finditer(body):
        url = canonical_video_url(_decode_brave_text(match.group(4)), base_url="https://search.brave.com/")
        if not url or url in seen:
            continue
        seen.add(url)
        hits.append(
            SearchHit(
                url=url,
                title=_decode_brave_text(match.group(1)),
                snippet=_decode_brave_text(match.group(3)),
            )
        )
        if len(hits) >= limit:
            break
    return recognized, hits


@dataclass(frozen=True)
class BackendReport:
    backend: str
    status: BackendStatus
    requested_limit: int
    results: tuple[SearchHit, ...] = ()
    http_status: int | None = None
    reason: str | None = None
    error: str | None = None
    elapsed_ms: int = 0

    @property
    def result_count(self) -> int:
        return len(self.results)

    def as_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "status": self.status,
            "http_status": self.http_status,
            "reason": self.reason,
            "error": self.error,
            "requested_limit": self.requested_limit,
            "result_count": self.result_count,
            "elapsed_ms": self.elapsed_ms,
            "results": [hit.as_dict() for hit in self.results],
        }


@dataclass(frozen=True)
class DiscoveredVideo:
    url: str
    title: str = ""
    snippet: str = ""
    backends: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": self.title,
            "snippet": self.snippet,
            "backends": list(self.backends),
        }


@dataclass(frozen=True)
class DiscoveryReport:
    query: str
    status: Status
    requested_limit: int
    results: tuple[DiscoveredVideo, ...]
    backends: tuple[BackendReport, ...]
    pages_requested: int
    pages_succeeded: int
    coverage_note: str = (
        "Search-index discovery only: results may be stale or incomplete; "
        "no native TikTok search or video-page verification was performed."
    )

    @property
    def result_count(self) -> int:
        return len(self.results)

    @property
    def errors(self) -> tuple[str, ...]:
        messages = []
        for report in self.backends:
            if report.status == "unavailable":
                detail = report.reason or "unavailable"
                if report.http_status is not None:
                    detail += f" (HTTP {report.http_status})"
                if report.error:
                    detail += f": {report.error}"
                messages.append(f"{report.backend}: {detail}")
        return tuple(messages)

    def as_dict(self) -> dict[str, Any]:
        return {
            "adapter": "tiktok-index-discovery/1.0",
            "query": self.query,
            "status": self.status,
            "requested_limit": self.requested_limit,
            "result_count": self.result_count,
            "pages_requested": self.pages_requested,
            "pages_succeeded": self.pages_succeeded,
            "errors": list(self.errors),
            "backends": [report.as_dict() for report in self.backends],
            "results": [video.as_dict() for video in self.results],
            "coverage_note": self.coverage_note,
        }


class SearchBackend(Protocol):
    name: str

    def search(self, query: str, limit: int, timeout: float) -> BackendReport: ...


class _ResultParser(HTMLParser):
    """Extract only actual result-title anchors, not arbitrary page links."""

    def __init__(self, backend: str) -> None:
        super().__init__(convert_charrefs=True)
        self.backend = backend
        self.results: list[tuple[str, str]] = []
        self.recognized_layout = False
        self._bing_depth = 0
        self._bing_result_used = False
        self._anchor_href: str | None = None
        self._anchor_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = dict(attrs)
        classes = set((attrs_dict.get("class") or "").split())
        if self.backend == "bing" and tag == "ol" and attrs_dict.get("id") == "b_results":
            self.recognized_layout = True
        if self.backend == "bing" and tag == "li":
            if "b_algo" in classes:
                self._bing_depth += 1
                self._bing_result_used = False
                self.recognized_layout = True
            elif self._bing_depth:
                self._bing_depth += 1
        if self.backend == "duckduckgo" and "result__a" in classes:
            self.recognized_layout = True
            if tag == "a":
                self._start_anchor(attrs_dict.get("href"))
        elif self.backend == "bing" and tag == "a" and self._bing_depth and not self._bing_result_used:
            self._start_anchor(attrs_dict.get("href"))
            if self._anchor_href:
                self._bing_result_used = True

    def _start_anchor(self, href: str | None) -> None:
        if href:
            self._anchor_href = href
            self._anchor_text = []

    def handle_data(self, data: str) -> None:
        if self._anchor_href is not None:
            self._anchor_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._anchor_href is not None:
            title = " ".join("".join(self._anchor_text).split())
            self.results.append((self._anchor_href, title))
            self._anchor_href = None
            self._anchor_text = []
        if self.backend == "bing" and tag == "li" and self._bing_depth:
            self._bing_depth -= 1
            if self._bing_depth == 0:
                self._bing_result_used = False


class _HtmlSearchBackend:
    name: str
    endpoint: str
    parser_name: str

    def __init__(self, fetcher: Fetcher = _urlopen_fetcher) -> None:
        self._fetcher = fetcher

    def build_url(self, query: str, limit: int) -> str:
        raise NotImplementedError

    def _request(self, query: str, limit: int, timeout: float) -> Request:
        return Request(
            self.build_url(query, limit),
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )

    def _parse_results(self, body: str, limit: int) -> tuple[bool, list[SearchHit]]:
        parser = _ResultParser(self.parser_name)
        parser.feed(body)
        hits: list[SearchHit] = []
        seen: set[str] = set()
        for raw_url, title in parser.results:
            url = canonical_video_url(raw_url, base_url=self.endpoint)
            if not url or url in seen:
                continue
            seen.add(url)
            hits.append(SearchHit(url=url, title=title))
            if len(hits) >= limit:
                break
        return parser.recognized_layout, hits

    def search(self, query: str, limit: int, timeout: float) -> BackendReport:
        _validate_query_options(query, limit, timeout)
        started = time.monotonic()
        try:
            response = self._fetcher(self._request(query, limit, timeout), timeout)
        except (TimeoutError, URLError, OSError) as exc:
            reason = (
                "timeout"
                if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower()
                else "transport_error"
            )
            return BackendReport(
                backend=self.name,
                status="unavailable",
                requested_limit=limit,
                reason=reason,
                error=f"{type(exc).__name__}: {str(exc)[:200]}",
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
        except Exception as exc:  # noqa: BLE001 - custom backend transport error is surfaced
            return BackendReport(
                backend=self.name,
                status="unavailable",
                requested_limit=limit,
                reason="transport_error",
                error=f"{type(exc).__name__}: {str(exc)[:200]}",
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )

        elapsed_ms = int((time.monotonic() - started) * 1000)
        if len(response.body) > MAX_RESPONSE_BYTES:
            return BackendReport(
                backend=self.name,
                status="unavailable",
                requested_limit=limit,
                http_status=response.status,
                reason="response_too_large",
                elapsed_ms=elapsed_ms,
            )
        body = response.body.decode("utf-8", "replace")
        if response.status != 200:
            if response.status == 429:
                reason = "rate_limited"
            else:
                reason = "search_engine_challenge" if CHALLENGE.search(body) else f"http_{response.status}"
            return BackendReport(
                backend=self.name,
                status="unavailable",
                requested_limit=limit,
                http_status=response.status,
                reason=reason,
                elapsed_ms=elapsed_ms,
            )
        if CHALLENGE.search(body):
            return BackendReport(
                backend=self.name,
                status="unavailable",
                requested_limit=limit,
                http_status=response.status,
                reason="search_engine_challenge",
                elapsed_ms=elapsed_ms,
            )

        recognized, hits = self._parse_results(body, limit)
        if not recognized:
            return BackendReport(
                backend=self.name,
                status="unavailable",
                requested_limit=limit,
                http_status=response.status,
                reason="unrecognized_result_layout",
                elapsed_ms=elapsed_ms,
            )

        if hits:
            return BackendReport(
                backend=self.name,
                status="ok",
                requested_limit=limit,
                results=tuple(hits),
                http_status=response.status,
                elapsed_ms=elapsed_ms,
            )
        return BackendReport(
            backend=self.name,
            status="empty",
            requested_limit=limit,
            http_status=response.status,
            reason="no_matching_video_urls",
            elapsed_ms=elapsed_ms,
        )


class BingBackend(_HtmlSearchBackend):
    """Bing HTML search result adapter (one request; pagination is disabled)."""

    name = "bing"
    endpoint = "https://www.bing.com/search"
    parser_name = "bing"

    def build_url(self, query: str, limit: int) -> str:
        params = f"q={quote_plus(_scoped_query(query))}&count={limit}&setlang=en-US"
        return f"{self.endpoint}?{params}"


class DuckDuckGoBackend(_HtmlSearchBackend):
    """DuckDuckGo HTML SERP adapter (one request; pagination is disabled)."""

    name = "duckduckgo"
    endpoint = "https://html.duckduckgo.com/html/"
    parser_name = "duckduckgo"

    def build_url(self, query: str, limit: int) -> str:
        # DDG exposes a fixed SERP size; limit is enforced after canonicalization.
        return f"{self.endpoint}?q={quote_plus(_scoped_query(query))}"


class BraveBackend(_HtmlSearchBackend):
    """Brave public HTML search adapter (one request; no pagination or retries)."""

    name = "brave"
    endpoint = "https://search.brave.com/search"
    parser_name = "brave"

    def build_url(self, query: str, limit: int) -> str:
        return f"{self.endpoint}?q={quote_plus(_scoped_query(query))}&source=web"

    def _parse_results(self, body: str, limit: int) -> tuple[bool, list[SearchHit]]:
        return _parse_brave_results(body, limit)


BackendFactory = Callable[[Fetcher], SearchBackend]
BACKEND_FACTORIES: dict[str, BackendFactory] = {
    "bing": BingBackend,
    "duckduckgo": DuckDuckGoBackend,
    "brave": BraveBackend,
}
DEFAULT_BACKENDS = ("bing", "duckduckgo", "brave")


def register_backend(name: str, factory: BackendFactory, *, replace: bool = False) -> None:
    """Register a search-index backend factory for configuration by name."""
    normalized = name.strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", normalized):
        raise ValueError("backend name must be 1-32 lowercase ASCII letters, digits, '_' or '-'")
    if normalized in BACKEND_FACTORIES and not replace:
        raise ValueError(f"backend already registered: {normalized}")
    BACKEND_FACTORIES[normalized] = factory


def _make_backend(value: str | SearchBackend, fetcher: Fetcher) -> SearchBackend:
    if not isinstance(value, str):
        if not getattr(value, "name", None) or not callable(getattr(value, "search", None)):
            raise TypeError("backend objects must provide a name and search(query, limit, timeout)")
        return value
    name = value.strip().lower()
    try:
        return BACKEND_FACTORIES[name](fetcher)
    except KeyError as exc:
        configured = sorted(BACKEND_FACTORIES)
        raise ValueError(f"unknown search backend {value!r}; configured backends: {configured}") from exc


class IndexDiscoveryAdapter:
    """Search indexes for TikTok video URLs and retain per-index outcomes.

    ``backends`` accepts registered names or custom objects implementing
    ``SearchBackend``. Each backend gets at most one HTTP request per discovery;
    pagination, redirects to TikTok, and page verification are deliberately out
    of scope. The `search` method also conforms to the project's SourceAdapter
    contract so batches can be ingested with normal run provenance.
    """

    name = "tiktok_index"
    # This adapter sends the literal hashtag string to a public web search
    # index; it does not claim or call TikTok's dedicated hashtag API.
    supports_literal_hashtag_search = True
    supports_expanded_phrase_search = True

    def __init__(
        self,
        backends: Sequence[str | SearchBackend] | str = DEFAULT_BACKENDS,
        *,
        fetcher: Fetcher = _urlopen_fetcher,
        limit: int = 10,
        timeout: float = 12.0,
    ) -> None:
        if isinstance(backends, str):
            backends = (backends,)
        if not backends:
            raise ValueError("at least one search backend is required")
        if len(backends) > 5:
            raise ValueError("at most 5 search backends may be queried per discovery")
        _validate_limit(limit)
        _validate_timeout(timeout)
        self.backends = tuple(_make_backend(backend, fetcher) for backend in backends)
        names = [backend.name for backend in self.backends]
        if len(set(names)) != len(names):
            raise ValueError("backend names must be unique")
        self.limit = limit
        self.timeout = timeout

    def discover(self, query: str, *, limit: int | None = None) -> DiscoveryReport:
        requested_limit = self.limit if limit is None else limit
        _validate_query_options(query, requested_limit, self.timeout)
        backend_reports: list[BackendReport] = []
        for backend in self.backends:
            try:
                result = backend.search(query, requested_limit, self.timeout)
            except Exception as exc:  # noqa: BLE001 - plugin failures must be visible
                result = BackendReport(
                    backend=backend.name,
                    status="unavailable",
                    requested_limit=requested_limit,
                    reason="backend_error",
                    error=f"{type(exc).__name__}: {str(exc)[:200]}",
                )
            backend_reports.append(result)

        merged: dict[str, DiscoveredVideo] = {}
        for backend_report in backend_reports:
            for hit in backend_report.results:
                canonical = canonical_video_url(hit.url, base_url="https://www.tiktok.com/")
                if canonical is None:
                    continue
                existing = merged.get(canonical)
                if existing is None:
                    if len(merged) >= requested_limit:
                        continue
                    merged[canonical] = DiscoveredVideo(
                        url=canonical,
                        title=hit.title,
                        snippet=hit.snippet,
                        backends=(backend_report.backend,),
                    )
                else:
                    merged[canonical] = DiscoveredVideo(
                        url=canonical,
                        title=existing.title or hit.title,
                        snippet=existing.snippet or hit.snippet,
                        backends=(
                            existing.backends
                            if backend_report.backend in existing.backends
                            else existing.backends + (backend_report.backend,)
                        ),
                    )

        successful = sum(report.status != "unavailable" for report in backend_reports)
        unavailable = len(backend_reports) - successful
        if successful == 0:
            status: Status = "unavailable"
        elif merged or unavailable:
            # Search-index hits are useful discovery leads, not verified or
            # complete source observations; never label indexed results "ok".
            status = "partial"
        else:
            status = "empty"
        return DiscoveryReport(
            query=query,
            status=status,
            requested_limit=requested_limit,
            results=tuple(merged.values()),
            backends=tuple(backend_reports),
            pages_requested=len(backend_reports),
            pages_succeeded=successful,
        )

    def search(self, query: str, profile: str) -> list[CollectionBatch]:
        """Return one bounded discovery batch in the normal source adapter shape."""
        if profile not in SEARCH_PROFILES:
            raise ValueError(f"unknown profile: {profile}")
        profile_limit = min(self.limit, SEARCH_PROFILES[profile]["page_size"], MAX_RESULTS)
        report = self.discover(query, limit=profile_limit)
        items = []
        for video in report.results:
            match = VIDEO_PATH.match(urlsplit(video.url).path)
            if not match:
                continue
            video_id = match.group(2)
            raw = {
                "index_discovery": {
                    "query": query,
                    "status": report.status,
                    "backends": list(video.backends),
                    "title": video.title,
                    "snippet": video.snippet,
                }
            }
            record = VideoRecord(
                source="tiktok",
                source_id=video_id,
                url=video.url,
                description=video.snippet or video.title or None,
                raw=raw,
            )
            items.append(VideoWithComments(video=record))
        meta = {"discovery": report.as_dict(), "profile": profile}
        errors = report.errors
        if report.results:
            errors += (
                "search-index results are partial: they may be stale or incomplete; "
                "video pages were not verified",
            )
        return [
            CollectionBatch(
                videos=tuple(items),
                pages_fetched=report.pages_succeeded,
                errors=errors,
                meta=meta,
            )
        ]


def build_discovery_router(
    *,
    browser: bool = True,
    index: bool = True,
    max_retries_per_adapter: int = 1,
    retry_delay_seconds: float = 2.0,
    index_backends: Sequence[str | SearchBackend] | str = DEFAULT_BACKENDS,
    index_adapter: SourceAdapter | None = None,
    browser_adapter: SourceAdapter | None = None,
    limit: int = 10,
    timeout: float = 12.0,
    **browser_options: Any,
) -> SourceAdapter:
    """Assemble the live failover route: browser search first, index second.

    ``--live`` opts callers into this route; fixture, MCP and non-live routes stay
    unchanged (D10). The browser adapter raises a typed refusal (HTTP 403/CAPTCHA)
    instead of returning an empty batch, so the router fails over to the index.
    The bounded query-expansion wrapper runs one configured seed search, then
    index-capable variants under the selected profile's term budget.
    """
    if not browser and not index:
        raise ValueError("at least one discovery source must be enabled")
    adapters: list[SourceAdapter] = []
    if browser:
        if browser_adapter is not None:
            adapters.append(browser_adapter)
        else:
            from .browser import TikTokBrowserAdapter

            adapters.append(TikTokBrowserAdapter(**browser_options))
    if index:
        adapters.append(
            index_adapter
            if index_adapter is not None
            else IndexDiscoveryAdapter(index_backends, limit=limit, timeout=timeout)
        )
    names = [adapter.name for adapter in adapters]
    if len(set(names)) != len(names):
        raise ValueError(f"discovery adapter names must be unique: {names}")
    router = DiscoveryAdapterRouter(
        adapters,
        max_retries_per_adapter=max_retries_per_adapter,
        retry_delay_seconds=retry_delay_seconds,
    )
    from .query_expansion import QueryExpansionAdapter

    return QueryExpansionAdapter(router)
