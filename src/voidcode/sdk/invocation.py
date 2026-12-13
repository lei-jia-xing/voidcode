"""Invocation context shared by core, runtime, and plugins.

Neutral execution identity and cancellation handle handed to tools and commands.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from .services.common import SQLITE_INT_MAX, VALID_NOTICE_LEVELS, NoticeLevel

if TYPE_CHECKING:
    from .provider import ProviderAbortSignal


@dataclass(frozen=True, slots=True)
class ToolProgress:
    """Structured mid-invocation progress for tools and commands."""

    text: str | None = None
    stream: str = "stdout"
    phase: str | None = None
    current: int | None = None
    total: int | None = None
    tone: NoticeLevel | None = None
    label: str | None = None

    def __post_init__(self) -> None:
        if self.text is not None and not isinstance(self.text, str):
            raise ValueError("tool progress text must be a string or null")
        if not isinstance(self.stream, str) or not self.stream:
            raise ValueError("tool progress stream must be a non-empty string")
        if self.phase is not None and (not isinstance(self.phase, str) or not self.phase.strip()):
            raise ValueError("tool progress phase must be a non-empty string or null")
        if self.current is not None and (type(self.current) is not int or self.current < 0):
            raise ValueError("tool progress current must be a non-negative integer or null")
        if self.total is not None and (type(self.total) is not int or self.total < 1):
            raise ValueError("tool progress total must be a positive integer or null")
        if self.current is not None and self.total is not None and self.current > self.total:
            raise ValueError("tool progress current cannot exceed total")
        if self.tone is not None and self.tone not in VALID_NOTICE_LEVELS:
            raise ValueError(f"tool progress tone must be one of {sorted(VALID_NOTICE_LEVELS)}")
        if self.label is not None and (not isinstance(self.label, str) or not self.label.strip()):
            raise ValueError("tool progress label must be a non-empty string or null")
        if self.text is None and self.phase is None and self.current is None and self.total is None:
            raise ValueError("tool progress requires at least one of text, phase, current, or total")

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {}
        if self.text is not None:
            payload["text"] = self.text
            payload["stream"] = self.stream
        if self.phase is not None:
            payload["phase"] = self.phase
        if self.current is not None:
            payload["current"] = self.current
        if self.total is not None:
            payload["total"] = self.total
        if self.tone is not None:
            payload["tone"] = self.tone
        if self.label is not None:
            payload["label"] = self.label
        return payload


@dataclass(frozen=True, slots=True)
class ToolContext:
    """Explicit invocation identity, cancellation and progress callbacks."""

    workspace: Path
    session_id: str
    run_id: str
    invocation_id: str
    revision_id: str
    actor: str
    logical_turn: str = ""
    root_action_id: str | None = None
    initial_root_budget: int | None = None
    #: Exact tool visibility captured when this invocation was admitted; None means unavailable,
    #: never an unrestricted grant.
    origin_visible_tools: tuple[str, ...] | None = None
    #: Effective restrictive stance captured at admission; current restrictions may only narrow it.
    origin_readonly: bool | None = None
    #: Explicit background driver identity for host-retained scripted deferred requests.
    background_action_id: str | None = None
    #: Explicit owner-bound identity for tool calls deferred by a foreground composition.
    foreground_composition_id: str | None = None
    #: How many nested invocations separate this call from the session's own tool call: a nested
    #: request inherits its caller's depth plus one, so a deferred descendant is always counted.
    invocation_depth: int = 0
    interactive: bool = True
    abort_signal: ProviderAbortSignal | None = None
    #: Mid-invocation progress for the surface that called this tool or command; observational
    #: only, and absent for callbacks that have no calling surface (hooks, lifecycle, observers).
    emit_tool_progress: Callable[[ToolProgress | Mapping[str, object]], None] | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if isinstance(self.workspace, str):
            object.__setattr__(self, "workspace", Path(self.workspace))
        if type(self.invocation_depth) is not int or self.invocation_depth < 0:
            raise ValueError("tool invocation depth must be a non-negative integer")
        if self.root_action_id is not None and (not isinstance(self.root_action_id, str) or not self.root_action_id):
            raise ValueError("root action identity must be nonempty text or null")
        if self.initial_root_budget is not None and (
            type(self.initial_root_budget) is not int or not 0 <= self.initial_root_budget <= SQLITE_INT_MAX
        ):
            raise ValueError("initial root action budget must fit a non-negative SQLite INTEGER or be null")
        if self.origin_visible_tools is not None and (
            not isinstance(self.origin_visible_tools, tuple)
            or not all(isinstance(name, str) and name for name in self.origin_visible_tools)
            or len(set(self.origin_visible_tools)) != len(self.origin_visible_tools)
        ):
            raise ValueError("captured origin tool visibility must be unique tool names or null")
        if self.origin_readonly is not None and type(self.origin_readonly) is not bool:
            raise ValueError("captured origin stance must be boolean or null")
        if self.background_action_id is not None and (not isinstance(self.background_action_id, str) or not self.background_action_id):
            raise ValueError("background action identity must be nonempty text or null")
        if self.foreground_composition_id is not None and (not isinstance(self.foreground_composition_id, str) or not self.foreground_composition_id):
            raise ValueError("foreground composition identity must be nonempty text or null")
        if type(self.interactive) is not bool:
            raise ValueError("tool interactive flag must be a boolean")

    def require_workspace(self) -> Path:
        if self.session_id:
            self.require_session_id()
        if self.workspace is None or not str(self.workspace):
            raise RuntimeError("tool requires an explicit workspace")
        return self.workspace

    def require_session_id(self) -> str:
        if not self.session_id:
            raise RuntimeError("tool requires an explicit session identity")
        return self.session_id
