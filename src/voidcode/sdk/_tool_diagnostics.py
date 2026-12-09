"""Bounded diagnostics and JSON projection for tool results."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final, Literal, TypeIs, get_args

from .json_values import json_wire_object

DIAGNOSTIC_DEPTH: Final[int] = 8
DIAGNOSTIC_ITEMS: Final[int] = 256


_MAX_DIAGNOSTIC_DEPTH = DIAGNOSTIC_DEPTH
_MAX_DIAGNOSTIC_ITEMS = DIAGNOSTIC_ITEMS

type ToolDiagnosticsDetails = Mapping[str, object]
#: Diagnostic kinds every bundled tool may produce. The wire-facing ``ToolDiagnostics.kind``
#: stays open because external/historical results can carry plugin-defined tokens.
type ToolDiagnosticKind = Literal[
    "ambiguous_match",
    "no_op",
    "stale_edit",
    "stale_read",
    "tool_cancelled",
    "tool_environment_error",
    "tool_execution_error",
    "tool_input_mismatch",
    "tool_input_validation",
]

_TOOL_DIAGNOSTIC_KINDS: Final[frozenset[str]] = frozenset(value for value in get_args(ToolDiagnosticKind.__value__) if isinstance(value, str))


def is_tool_diagnostic_kind(value: object) -> TypeIs[ToolDiagnosticKind]:
    """Whether a diagnostic kind token names one bundled kind."""
    return isinstance(value, str) and value in _TOOL_DIAGNOSTIC_KINDS


def _freeze_diagnostic_value(value: object, *, depth: int = 0) -> object:
    if depth > _MAX_DIAGNOSTIC_DEPTH:
        raise ValueError("diagnostics details exceed maximum nesting depth")
    if isinstance(value, str):
        return value
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("diagnostics details must contain finite JSON numbers")
        return value
    if isinstance(value, Mapping):
        if len(value) > _MAX_DIAGNOSTIC_ITEMS:
            raise ValueError("diagnostics details contain too many entries")
        return MappingProxyType({str(item_key): _freeze_diagnostic_value(item_value, depth=depth + 1) for item_key, item_value in value.items()})
    if isinstance(value, (list, tuple)):
        if len(value) > _MAX_DIAGNOSTIC_ITEMS:
            raise ValueError("diagnostics details contain too many items")
        return tuple(_freeze_diagnostic_value(item, depth=depth + 1) for item in value)
    raise ValueError(f"diagnostics details contain non-JSON value: {type(value).__name__}")


@dataclass(frozen=True, slots=True)
class ToolDiagnostics:
    """Runtime-wide diagnostic slot shared by every tool result."""

    # Open on the wire; bundled producers use :data:`ToolDiagnosticKind`.
    kind: str | None = None
    summary: str | None = None
    details: ToolDiagnosticsDetails = field(default_factory=dict)
    guidance: str | None = None

    def __post_init__(self) -> None:
        for name, value in (("kind", self.kind), ("summary", self.summary), ("guidance", self.guidance)):
            if value is not None and not isinstance(value, str):
                raise ValueError(f"diagnostics {name} must be a string or null")
        if not isinstance(self.details, Mapping):
            raise ValueError("diagnostics details must be an object")
        sanitized = _freeze_diagnostic_value(self.details)
        object.__setattr__(self, "details", sanitized)

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {}
        if self.kind is not None:
            payload["kind"] = self.kind
        if self.summary is not None:
            payload["summary"] = self.summary
        if self.details:
            payload["details"] = json_wire_object(self.details)
        if self.guidance is not None:
            payload["guidance"] = self.guidance
        return payload

    @classmethod
    def from_payload(cls, payload: object) -> ToolDiagnostics:
        if not isinstance(payload, Mapping):
            raise ValueError("diagnostics must be an object")
        allowed = {"kind", "summary", "details", "guidance"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError("diagnostics contains unknown field(s): " + ", ".join(unknown))
        details = payload.get("details", {})
        if not isinstance(details, Mapping):
            raise ValueError("diagnostics details must be an object")
        kind = payload.get("kind")
        summary = payload.get("summary")
        guidance = payload.get("guidance")
        for name, value in (("kind", kind), ("summary", summary), ("guidance", guidance)):
            if value is not None and not isinstance(value, str):
                raise ValueError(f"diagnostics {name} must be a string or null")
        assert kind is None or isinstance(kind, str)
        assert summary is None or isinstance(summary, str)
        assert guidance is None or isinstance(guidance, str)
        return cls(kind=kind, summary=summary, details=details, guidance=guidance)
