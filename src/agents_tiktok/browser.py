"""Bounded live TikTok search/comments adapter backed by Tokscrape's browser API.

Tokscrape and its browser dependencies are optional, so fixture-only installs
remain fully offline. This module imports them only when a live search runs.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .models import CollectionBatch, CommentRecord, VideoRecord, VideoWithComments
from .scale import ScaleCollectionAdapter, ScalePageSource
from .sources import SEARCH_PROFILES

TOKSCRAPE_VERSION = "0.5.1"


class _SearchPageBudgetReached(Exception):
    """Internal stop signal: the configured search-page budget was reached."""


class TikTokSearchBlocked(RuntimeError):
    """The live browser search was served an error page, not a result list.

    TikTok answered with an HTTP status of 400 or above (or a status-less
    challenge/CAPTCHA page) using this proxy. Live evidence: the same host
    returned ``robot`` 3 videos/9 comments but ``AI router`` two times
    ``status 403``. That is a refusal, not an empty search, so it is raised
    instead of being returned as a zero-result batch: the router fails over
    and the run records the reason. It is a ``RuntimeError`` (not an
    ``OSError``) so it is never mistaken for a transient network error.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None,
        pages_observed: Callable[[], int],
        captcha: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.captcha = captcha
        # Read lazily so the count includes pages of the failing attempt.
        self.pages_observed = pages_observed


def _safe_error(exc: Exception, proxy: str | None) -> str:
    """Keep useful failure context without leaking proxy credentials or tokens."""
    text = str(exc)
    if proxy:
        text = text.replace(proxy, "[configured proxy]")
    text = re.sub(r"(?i)(https?://)[^/@\s]+@", r"\1[redacted]@", text)
    text = re.sub(
        r"(?i)([?&](?:X-Bogus|X-Gnarly|X-Dynosaur|msToken|cookie)=)[^&\s]+",
        r"\1[redacted]",
        text,
    )
    return f"{type(exc).__name__}: {text[:400]}"


def _safe_proxy_address(proxy: str | None) -> str | None:
    if not proxy:
        return None
    try:
        parsed = urlsplit(proxy)
        host = parsed.hostname
        if not parsed.scheme or not host:
            return "configured"
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{host}{port}"
    except ValueError:
        return "configured"


def _status_from_exception(exc: Exception) -> int | None:
    """Extract an HTTP refusal code from common transport/library messages."""
    match = re.search(r"(?i)\b(?:HTTP|status(?:_code)?)\s*[:=]?\s*(\d{3})\b", str(exc))
    if match is None:
        return None
    status = int(match.group(1))
    return status if 400 <= status <= 599 else None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


class _TokscrapeScalePageSource(ScalePageSource):
    """Tokscrape 0.5.1 page transport; one browser is reused for this run."""

    def __init__(self, browser_factory: Callable[[], Any]) -> None:
        self._browser_factory = browser_factory
        self._browser: Any | None = None

    async def _get_browser(self) -> Any:
        if self._browser is None:
            self._browser = self._browser_factory()
            await self._browser.start()
            if await self._browser.is_showing_captcha():
                raise RuntimeError("TikTok is showing a CAPTCHA; scale collection stopped")
        return self._browser

    async def search_page(
        self, query: str, cursor: int, search_id: str | None, count: int
    ) -> dict[str, Any]:
        from tokscrape.constants import SEARCH_VIDEOS_API_URL

        params: dict[str, Any] = {"keyword": query, "offset": cursor, "cursor": cursor, "count": count}
        if search_id:
            params["search_id"] = search_id
        return await (await self._get_browser()).request_json(
            SEARCH_VIDEOS_API_URL, params, from_page="search", retries=0
        )

    async def comment_page(self, video_id: str, cursor: int, count: int) -> dict[str, Any]:
        from tokscrape.constants import COMMENTS_API_URL

        return await (await self._get_browser()).request_json(
            COMMENTS_API_URL,
            {"aweme_id": video_id, "count": count, "cursor": cursor},
            from_page="video",
            retries=0,
        )

    async def close(self) -> None:
        if self._browser is not None:
            await self._browser.close()
            self._browser = None


