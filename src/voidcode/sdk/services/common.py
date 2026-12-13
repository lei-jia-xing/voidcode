"""Shared constants and generic service errors."""

from __future__ import annotations

from typing import Final, Literal

from ..json_values import SHA256_PATTERN, SQLITE_INT_MAX, is_sha256

__all__ = [
    "MAX_NOTICE_MESSAGE_CHARS",
    "MAX_NOTICE_URI_CHARS",
    "NoticeLevel",
    "SHA256_PATTERN",
    "SQLITE_INT_MAX",
    "VALID_NOTICE_LEVELS",
    "is_sha256",
]

#: Semantic tone for plugin notices surfaced in clients.
type NoticeLevel = Literal["info", "success", "warning", "error"]
VALID_NOTICE_LEVELS: Final[frozenset[str]] = frozenset({"info", "success", "warning", "error"})
MAX_NOTICE_MESSAGE_CHARS: Final[int] = 2048
MAX_NOTICE_URI_CHARS: Final[int] = 512

#: Cache-placement tier for prompt system context and neutral provider messages.
type ContributionCacheScope = Literal["static", "dynamic"]

#: The canonical reasoning ladder. ``off`` is a request state, not a ladder member.
type ProviderEffortLevel = Literal["minimal", "low", "medium", "high", "xhigh", "max"]
#: ``none`` is accepted at ingress as an alias for ``off``; an integer is a token budget.
type ProviderReasoningEffort = ProviderEffortLevel | Literal["off", "none"] | int

_REASONING_EFFORT_NAMES: dict[str, ProviderReasoningEffort] = {
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
    "off": "off",
    "none": "none",
}


def validate_reasoning_effort(value: object, *, field_name: str = "reasoning_effort") -> ProviderReasoningEffort:
    """Validate and narrow a raw reasoning effort level or non-negative integer budget."""
    if type(value) is int:
        if value < 0:
            raise ValueError(f"{field_name} budget must be >= 0")
        return value
    if isinstance(value, str) and value in _REASONING_EFFORT_NAMES:
        return _REASONING_EFFORT_NAMES[value]
    raise ValueError(f"unsupported {field_name}: {value!r}")


#: Rendered-text budget for one history page. Defined here because the SDK
#: service default and core's renderer must agree, and the SDK cannot import core.
PAGE_BYTES: Final[int] = 40 * 1024


class StateConflict(RuntimeError):
    """One owner-state optimistic-concurrency check lost; the transaction committed nothing.

    Raised both when a callback stages with a stale version and when the commit's row
    version no longer matches. A caller that can re-read and re-apply a pure state
    mutation may retry; a caller must never treat it as a completed write.
    """


class ChildSpawnIncomplete(RuntimeError):
    """The child reservation is durable, but the spawn call could not finish starting it.

    The named child session exists and must not be forgotten by the caller. It is either
    already recoverable by startup driver recovery or will be published as a visible failed
    child; a caller records the mapping and reports the failure instead of treating the spawn
    as nonexistent.
    """

    def __init__(self, child_id: str) -> None:
        super().__init__(f"child reservation {child_id!r} was created but its spawn did not complete")
        self.child_id = child_id


class ChildWaitCycleError(RuntimeError):
    """Raised when ``wait_children`` would block on a dependency cycle with an awaited child."""

    def __init__(self, message: str, *, cycle: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.cycle: tuple[str, ...] = tuple(cycle)


class QueryUnavailable(ValueError):
    """No admitted plugin in this runtime generation answers the named query."""


class QueryContractError(ValueError):
    """Raised when a query answer violates its expected contract schema."""
