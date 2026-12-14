"""Bounded native TikTok hashtag collection through Tokscrape's browser API.

This adapter uses TikTok's challenge/detail and challenge/item_list routes. It
retains every returned video, explicitly separating exact hashtag matches from
non-exact recommendations/noise instead of silently filtering the latter.
The native route requires a visible/headful browser; run under Xvfb when no
interactive display is available. It is opt-in and never uses fixtures.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import time
import unicodedata
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .models import CollectionBatch, VideoRecord, VideoWithComments

MAX_HASHTAG_LENGTH = 100
MAX_HASHTAG_VIDEOS = 100
MAX_HASHTAG_PAGES = 5
MAX_REQUEST_RETRIES = 1
MAX_TIMEOUT_SECONDS = 60.0


class _PageBudgetReached(Exception):
    """The native page request would exceed this adapter's hard page budget."""


class HashtagCollectionUnavailable(RuntimeError):
    """The native hashtag route is unavailable or returned invalid data."""


def normalize_hashtag(value: str) -> str:
    """Validate and normalize a hashtag name without changing its spelling."""
    if not isinstance(value, str):
        raise ValueError("hashtag must be text")
    value = value.strip()
    if value.startswith("#"):
        value = value[1:]
    if not value or len(value) > MAX_HASHTAG_LENGTH or "#" in value:
        raise ValueError(f"hashtag must be 1-{MAX_HASHTAG_LENGTH} characters without spaces or extra '#'")
    if any(char.isspace() for char in value):
        raise ValueError("hashtag cannot contain whitespace")
    if any(not (unicodedata.category(char)[0] in {"L", "M", "N"} or char == "_") for char in value):
        raise ValueError("hashtag may contain letters, numbers, combining marks, and underscores only")
    return value


def _canonical_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.startswith("#"):
        value = value[1:]
    return value.casefold() if value else None


def _safe_error(exc: Exception, proxy: str | None) -> str:
    """Describe failures without logging proxy credentials, cookies, or tokens."""
    message = str(exc)
    if proxy:
        message = message.replace(proxy, "[configured proxy]")
    message = re.sub(r"(?i)(https?://)[^/@\s]+@", r"\1[redacted]@", message)
    message = re.sub(
        r"(?i)([?&](?:X-Bogus|X-Gnarly|X-Dynosaur|msToken|cookie|sessionid)=)[^&\s]+",
        r"\1[redacted]",
        message,
    )
    return f"{type(exc).__name__}: {message[:350]}"


def _display_available() -> bool:
    """Require a display for the live native route (Xvfb sets DISPLAY)."""
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _now() -> str:
    return datetime.now(UTC).isoformat()


