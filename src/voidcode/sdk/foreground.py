"""Foreground compositions run plugin actions across short leases.

The driver waits unleased for nested tools and stages one terminal result
for adoption without invoking the original tool again.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from pydantic import TypeAdapter

from .json_values import decode_payload, json_wire_object, own_json_object
from .suspend import ParkError, SuspendPark

if TYPE_CHECKING:
    from .invocation import ToolContext
    from .services import PluginServices, ToolAwaitResult, ToolInvocationReceipt
    from .tools import ToolResult


@dataclass(frozen=True, slots=True)
class CompositionReceipt:
    """Stable identity of one parked composition for logs and cancel correlation."""

    composition_id: str
    tool_name: str
    depth: int

    def __post_init__(self) -> None:
        if not isinstance(self.composition_id, str) or not self.composition_id:
            raise ValueError("composition receipt requires a non-empty composition_id")
        if not isinstance(self.tool_name, str) or not self.tool_name:
            raise ValueError("composition receipt requires a non-empty tool_name")
        if type(self.depth) is not int or self.depth < 0:
            raise ValueError("composition receipt depth must be a non-negative integer")

    def as_payload(self) -> dict[str, object]:
        return {
            "composition_id": self.composition_id,
            "tool_name": self.tool_name,
            "depth": self.depth,
        }


@dataclass(frozen=True, slots=True)
class CompositionDraft:
    """A plugin-owned action and an optional restriction on nested tools."""

    action: str
    payload: Mapping[str, object] = field(default_factory=dict)
    tool_allowlist: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.action, str) or not self.action:
            raise ValueError("composition draft action must be non-empty text")
        if not isinstance(self.payload, Mapping):
            raise ValueError("composition draft payload must be an object")
        object.__setattr__(self, "payload", own_json_object(self.payload))
        names = self.tool_allowlist
        if names is not None and (
            not isinstance(names, tuple) or any(not isinstance(name, str) or not name for name in names) or len(set(names)) != len(names)
        ):
            raise ValueError("composition draft tool_allowlist must hold unique non-empty tool names")

    def as_payload(self) -> dict[str, object]:
        return {
            "action": self.action,
            "payload": json_wire_object(self.payload),
            "tool_allowlist": None if self.tool_allowlist is None else list(self.tool_allowlist),
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> CompositionDraft:
        return decode_payload(_COMPOSITION_DRAFT_ADAPTER, payload, "composition draft")


_COMPOSITION_DRAFT_ADAPTER: TypeAdapter[CompositionDraft] = TypeAdapter(CompositionDraft)


@runtime_checkable
class ForegroundContext(Protocol):
    """Driver handle for one claimed foreground composition. Mirrors BackgroundContext;
    the driver thread holds this, never a lease, across waits."""

    @property
    def composition_id(self) -> str: ...

    @property
    def session_id(self) -> str: ...

    @property
    def owner(self) -> str: ...

    @property
    def draft(self) -> CompositionDraft: ...

    @property
    def abort_signal(self) -> threading.Event:
        """Set on cancel/shutdown; the driver polls it."""
        ...

    def invoke[T](self, callback: Callable[[ToolContext, PluginServices], T]) -> T:
        """One atomic lease-bounded step: fresh owner/revision-bound lease, staged work commits
        before return; raises InterruptedError and commits nothing when aborted."""
        ...

    def wait_tool(self, receipt: ToolInvocationReceipt) -> ToolAwaitResult:
        """Wait unleased for this composition's exact deferred request (ToolAwaitResult
        verbatim). Refused on any leased or dispatch thread."""
        ...

    def cancel_service_process(self, process_id: str) -> None:
        """Stop one generation-owned service used by this composition, even after abort."""
        ...

    def stage_terminal(self, result: ToolResult, *, for_tool: str) -> None:
        """Stage the final tool result for this composition's parked call."""
        ...


class SuspendComposition(SuspendPark):
    """Unwind a tool callback to park it for foreground composition."""

    def __init__(self, draft: CompositionDraft, *, idempotency_key: str | None = None) -> None:
        if not isinstance(draft, CompositionDraft):
            raise ValueError("suspend composition requires a CompositionDraft")
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or not idempotency_key):
            raise ValueError("composition idempotency key must be non-empty text or null")
        self._draft = draft
        self._idempotency_key = idempotency_key
        super().__init__("composition")

    @property
    def draft(self) -> CompositionDraft:
        return self._draft

    @property
    def idempotency_key(self) -> str | None:
        return self._idempotency_key


class CompositionNestedRefused(ParkError):
    """A composition-bound driver-step lease attempted a nested foreground suspension.

    The cursor keeps a single composition slot (no stack), so driver-step leases
    opened via ``ForegroundContext.invoke`` carry the composition binding and
    cannot suspend a second composition. ``suspend_for_ask`` from such a lease
    remains allowed (inner ask parks with both bindings).
    """


class CompositionIdempotencyConflict(ParkError):
    """An idempotency key was reused for a different foreground composition."""


__all__ = [
    "CompositionDraft",
    "CompositionIdempotencyConflict",
    "CompositionNestedRefused",
    "CompositionReceipt",
    "ForegroundContext",
    "SuspendComposition",
]
