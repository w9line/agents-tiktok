"""Collection provenance: which adapter produced a run, and what that means.

A collection run's provenance is decided by the **adapter that actually ran**,
never by a caller flag and never by a default. Until now every async surface
fell back to ``source="fixture"`` unless the caller remembered to pass
``source="live"``, so a live browser/index job started from MCP was persisted as
a fixture run and reported a fixture disclaimer. This module removes that class
of error:

``CollectionAdapter``
    A factory bound to an expected kind. Each actual factory result is checked
    before its kind is used, so an adapter cannot silently contradict its
    configured provenance.

``classify_adapter`` / ``describe_adapter``
    Derive ``(kind, strategy)`` from the adapter object itself; an unknown
    adapter is kept ``unknown`` rather than defaulted to fixture.

``provenance_note``
    The caveat a surface must show. A live run never receives a fixture
    disclaimer and a fixture run never receives a live disclaimer.

Vocabulary
----------
``kind``      ``live``    - network-backed TikTok collection (browser and/or index)
              ``fixture`` - replayed local JSON, no network I/O
              ``unknown`` - an injected adapter with no declared provenance
``strategy``  ``browser`` / ``index`` / ``browser+index`` for live runs;
              ``local_json`` for fixtures; ``undeclared`` otherwise.

``unknown`` is deliberately not silently treated as either side: an unknown run
carries a caveat saying the provenance was not declared. Marking it ``fixture``
would be the very false attribution this module exists to prevent.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .sources import SourceAdapter

LIVE = "live"
FIXTURE = "fixture"
UNKNOWN = "unknown"
PROVENANCE_KINDS = frozenset({LIVE, FIXTURE, UNKNOWN})
PROVENANCE_META_KEY = "provenance"

# Persisted caveats, one per kind. They are stored in run meta so a consumer
# reading an old row never has to re-derive which disclaimer applies.
NOTES = {
    LIVE: (
        "Live provenance: the configured source adapter is declared for live collection. "
        "Results are bounded, may be partial or unavailable, and are not a completeness claim."
    ),
    FIXTURE: (
        "Fixture-backed run: records were replayed from a local JSON fixture, "
        "not from live TikTok."
    ),
    UNKNOWN: (
        "Provenance not declared for this run's adapter. Records were collected but must not be "
        "treated as live TikTok data until the adapter declares a provenance kind."
    ),
}

# Markers a consumer can assert on mechanically: a live run must contain
# LIVE_DISCLAIMER_MARKER and no fixture marker; a fixture run the reverse.
LIVE_DISCLAIMER_MARKER = "not a completeness claim"
FIXTURE_DISCLAIMER_MARKER = "not from live TikTok"
FIXTURE_NOTE = NOTES[FIXTURE]
LIVE_NOTE = NOTES[LIVE]
UNKNOWN_NOTE = NOTES[UNKNOWN]


@dataclass(frozen=True)
class AdapterProvenance:
    """What one adapter instance honestly represents."""

    kind: str
    strategy: str
    adapter_name: str

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "strategy": self.strategy, "adapter": self.adapter_name}

    @property
    def note(self) -> str:
        return provenance_note(self.kind, self.strategy)


def _browser_and_index(adapter: Any) -> tuple[bool, bool] | None:
    """Inspect a discovery router's configured adapter implementations."""
    adapters = getattr(adapter, "adapters", None)
    if not isinstance(adapters, (list, tuple)) or not adapters:
        return None
    kinds = [classify_adapter(item) for item in adapters]
    return (
        any(kind == LIVE and strategy == "browser" for kind, strategy in kinds),
        any(kind == LIVE and strategy == "index" for kind, strategy in kinds),
    )


def classify_adapter(adapter: SourceAdapter) -> tuple[str, str]:
    """Return ``(kind, strategy)`` for one adapter instance.

    Detection is by class identity where possible, so a subclass of the browser
    adapter is still ``live``. Search decorators preserve provenance from the
    route they wrap; anything unrecognised is ``unknown`` rather than being
    optimistically called live or conservatively called fixture.
    """
    wrapped = getattr(adapter, "inner_adapter", None)
    if wrapped is not None and callable(getattr(wrapped, "search", None)):
        return classify_adapter(wrapped)

    from . import browser, discovery_router
    from .sources import FixtureTransport, TikTokAdapter

    # Extension/test adapters may explicitly declare provenance. This is a
    # declaration, not verification that network collection succeeded. It must
    # be explicit; adapter names alone are not evidence of live/fixture data.
    declared = getattr(adapter, "provenance_kind", None)
    if declared in {LIVE, FIXTURE}:
        strategy = getattr(adapter, "provenance_strategy", None)
        return declared, str(strategy or getattr(adapter, "name", "declared"))

    # TikTokAdapter can be backed by arbitrary injected transports. Only the
    # concrete local JSON transport is safely a fixture; custom transports stay
    # unknown unless they declare provenance explicitly.
    if isinstance(adapter, TikTokAdapter) and isinstance(
        getattr(adapter, "_transport", None), FixtureTransport
    ):
        return FIXTURE, "local_json"
    if isinstance(adapter, browser.TikTokBrowserAdapter):
        return LIVE, "browser"
    if isinstance(adapter, discovery_router.DiscoveryAdapterRouter):
        flags = _browser_and_index(adapter)
        if flags is None:
            return LIVE, "browser+index"
        has_browser, has_index = flags
        if has_browser and has_index:
            return LIVE, "browser+index"
        if has_browser:
            return LIVE, "browser"
        if has_index:
            return LIVE, "index"
        return UNKNOWN, "undeclared"
    from .discovery import IndexDiscoveryAdapter

    if isinstance(adapter, IndexDiscoveryAdapter):
        return LIVE, "index"
    return UNKNOWN, "undeclared"