class TikTokBrowserAdapter:
    """Collect public search results and bounded top-level comments via Tokscrape.

    ``search`` implements the synchronous ``SourceAdapter`` contract used by
    jobs.py. It starts an isolated headless browser for each invocation. A
    dedicated anonymous profile persists by default so TikTok's browser cookies
    and device state survive between jobs; configure it with ``TIKTOK_PROFILE_DIR``
    or pass ``profile_dir``. Never point it at a signed-in browser profile.
    """

    name = "tiktok"

    def __init__(
        self,
        *,
        proxy: str | None = None,
        chromium_path: str | None = None,
        profile_dir: str | Path | None = None,
        timeout: float = 35,
        max_videos: int | None = None,
        max_comments_per_video: int | None = None,
    ) -> None:
        if max_videos is not None and max_videos < 1:
            raise ValueError("max_videos must be at least 1")
        if max_comments_per_video is not None and max_comments_per_video < 0:
            raise ValueError("max_comments_per_video must be zero or greater")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.proxy = proxy
        self.chromium_path = chromium_path or os.environ.get("TIKTOK_CHROMIUM_PATH")
        default_profile = Path.home() / ".cache" / "agents-tiktok" / "browser-profile"
        self.profile_dir = str(profile_dir or os.environ.get("TIKTOK_PROFILE_DIR") or default_profile)
        self.timeout = timeout
        self.max_videos = max_videos
        self.max_comments_per_video = max_comments_per_video

    def search(self, query: str, profile: str) -> list[CollectionBatch]:
        """Collect one bounded result batch; refusals are typed failures, never empty success."""
        if profile not in SEARCH_PROFILES:
            raise ValueError(f"unknown profile: {profile}")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("TikTokBrowserAdapter.search() cannot run inside an event loop")
        return [asyncio.run(self._search(query, profile))]

    def iter_batches(
        self,
        query: str,
        profile: str,
        *,
        checkpoint: dict[str, Any] | None = None,
        progress_callback: Callable[
            [dict[str, Any], dict[str, Any], dict[str, int | float]], None
        ] | None = None,
    ):
        """Use page checkpoints for the large profile; preserve legacy small runs."""
        if profile != "very_deep":
            yield from self.search(query, profile)
            return
        scale = ScaleCollectionAdapter(
            lambda: _TokscrapeScalePageSource(self._create_browser),
            min_request_interval=1.0,
            max_retries=2,
            retry_base_seconds=1.0,
            video_cap=self.max_videos,
            comment_cap_per_video=self.max_comments_per_video,
        )
        yield from scale.iter_batches(
            query,
            profile,
            checkpoint=checkpoint,
            progress_callback=progress_callback,
        )

    def _create_browser(self):
        try:
            from tokscrape.browser import TikTokBrowser
        except ImportError as exc:
            raise RuntimeError(
                'Live collection requires the optional dependency: install with "pip install .[live]"'
            ) from exc

        options = {
            "headless": True,
            "proxy": self.proxy,
            "user_data_dir": self.profile_dir,
            "timeout": self.timeout,
        }
        if not self.chromium_path:
            return TikTokBrowser(**options)

        executable = Path(self.chromium_path)
        if not executable.is_file():
            raise FileNotFoundError(f"Chromium executable not found: {executable}")

        # Tokscrape's default selects Patchright's downloaded Chromium. Permit a
        # host-provided browser (e.g. NixOS system Chromium) without vendoring or
        # copying any of Tokscrape's implementation.
        from tokscrape.browser import chromium_user_agent, proxy_settings

        class SystemChromiumBrowser(TikTokBrowser):
            async def _context_options(self):
                context = {
                    "headless": self.headless,
                    "executable_path": str(executable),
                    "ignore_https_errors": True,
                    "args": ["--no-sandbox"],
                }
                if self.proxy:
                    context["proxy"] = proxy_settings(self.proxy)
                if self.headless:
                    context["user_agent"] = await chromium_user_agent(str(executable))
                    context["viewport"] = {"width": 1920, "height": 993}
                    context["screen"] = {"width": 1920, "height": 1080}
                return context

        return SystemChromiumBrowser(**options)

    async def _search(self, query: str, profile: str) -> CollectionBatch:
        try:
            from tokscrape.comments import iter_comments
            from tokscrape.search import VIDEOS_PER_REQUEST, iter_search_videos
        except ImportError as exc:
            raise RuntimeError(
                'Live collection requires the optional dependency: install with "pip install .[live]"'
            ) from exc

        cfg = SEARCH_PROFILES[profile]
        profile_video_cap = min(cfg["page_size"], VIDEOS_PER_REQUEST) * cfg["max_pages"]
        max_videos = min(
            profile_video_cap,
            self.max_videos if self.max_videos is not None else math.inf,
        )
        max_comments = min(
            cfg["max_comments_per_video"],
            self.max_comments_per_video if self.max_comments_per_video is not None else math.inf,
        )
        # Tokscrape's browser search API requests VIDEOS_PER_REQUEST items per page.
        # Enforce both its page budget and this project's profile item budget.
        search_page_cap = min(
            cfg["max_pages"],
            max(1, math.ceil(max_videos / VIDEOS_PER_REQUEST)),
        )
        videos: list[VideoWithComments] = []
        errors: list[str] = []
        api_calls: list[dict[str, Any]] = []
        search_pages_attempted = 0
        search_pages_fetched = 0
        pagination_budget_reached = False
        comments_limit_reached_video_ids: list[str] = []
        captcha_on_warmup: bool | None = None
        common_param_names: list[str] = []
        started_at = datetime.now(UTC).isoformat()
        started = time.monotonic()
        browser = None

        try:
            browser = self._create_browser()
            await browser.start()
            captcha_on_warmup = await browser.is_showing_captcha()
            common_param_names = sorted(browser.common_params.keys())
            original_request_json = browser.request_json

            async def traced_request_json(url, params, from_page="video", retries=2):
                nonlocal search_pages_attempted, search_pages_fetched, pagination_budget_reached
                path = urlsplit(url).path
                is_search = "/api/search/" in path
                if is_search:
                    if search_pages_attempted >= search_page_cap:
                        pagination_budget_reached = True
                        raise _SearchPageBudgetReached
                    search_pages_attempted += 1
                record: dict[str, Any] = {
                    "path": path,
                    "from_page": from_page,
                    "request_cursor": params.get("cursor", params.get("offset")),
                    "request_count": params.get("count"),
                }
                request_started = time.monotonic()
                captcha_flag = bool(captcha_on_warmup)
                try:
                    data = await original_request_json(url, params, from_page=from_page, retries=retries)
                    if data.get("status_code") not in (None, 0, "0"):
                        raise RuntimeError(f"TikTok API status_code={data.get('status_code')}")
                    status = data.get("statusCode", data.get("http_status"))
                    http_status = status if isinstance(status, int) and not isinstance(status, bool) else None
                    if is_search and http_status is not None and http_status >= 400:
                        raise TikTokSearchBlocked(
                            f"TikTok search HTTP {http_status}",
                            status=http_status,
                            captcha=captcha_flag,
                            pages_observed=lambda: search_pages_fetched,
                        )
                    if is_search and "data" not in data:
                        if http_status is not None and http_status >= 400:
                            reason = f"TikTok search HTTP {http_status}"
                        elif captcha_flag:
                            reason = "TikTok search returned a CAPTCHA/challenge page"
                        else:
                            reason = "TikTok search JSON is missing the data list"
                        raise TikTokSearchBlocked(
                            reason,
                            status=http_status,
                            captcha=captcha_flag,
                            pages_observed=lambda: search_pages_fetched,
                        )
                    if "/api/comment/" in path and "comments" not in data:
                        raise RuntimeError("TikTok comments JSON is missing the comments list")
                    item_key = "comments" if "/api/comment/" in path else "data"
                    result_items = data.get(item_key) or data.get("item_list") or []
                    record.update(
                        {
                            "status": "json",
                            "item_count": len(result_items),
                            "next_cursor": data.get("cursor"),
                            "has_more": bool(data.get("has_more")),
                            "api_status_code": data.get("status_code"),
                        }
                    )
                    if is_search:
                        search_pages_fetched += 1
                        if search_pages_fetched >= search_page_cap and data.get("has_more"):
                            pagination_budget_reached = True
                    return data
                except _SearchPageBudgetReached:
                    raise
                except TikTokSearchBlocked as exc:
                    record.update({"status": "blocked", "error": _safe_error(exc, self.proxy)})
                    raise
                except Exception as exc:
                    status = _status_from_exception(exc) if is_search else None
                    if status is not None:
                        blocked = TikTokSearchBlocked(
                            f"TikTok search HTTP {status}",
                            status=status,
                            captcha=captcha_flag,
                            pages_observed=lambda: search_pages_fetched,
                        )
                        record.update({"status": "blocked", "error": _safe_error(blocked, self.proxy)})
                        raise blocked from None
                    record.update({"status": "error", "error": _safe_error(exc, self.proxy)})
                    raise
                finally:
                    record["seconds"] = round(time.monotonic() - request_started, 3)
                    api_calls.append(record)

            browser.request_json = traced_request_json
            try:
                async for video in iter_search_videos(browser, query, limit=max_videos):
                    if len(videos) >= max_videos:
                        break
                    comment_records: list[CommentRecord] = []
                    comment_raw: list[dict[str, Any]] = []
                    comment_error: str | None = None
                    comments_limit_reached = False
                    if max_comments > 0:
                        try:
                            async for comment in iter_comments(browser, str(video.id), with_replies=False):
                                raw_comment = comment.model_dump(mode="json")
                                comment_raw.append(raw_comment)
                                comment_records.append(
                                    CommentRecord(
                                        source_id=str(comment.id),
                                        text=str(comment.text or ""),
                                        author=comment.author_username,
                                        parent_source_id=(
                                            str(comment.parent_id) if comment.parent_id else None
                                        ),
                                        like_count=comment.like_count,
                                        published_at=_iso(comment.created_at),
                                        raw=raw_comment,
                                    )
                                )
                                if len(comment_records) >= max_comments:
                                    comments_limit_reached = True
                                    break
                        except Exception as exc:
                            comment_error = _safe_error(exc, self.proxy)
                            errors.append(f"comments for video {video.id}: {comment_error}")

                    if comments_limit_reached:
                        comments_limit_reached_video_ids.append(str(video.id))
                    raw_video = dict(video.raw) if isinstance(video.raw, dict) else {}
                    normalized_raw = {
                        "collector": {
                            "library": "tokscrape",
                            "version": TOKSCRAPE_VERSION,
                            "comments_error": comment_error,
                            "comments_limit_reached": comments_limit_reached,
                        },
                        "video": raw_video,
                        "comments": comment_raw,
                    }
                    videos.append(
                        VideoWithComments(
                            video=VideoRecord(
                                source="tiktok",
                                source_id=str(video.id),
                                url=str(video.url),
                                author=video.author_username,
                                description=video.description,
                                published_at=_iso(video.created_at),
                                raw=normalized_raw,
                            ),
                            comments=tuple(comment_records),
                        )
                    )
            except _SearchPageBudgetReached:
                # Normal bounded stop, not an API failure. The last successful
                # page's has_more value is retained in api_calls/meta.
                pagination_budget_reached = True
            except TikTokSearchBlocked:
                # A refusal is never recorded as a partial batch: a run of
                # partial batches with no videos would be a silent zero-result.
                raise
            except Exception as exc:
                errors.append(f"search: {_safe_error(exc, self.proxy)}")
        except TikTokSearchBlocked:
            raise
        except Exception as exc:
            errors.append(f"browser_start_or_setup: {_safe_error(exc, self.proxy)}")
        finally:
            if browser is not None:
                try:
                    await browser.close()
                except Exception as exc:
                    errors.append(f"browser_close: {_safe_error(exc, self.proxy)}")

        finished_at = datetime.now(UTC).isoformat()
        return CollectionBatch(
            videos=tuple(videos),
            pages_fetched=search_pages_fetched,
            errors=tuple(errors),
            meta={
                "collector": "tokscrape-browser",
                "tokscrape_version": TOKSCRAPE_VERSION,
                "browser_mode": "headless, unauthenticated public read",
                "proxy": _safe_proxy_address(self.proxy),
                "limits": {
                    "profile": profile,
                    "max_search_pages": search_page_cap,
                    "max_videos": max_videos,
                    "max_comments_per_video": max_comments,
                    "comments_disabled": max_comments == 0,
                    "replies_collected": False,
                },
                "search_pages_attempted": search_pages_attempted,
                "search_pages_fetched": search_pages_fetched,
                "pagination_budget_reached": pagination_budget_reached,
                "comments_limit_reached_video_ids": comments_limit_reached_video_ids,
                "captcha_on_warmup": captcha_on_warmup,
                "common_param_names": common_param_names,
                "started_at": started_at,
                "finished_at": finished_at,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "api_calls": api_calls,
            },
        )