class TikTokHashtagAdapter:
    """Collect videos for one TikTok hashtag, within strict item/page/time caps.

    ``max_videos`` and ``max_pages`` are hard per-search limits. ``timeout`` is
    an overall deadline including browser startup and all API requests.
    ``headful`` is intentionally not configurable: TikTok's native hashtag
    route has refused headless sessions in live probes. If no display is
    available, the adapter returns an explicit unavailable batch without
    attempting network access.

    Each item's raw provenance contains ``hashtag_match`` with ``exact_match``
    (video hashtag metadata matches case-insensitively) or ``recommended``.
    ``recommended`` is a transparent non-exact result from the challenge feed,
    not a claim about TikTok's ranking algorithm. Such results remain included.
    """

    name = "tiktok_hashtag"
    provenance_kind = "live"
    provenance_strategy = "native_hashtag"

    def __init__(
        self,
        *,
        proxy: str | None = None,
        chromium_path: str | Path | None = None,
        profile_dir: str | Path | None = None,
        max_videos: int = 10,
        max_pages: int = 2,
        timeout: float = 35.0,
        browser_factory: Callable[[], Any] | None = None,
        hashtag_iterator: Callable[..., AsyncIterator[Any]] | None = None,
    ) -> None:
        if (
            isinstance(max_videos, bool)
            or not isinstance(max_videos, int)
            or not 1 <= max_videos <= MAX_HASHTAG_VIDEOS
        ):
            raise ValueError(f"max_videos must be an integer from 1 to {MAX_HASHTAG_VIDEOS}")
        if (
            isinstance(max_pages, bool)
            or not isinstance(max_pages, int)
            or not 1 <= max_pages <= MAX_HASHTAG_PAGES
        ):
            raise ValueError(f"max_pages must be an integer from 1 to {MAX_HASHTAG_PAGES}")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout):
            raise ValueError(f"timeout must be a finite number from 1 to {MAX_TIMEOUT_SECONDS} seconds")
        if not 1 <= timeout <= MAX_TIMEOUT_SECONDS:
            raise ValueError(f"timeout must be from 1 to {MAX_TIMEOUT_SECONDS} seconds")
        self.proxy = proxy
        self.chromium_path = str(chromium_path) if chromium_path is not None else None
        self.profile_dir = str(profile_dir) if profile_dir is not None else None
        self.max_videos = max_videos
        self.max_pages = max_pages
        self.timeout = float(timeout)
        self._browser_factory = browser_factory
        self._hashtag_iterator = hashtag_iterator

    def search(self, query: str, profile: str = "quick") -> list[CollectionBatch]:
        """Collect exactly one validated hashtag; ``profile`` is unused by this route."""
        del profile
        tag = normalize_hashtag(query)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("TikTokHashtagAdapter.search() cannot run inside an event loop")
        return [asyncio.run(self._collect(tag))]

    def _create_browser(self):
        if self._browser_factory is not None:
            return self._browser_factory()
        try:
            from tokscrape.browser import TikTokBrowser
        except ImportError as exc:
            raise HashtagCollectionUnavailable(
                "Native hashtag collection requires optional live dependencies; "
                'install with "pip install .[live]"'
            ) from exc

        options = {
            "headless": False,
            "proxy": self.proxy,
            "user_data_dir": self.profile_dir,
            "timeout": self.timeout,
        }
        if not self.chromium_path:
            return TikTokBrowser(**options)

        executable = Path(self.chromium_path)
        if not executable.is_file():
            raise FileNotFoundError(f"Chromium executable not found: {executable}")

        # Support a host-provided Chromium (e.g. NixOS) without copying or
        # replacing Tokscrape's request signing, parsing, or pagination. Its
        # Patchright API accepts ``executable_path`` via the public launch API.
        from patchright.async_api import async_playwright
        from tokscrape.browser import proxy_settings

        class ChromiumShim:
            def __init__(self) -> None:
                self._pw = None

            async def launch_persistent_context(self, user_data_dir: str, **kwargs: Any):
                kwargs.pop("channel", None)
                kwargs["executable_path"] = str(executable)
                return await self._pw.chromium.launch_persistent_context(user_data_dir, **kwargs)

        class SystemChromiumBrowser(TikTokBrowser):
            async def _context_options(self):
                options: dict[str, Any] = {"headless": False, "no_viewport": True}
                if self.proxy:
                    options["proxy"] = proxy_settings(self.proxy)
                return options

            async def start(self) -> None:
                self._playwright = await async_playwright().start()
                try:
                    user_data_dir = self.user_data_dir
                    if user_data_dir is None:
                        import tempfile

                        self._temporary_directory = tempfile.TemporaryDirectory(prefix="tokscrape-hashtag-")
                        user_data_dir = self._temporary_directory.name
                    shim = ChromiumShim()
                    shim._pw = self._playwright
                    self._context = await shim.launch_persistent_context(
                        user_data_dir, **await self._context_options()
                    )
                    self._context.set_default_timeout(self.timeout * 1000)
                    self._page = (
                        self._context.pages[0] if self._context.pages else await self._context.new_page()
                    )
                    await self._warm_up()
                except BaseException:
                    await self.close()
                    raise

        return SystemChromiumBrowser(**options)

    async def _collect(self, tag: str) -> CollectionBatch:
        started_at = _now()
        started = time.monotonic()
        deadline = started + self.timeout
        videos: list[VideoWithComments] = []
        errors: list[str] = []
        api_calls: list[dict[str, Any]] = []
        pages_fetched = 0
        pagination_budget_reached = False
        video_limit_reached = False
        search_pages_attempted = 0
        challenge: dict[str, Any] = {}
        captcha_on_warmup: bool | None = None
        browser = None
        status = "unavailable"

        def remaining() -> float:
            return max(0.001, deadline - time.monotonic())

        async def bounded(awaitable):
            return await asyncio.wait_for(awaitable, timeout=remaining())

        try:
            if not _display_available():
                raise HashtagCollectionUnavailable(
                    "headful_required: no DISPLAY/WAYLAND display is available; run under Xvfb "
                    "(for example xvfb-run)"
                )
            if self._hashtag_iterator is None and self._browser_factory is not None:
                raise HashtagCollectionUnavailable(
                    "test browser factory requires an injected hashtag iterator"
                )
            if self._hashtag_iterator is None:
                try:
                    from tokscrape.hashtag import iter_hashtag_videos
                except ImportError as exc:
                    raise HashtagCollectionUnavailable(
                        "Native hashtag collection requires optional live dependencies; "
                        'install with "pip install .[live]"'
                    ) from exc
                iterator = iter_hashtag_videos
            else:
                iterator = self._hashtag_iterator

            browser = self._create_browser()
            await bounded(browser.start())
            if callable(getattr(browser, "is_showing_captcha", None)):
                captcha_on_warmup = await bounded(browser.is_showing_captcha())
            original_request_json = browser.request_json

            async def traced_request_json(url, params, from_page="video", retries=2):
                nonlocal pages_fetched, search_pages_attempted, pagination_budget_reached, challenge
                path = urlsplit(url).path
                is_detail = path.endswith("/api/challenge/detail/")
                is_item_list = path.endswith("/api/challenge/item_list/")
                if not (is_detail or is_item_list):
                    raise HashtagCollectionUnavailable(
                        "unexpected API endpoint requested by hashtag iterator"
                    )
                if is_item_list:
                    search_pages_attempted += 1
                trace: dict[str, Any] = {
                    "endpoint": "challenge_detail" if is_detail else "challenge_item_list",
                    "path": path,
                    "request_cursor": params.get("cursor"),
                    "request_count": params.get("count"),
                    "seconds": None,
                }
                if is_detail:
                    trace["requested_name"] = tag
                if is_item_list and search_pages_attempted > self.max_pages:
                    pagination_budget_reached = True
                    trace["status"] = "budget_exhausted"
                    trace["error"] = (
                        f"hashtag item-list page budget reached before cursor {params.get('cursor')}"
                    )
                    api_calls.append(trace)
                    raise _PageBudgetReached("hashtag item-list page budget reached")
                request_started = time.monotonic()
                try:
                    data = await bounded(
                        original_request_json(
                            url,
                            params,
                            from_page=from_page,
                            retries=min(int(retries), MAX_REQUEST_RETRIES),
                        )
                    )
                    if not isinstance(data, dict):
                        raise HashtagCollectionUnavailable("TikTok returned a non-object hashtag response")
                    api_status = data.get("statusCode", data.get("status_code", 0))
                    if api_status not in (None, 0, "0"):
                        raise HashtagCollectionUnavailable(f"TikTok hashtag API status={api_status}")
                    if is_detail:
                        info = data.get("challengeInfo")
                        actual = info.get("challenge") if isinstance(info, dict) else None
                        if not isinstance(actual, dict) or not actual.get("id"):
                            raise HashtagCollectionUnavailable(
                                "TikTok hashtag detail response is missing challenge metadata"
                            )
                        actual_name = actual.get("title")
                        if actual_name and _canonical_name(actual_name) != _canonical_name(tag):
                            raise HashtagCollectionUnavailable(
                                "TikTok hashtag detail challenge name does not match the requested hashtag"
                            )
                        challenge = {
                            "id": str(actual["id"]),
                            "name": str(actual_name) if actual_name else None,
                        }
                        stats = info.get("stats") if isinstance(info, dict) else None
                        if isinstance(stats, dict):
                            challenge["video_count"] = stats.get("videoCount")
                            challenge["view_count"] = stats.get("viewCount")
                        trace["challenge_id"] = challenge["id"]
                    else:
                        items = data.get("itemList")
                        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                            raise HashtagCollectionUnavailable(
                                "TikTok hashtag item-list response is missing a valid itemList"
                            )
                        if "hasMore" not in data:
                            raise HashtagCollectionUnavailable(
                                "TikTok hashtag item-list response is missing hasMore"
                            )
                        has_more = bool(data.get("hasMore"))
                        cursor_out = data.get("cursor")
                        pages_fetched += 1
                        trace.update(
                            {
                                "item_count": len(items),
                                "next_cursor": cursor_out,
                                "has_more": has_more,
                            }
                        )
                        if search_pages_attempted >= self.max_pages and has_more:
                            pagination_budget_reached = True
                    trace["status"] = "ok"
                    trace["seconds"] = round(time.monotonic() - request_started, 3)
                    api_calls.append(trace)
                    return data
                except Exception as exc:
                    trace["status"] = "error"
                    trace["error"] = _safe_error(exc, self.proxy)
                    trace["seconds"] = round(time.monotonic() - request_started, 3)
                    api_calls.append(trace)
                    raise

            browser.request_json = traced_request_json
            try:
                async for video in iterator(browser, tag, limit=self.max_videos):
                    raw_hashtags = list(getattr(video, "hashtags", None) or [])
                    canonical_requested = _canonical_name(tag)
                    exact_matches = [
                        str(name) for name in raw_hashtags if _canonical_name(name) == canonical_requested
                    ]
                    is_exact = bool(exact_matches)
                    hashtag_match = {
                        "requested": tag,
                        "requested_canonical": canonical_requested,
                        "match_type": "exact_match" if is_exact else "recommended",
                        "exact_match": is_exact,
                        "matched_hashtags": exact_matches,
                        "video_hashtags": [str(name) for name in raw_hashtags],
                        "method": "native_challenge_item_list_plus_video_hashtag_metadata",
                        "challenge_id": challenge.get("id"),
                        "challenge_name": challenge.get("name"),
                    }
                    raw_video = dict(getattr(video, "raw", {}) or {})
                    normalized_raw = {
                        "collector": {
                            "library": "tokscrape",
                            "version": "0.5.1",
                            "route": "native_hashtag",
                            "browser_mode": "headful",
                        },
                        "hashtag_match": hashtag_match,
                        "video": raw_video,
                    }
                    videos.append(
                        VideoWithComments(
                            video=VideoRecord(
                                source="tiktok",
                                source_id=str(video.id),
                                url=str(video.url),
                                author=getattr(video, "author_username", None),
                                description=getattr(video, "description", None),
                                published_at=(
                                    video.created_at.isoformat()
                                    if getattr(video, "created_at", None) is not None
                                    else None
                                ),
                                raw=normalized_raw,
                            )
                        )
                    )
            except _PageBudgetReached:
                pagination_budget_reached = True
                errors.append(f"hashtag collection reached its {self.max_pages}-page budget")

            last_item_page = next(
                (
                    call
                    for call in reversed(api_calls)
                    if call.get("endpoint") == "challenge_item_list" and call.get("status") == "ok"
                ),
                None,
            )
            video_limit_reached = bool(
                len(videos) >= self.max_videos
                and last_item_page
                and (
                    int(last_item_page.get("item_count", 0)) > self.max_videos
                    or bool(last_item_page.get("has_more"))
                )
            )
            pagination_budget_reached = pagination_budget_reached or video_limit_reached
            if pagination_budget_reached and not errors:
                errors.append("hashtag collection was truncated by a configured video/page budget")
            if errors:
                status = "partial" if pages_fetched else "unavailable"
            elif videos:
                status = "ok"
            else:
                status = "empty"
        except Exception as exc:  # noqa: BLE001 - all collection failures are surfaced in the batch
            errors.append(_safe_error(exc, self.proxy))
            status = "partial" if videos and pages_fetched else "unavailable"
        finally:
            if browser is not None:
                try:
                    await browser.close()
                except Exception as exc:  # noqa: BLE001 - close errors are retained
                    errors.append(f"browser_close: {_safe_error(exc, self.proxy)}")
                    status = "partial" if pages_fetched else "unavailable"

        exact_count = sum(bool(item.video.raw.get("hashtag_match", {}).get("exact_match")) for item in videos)
        recommended_count = len(videos) - exact_count
        finished_at = _now()
        return CollectionBatch(
            videos=tuple(videos),
            pages_fetched=pages_fetched,
            errors=tuple(errors),
            meta={
                "collector": "tokscrape-native-hashtag",
                "tokscrape_version": "0.5.1",
                "route": "challenge/detail + challenge/item_list",
                "status": status,
                "requested_hashtag": tag,
                "challenge": challenge,
                "browser_mode": "headful",
                "display_available": _display_available(),
                "proxy": _safe_proxy_address(self.proxy),
                "limits": {
                    "max_videos": self.max_videos,
                    "max_pages": self.max_pages,
                    "timeout_seconds": self.timeout,
                    "request_retries": MAX_REQUEST_RETRIES,
                    "replies_collected": False,
                    "comments_collected": False,
                },
                "search_pages_attempted": search_pages_attempted,
                "search_pages_fetched": pages_fetched,
                "pagination_budget_reached": pagination_budget_reached,
                "video_limit_reached": video_limit_reached,
                "exact_match_count": exact_count,
                "recommended_count": recommended_count,
                "match_label_note": (
                    "exact_match requires requested hashtag in returned video hashtag metadata; "
                    "recommended means returned by the challenge feed without that exact metadata match. "
                    "Non-exact results are retained; they are not asserted to be formal "
                    "TikTok recommendations."
                ),
                "captcha_on_warmup": captcha_on_warmup,
                "api_calls": api_calls,
                "started_at": started_at,
                "finished_at": finished_at,
                "elapsed_seconds": round(time.monotonic() - started, 3),
            },
        )


def _safe_proxy_address(proxy: str | None) -> str | None:
    if not proxy:
        return None
    try:
        parsed = urlsplit(proxy)
        if not parsed.scheme or not parsed.hostname:
            return "configured"
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{parsed.hostname}{port}"
    except ValueError:
        return "configured"