def describe_adapter(adapter: SourceAdapter) -> AdapterProvenance:
    kind, strategy = classify_adapter(adapter)
    return AdapterProvenance(
        kind=kind,
        strategy=strategy,
        adapter_name=str(getattr(adapter, "name", "unknown")),
    )


@dataclass(frozen=True)
class CollectionAdapter:
    """An adapter factory plus the provenance it is allowed to claim."""

    kind: str
    factory: Callable[[], SourceAdapter]
    description: str

    def __post_init__(self) -> None:
        if self.kind not in PROVENANCE_KINDS:
            raise ValueError(
                f"unknown provenance kind: {self.kind!r}; "
                f"expected one of {sorted(PROVENANCE_KINDS)}"
            )
        if not callable(self.factory):
            raise TypeError("CollectionAdapter.factory must be callable")

    def build(self) -> SourceAdapter:
        """Build the adapter and verify it matches its declared provenance."""
        return self.open()[0]

    def provenance(self) -> AdapterProvenance:
        return describe_adapter(self.build())

    def open(self) -> tuple[SourceAdapter, AdapterProvenance]:
        """Build once and return the adapter with its verified provenance."""
        adapter = self.factory()
        declared = describe_adapter(adapter)
        _check_matches(self.kind, declared, owner=self.description)
        return adapter, declared


def _check_matches(declared_kind: str, provenance: AdapterProvenance, *, owner: str) -> None:
    # Unknown is a valid explicit state: it never makes fixture/live claims.
    if provenance.kind == UNKNOWN and declared_kind == UNKNOWN:
        return
    if provenance.kind == UNKNOWN:
        raise ValueError(
            f"{owner}: factory produced {provenance.adapter_name!r} whose provenance cannot be classified; "
            "declare kind='unknown' or use an adapter with declared provenance"
        )
    if provenance.kind != declared_kind:
        raise ValueError(
            f"{owner}: factory declares {declared_kind!r} provenance but produced a "
            f"{provenance.kind!r} adapter ({provenance.adapter_name!r})"
        )


def fixture_adapter(path: str, *, description: str | None = None) -> CollectionAdapter:
    """Fixture adapter for a local JSON payload; no network I/O."""

    def factory() -> SourceAdapter:
        from .sources import FixtureTransport, TikTokAdapter

        return TikTokAdapter(FixtureTransport(path))

    return CollectionAdapter(kind=FIXTURE, factory=factory, description=description or f"fixture:{path}")


def live_adapter(*, description: str | None = None, **browser_options: Any) -> CollectionAdapter:
    """Live browser search with search-index fallback (the same route as ``--live``)."""

    def factory() -> SourceAdapter:
        from .discovery import build_discovery_router

        return build_discovery_router(browser=True, index=True, **browser_options)

    return CollectionAdapter(
        kind=LIVE,
        factory=factory,
        description=description or "live TikTok browser with search-index fallback",
    )


def provenance_note(kind: str, strategy: str | None = None) -> str:
    """Return a source caveat that is precise for the selected adapter route."""
    if kind == LIVE:
        if strategy == "browser+index":
            return (
                "Background execution uses the configured live browser/index fallback. "
                "Results are bounded and may be partial or unavailable; they are not a completeness claim."
            )
        if strategy == "browser":
            return (
                "Background execution uses the configured live browser adapter. "
                "Results are bounded and may be partial or unavailable; they are not a completeness claim."
            )
        if strategy == "index":
            return (
                "Background execution uses the configured live search-index adapter. "
                "Results are bounded and may be partial or unavailable; they are not a completeness claim."
            )
        return (
            f"Live provenance is declared by adapter strategy {strategy or 'unspecified'!r}; "
            "this does not verify external network collection. Results may be partial or unavailable "
            "and are not a completeness claim."
        )
    return NOTES.get(kind, UNKNOWN_NOTE)


__all__ = [
    "FIXTURE",
    "FIXTURE_DISCLAIMER_MARKER",
    "LIVE",
    "LIVE_DISCLAIMER_MARKER",
    "PROVENANCE_KINDS",
    "PROVENANCE_META_KEY",
    "UNKNOWN",
    "AdapterProvenance",
    "CollectionAdapter",
    "classify_adapter",
    "describe_adapter",
    "fixture_adapter",
    "live_adapter",
    "provenance_note",
]
