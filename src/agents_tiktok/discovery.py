"""Bounded failover across injected video-discovery adapters.

This module orchestrates providers; it does not implement or claim a live
TikTok discovery endpoint. Adapters must return observed batches and surface
invalid/empty transport responses as errors rather than disguising them as a
valid zero-result search.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Sequence
from typing import Any

from .models import CollectionBatch, VideoWithComments
from .sources import SourceAdapter

MAX_ADAPTERS = 8
MAX_RETRIES_PER_ADAPTER = 5
DEFAULT_RETRIES_PER_ADAPTER = 1
DEFAULT_RETRY_DELAY_SECONDS = 0.25


class DiscoveryAdapterError(RuntimeError):
    """A provider returned an unusable or explicitly failed search response."""


class DiscoveryError(RuntimeError):
    """All configured discovery adapters failed within their attempt budgets."""

    def __init__(
        self,
        attempts: Sequence[dict[str, Any]],
        *,
        pages_fetched: int,
        max_retries_per_adapter: int,
    ) -> None:
        self.attempts = tuple(dict(attempt) for attempt in attempts)
        self.pages_fetched = pages_fetched
        self.max_retries_per_adapter = max_retries_per_adapter
        details = "; ".join(
            f"{item['adapter']} attempt {item['attempt']}: {item['error']}" for item in self.attempts[:10]
        )
        remaining = len(self.attempts) - 10
        if remaining > 0:
            details += f"; {remaining} more attempts recorded"
        super().__init__(_bounded(f"all discovery adapters failed ({details})", limit=4000))

    def as_dict(self) -> dict[str, Any]:
        return {
            "attempts": [dict(attempt) for attempt in self.attempts],
            "max_retries_per_adapter": self.max_retries_per_adapter,
            "pages_fetched": self.pages_fetched,
        }


class DiscoveryAdapterRouter:
    """Try discovery adapters in order, retrying each only within a fixed cap.

    A valid response containing no videos is a successful zero-result search
    and does not trigger a fallback. It must include at least one fetched page
    so an unobserved/empty adapter response cannot masquerade as zero results.
    A response with some videos and page errors is returned as partial data;
    it is not replaced by a later provider. Failures with no usable videos
    trigger bounded retries and then the next adapter.

    ``retryable_exceptions`` defaults to common transient network exceptions.
    Other exceptions are reported and fall through immediately. Each returned
    batch's first ``meta`` entry receives a ``discovery_router`` trace. Pages
    reported by failed providers are included in run coverage accounting.
    """

    name = "discovery-router"

    def __init__(
        self,
        adapters: Sequence[SourceAdapter],
        *,
        max_retries_per_adapter: int = DEFAULT_RETRIES_PER_ADAPTER,
        retry_delay_seconds: float = DEFAULT_RETRY_DELAY_SECONDS,
        retryable_exceptions: tuple[type[Exception], ...] = (TimeoutError, ConnectionError, OSError),
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not adapters:
            raise ValueError("at least one discovery adapter is required")
        if len(adapters) > MAX_ADAPTERS:
            raise ValueError(f"at most {MAX_ADAPTERS} discovery adapters may be configured")
        if not isinstance(max_retries_per_adapter, int) or isinstance(max_retries_per_adapter, bool):
            raise ValueError("max_retries_per_adapter must be an integer")
        if not 0 <= max_retries_per_adapter <= MAX_RETRIES_PER_ADAPTER:
            raise ValueError(f"max_retries_per_adapter must be between 0 and {MAX_RETRIES_PER_ADAPTER}")
        if (
            not isinstance(retry_delay_seconds, (int, float))
            or isinstance(retry_delay_seconds, bool)
            or not math.isfinite(retry_delay_seconds)
            or retry_delay_seconds < 0
        ):
            raise ValueError("retry_delay_seconds must be finite and cannot be negative")
        if (
            not isinstance(retryable_exceptions, tuple)
            or not retryable_exceptions
            or not all(
                isinstance(exc_type, type) and issubclass(exc_type, Exception)
                for exc_type in retryable_exceptions
            )
        ):
            raise ValueError("retryable_exceptions must contain Exception types")
        if any(not callable(getattr(adapter, "search", None)) for adapter in adapters):
            raise ValueError("each discovery adapter must provide a search(query, profile) method")
        names = [getattr(adapter, "name", None) for adapter in adapters]
        if any(not isinstance(name, str) or not name.strip() for name in names):
            raise ValueError("each discovery adapter must have a non-empty name")
        if len(set(names)) != len(names):
            raise ValueError("discovery adapter names must be unique")

        self.adapters = tuple(adapters)
        self.max_retries_per_adapter = max_retries_per_adapter
        self.retry_delay_seconds = retry_delay_seconds
        self.retryable_exceptions = retryable_exceptions
        self._sleep = sleep

    def search(self, query: str, profile: str) -> list[CollectionBatch]:
        attempts: list[dict[str, Any]] = []
        failed_pages = 0
        for adapter_index, adapter in enumerate(self.adapters):
            for attempt_number in range(1, self.max_retries_per_adapter + 2):
                try:
                    batches = adapter.search(query, profile)
                    validated = [
                        _sanitize_batch_errors(batch)
                        for batch in self._validate_batches(adapter.name, batches)
                    ]
                except Exception as exc:  # noqa: BLE001 - each failure is surfaced below
                    is_retryable = isinstance(exc, self.retryable_exceptions)
                    attempt = {
                        "adapter": adapter.name,
                        "attempt": attempt_number,
                        "status": "failed",
                        "error": _error_text(exc),
                        "retryable": is_retryable,
                        "pages_fetched": 0,
                    }
                    attempts.append(attempt)
                    if is_retryable and attempt_number <= self.max_retries_per_adapter:
                        self._pause_before_retry(attempt_number)
                        continue
                    break

                attempt_pages = sum(batch.pages_fetched for batch in validated)
                failed_pages += (
                    attempt_pages
                    if not any(batch.videos for batch in validated)
                    and any(batch.errors for batch in validated)
                    else 0
                )
                videos_found = sum(len(batch.videos) for batch in validated)
                returned_errors = [error for batch in validated for error in batch.errors]
                if not videos_found and returned_errors:
                    message = "; ".join(returned_errors[:5])
                    attempts.append(
                        {
                            "adapter": adapter.name,
                            "attempt": attempt_number,
                            "status": "failed",
                            "error": _bounded(message),
                            "errors": [_bounded(error) for error in returned_errors[:20]],
                            "errors_truncated": len(returned_errors) > 20,
                            "retryable": True,
                            "pages_fetched": attempt_pages,
                        }
                    )
                    if attempt_number <= self.max_retries_per_adapter:
                        self._pause_before_retry(attempt_number)
                        continue
                    break

                attempts.append(
                    {
                        "adapter": adapter.name,
                        "attempt": attempt_number,
                        "status": "selected",
                        "pages_fetched": attempt_pages,
                        "videos_found": videos_found,
                        "zero_results": videos_found == 0,
                    }
                )
                trace = {
                    "selected_adapter": adapter.name,
                    "fallback_used": adapter_index > 0,
                    "max_retries_per_adapter": self.max_retries_per_adapter,
                    "attempts": attempts,
                    "pages_fetched_failed_attempts": failed_pages,
                }
                if adapter_index > 0:
                    previous_failures = [
                        f"{item['adapter']} attempt {item['attempt']}: {item['error']}"
                        for item in attempts[:-1]
                    ]
                    # Make failover visible to run status and its top-level error,
                    # as well as preserving the full structured attempt trace.
                    fallback_warning = "discovery fallback used: " + "; ".join(previous_failures[:5])
                    validated[0] = _add_batch_error(validated[0], fallback_warning)
                if validated:
                    validated[0] = _add_router_meta(validated[0], trace)
                return validated

        raise DiscoveryError(
            attempts,
            pages_fetched=failed_pages,
            max_retries_per_adapter=self.max_retries_per_adapter,
        )

    def _pause_before_retry(self, attempt_number: int) -> None:
        if self.retry_delay_seconds:
            self._sleep(min(self.retry_delay_seconds * (2 ** (attempt_number - 1)), 2.0))

    @staticmethod
    def _validate_batches(adapter_name: str, batches: Any) -> list[CollectionBatch]:
        if not isinstance(batches, (list, tuple)) or not batches:
            raise DiscoveryAdapterError(
                f"{adapter_name} returned no batches; zero-result responses must report a fetched page"
            )
        normalized = list(batches)
        for index, batch in enumerate(normalized):
            if not isinstance(batch, CollectionBatch):
                raise DiscoveryAdapterError(f"{adapter_name} batch {index} is not a CollectionBatch")
            if (
                not isinstance(batch.pages_fetched, int)
                or isinstance(batch.pages_fetched, bool)
                or batch.pages_fetched < 0
            ):
                raise DiscoveryAdapterError(f"{adapter_name} batch {index} has invalid pages_fetched")
            if not isinstance(batch.errors, tuple) or not all(
                isinstance(error, str) for error in batch.errors
            ):
                raise DiscoveryAdapterError(f"{adapter_name} batch {index} has invalid errors")
            if not isinstance(batch.meta, dict):
                raise DiscoveryAdapterError(f"{adapter_name} batch {index} has invalid meta")
            if not isinstance(batch.videos, tuple) or not all(
                isinstance(video, VideoWithComments) for video in batch.videos
            ):
                raise DiscoveryAdapterError(f"{adapter_name} batch {index} has invalid videos")
        pages = sum(batch.pages_fetched for batch in normalized)
        videos = sum(len(batch.videos) for batch in normalized)
        errors = any(batch.errors for batch in normalized)
        if pages == 0 and videos:
            raise DiscoveryAdapterError(f"{adapter_name} returned videos without fetched-page evidence")
        if pages == 0 and videos == 0 and not errors:
            raise DiscoveryAdapterError(
                f"{adapter_name} returned no videos and reported zero fetched pages; result is unverified"
            )
        return normalized


def _error_text(exc: Exception) -> str:
    message = str(exc).strip() or type(exc).__name__
    return _bounded(f"{type(exc).__name__}: {_safe_message(message)}")


def _safe_message(message: str) -> str:
    message = re.sub(r"(?i)(https?://)[^/@\s]+@", r"\1[redacted]@", message)
    message = re.sub(
        r"(?i)([?&](?:[^=&#]*token|password|secret|api[_-]?key|authorization|cookie|signature|session[_-]?id)=)[^&\s]*",
        r"\1[redacted]",
        message,
    )
    return _bounded(message)


def _sanitize_batch_errors(batch: CollectionBatch) -> CollectionBatch:
    return CollectionBatch(
        videos=batch.videos,
        pages_fetched=batch.pages_fetched,
        errors=tuple(_safe_message(error) for error in batch.errors),
        meta=batch.meta,
    )


def _bounded(message: str, limit: int = 500) -> str:
    message = " ".join(message.split())
    return message if len(message) <= limit else message[: limit - 3] + "..."


def _add_batch_error(batch: CollectionBatch, error: str) -> CollectionBatch:
    return CollectionBatch(
        videos=batch.videos,
        pages_fetched=batch.pages_fetched,
        errors=batch.errors + (error,),
        meta=batch.meta,
    )


def _add_router_meta(batch: CollectionBatch, trace: dict[str, Any]) -> CollectionBatch:
    return CollectionBatch(
        videos=batch.videos,
        pages_fetched=batch.pages_fetched,
        errors=batch.errors,
        meta={**batch.meta, "discovery_router": trace},
    )
