"""Foreground suspension: the driver-owned composition contract for eval cells.

A tool callback suspends by calling
``PluginServices.suspend_foreground_composition`` (which stages the
wait-intent and raises ``SuspendComposition``); a Core-supervised driver
thread claims the composition, runs each step under a fresh short lease via
``ForegroundContext.invoke``, waits unleased for inner deferred tools, and
stages exactly one terminal result for adoption without re-invoking the tool.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from .json_values import json_wire_object, own_json_object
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
    """What the suspending callback asks the driver to run. JSON-ownable, size-honest."""

    cell_source: str | None = None
    namespace_key: str | None = None
    tool_allowlist: tuple[str, ...] | None = None
    action: str | None = None
    payload: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        if self.action is not None:
            if not isinstance(self.action, str) or not self.action:
                raise ValueError("composition draft action must be non-empty text")
            if self.cell_source is not None or self.namespace_key is not None:
                raise ValueError("composition draft cannot combine action with cell_source or namespace_key")
            if self.payload is not None:
                if not isinstance(self.payload, Mapping):
                    raise ValueError("composition draft payload must be an object")
                object.__setattr__(self, "payload", own_json_object(self.payload))
        else:
            if self.payload is not None:
                raise ValueError("composition draft payload requires an action")
            if not isinstance(self.cell_source, str) or not self.cell_source:
                raise ValueError("composition draft requires non-empty cell_source")
            if not isinstance(self.namespace_key, str) or not self.namespace_key:
                raise ValueError("composition draft requires a non-empty namespace_key")
        if self.tool_allowlist is not None:
            allowlist = tuple(self.tool_allowlist)
            if any(not isinstance(name, str) or not name for name in allowlist) or len(set(allowlist)) != len(allowlist):
                raise ValueError("composition draft tool_allowlist must hold unique non-empty tool names")
            object.__setattr__(self, "tool_allowlist", allowlist)

    def as_payload(self) -> dict[str, object]:
        allowlist = None if self.tool_allowlist is None else list(self.tool_allowlist)
        if self.action is not None:
            return {
                "action": self.action,
                "payload": None if self.payload is None else json_wire_object(self.payload),
                "tool_allowlist": allowlist,
            }
        return {
            "cell_source": self.cell_source,
            "namespace_key": self.namespace_key,
            "tool_allowlist": allowlist,
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> CompositionDraft:
        if not isinstance(payload, Mapping):
            raise ValueError("composition draft payload must be an object")
        allowed = {"cell_source", "namespace_key", "tool_allowlist", "action", "payload"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise ValueError("composition draft contains unknown field(s): " + ", ".join(unknown))
        allowlist = payload.get("tool_allowlist")
        names: tuple[str, ...] | None
        if allowlist is None:
            names = None
        elif isinstance(allowlist, (list, tuple)) and all(isinstance(name, str) for name in allowlist):
            names = tuple(allowlist)
        else:
            raise ValueError("composition draft tool_allowlist must be a list of tool names or null")
        raw_action = payload.get("action")
        if raw_action is not None:
            if not isinstance(raw_action, str) or not raw_action:
                raise ValueError("composition draft action must be non-empty text")
            if payload.get("cell_source") is not None or payload.get("namespace_key") is not None:
                raise ValueError("composition draft cannot combine action with cell_source or namespace_key")
            raw_body = payload.get("payload")
            if raw_body is not None and not isinstance(raw_body, Mapping):
                raise ValueError("composition draft payload must be an object or null")
            return CompositionDraft(
                tool_allowlist=names,
                action=raw_action,
                payload=None if raw_body is None else own_json_object(raw_body),
            )
        if payload.get("payload") is not None:
            raise ValueError("composition draft payload requires an action")
        if "cell_source" not in payload or "namespace_key" not in payload:
            raise ValueError("composition draft is missing required field(s)")
        cell_source = payload["cell_source"]
        namespace_key = payload["namespace_key"]
        if not isinstance(cell_source, str) or not cell_source:
            raise ValueError("composition draft requires non-empty cell_source")
        if not isinstance(namespace_key, str) or not namespace_key:
            raise ValueError("composition draft requires a non-empty namespace_key")
        return CompositionDraft(cell_source=cell_source, namespace_key=namespace_key, tool_allowlist=names)


@runtime_checkable
class ForegroundContext(Protocol):
    """Driver handle for one claimed foreground composition. Mirrors BackgroundContext
    (sdk/services.py:773-808); the driver thread holds this, never a lease, across waits."""

    @property
    def composition_id(self) -> str: ...

    @property
    def session_id(self) -> str: ...

    @property
    def owner(self) -> str: ...

    @property
    def payload(self) -> Mapping[str, object]:
        """The immutable CompositionDraft.as_payload() this composition was claimed for."""
        ...

    @property
    def abort_signal(self) -> threading.Event:
        """Set on cancel/shutdown; the driver polls it (cf. sdk/services.py:787-790)."""
        ...

    def invoke[T](self, callback: Callable[[ToolContext, PluginServices], T]) -> T:
        """One atomic lease-bounded step: fresh owner/revision-bound lease, staged work commits
        before return; raises InterruptedError and commits nothing when aborted."""
        ...

    def wait_tool(self, receipt: ToolInvocationReceipt) -> ToolAwaitResult:
        """Wait unleased for this composition's exact deferred request. Reuses ToolAwaitResult
        (sdk/services.py:644-710) verbatim — no forked outcome type. Refused on any leased or
        dispatch thread (engine.py:972-979 discipline)."""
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
        intent: dict[str, object] = {"draft": draft.as_payload()}
        if idempotency_key is not None:
            intent["idempotency_key"] = idempotency_key
        super().__init__("composition", intent)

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
