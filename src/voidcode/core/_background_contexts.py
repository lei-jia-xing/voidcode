"""Owner-bound driver handle for foreground compositions."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

from ..sdk.foreground import CompositionDraft, ForegroundContext
from ..sdk.invocation import ToolContext
from ..sdk.services import PluginServices, ToolAwaitResult, ToolInvocationReceipt
from ..sdk.tools import ToolFailure, ToolResult, ToolSuccess

if TYPE_CHECKING:
    from .background_execution import BackgroundExecution


class _ForegroundCompositionContext(ForegroundContext):
    """Driver handle for one claimed, owner-bound foreground composition."""

    def __init__(
        self,
        execution: BackgroundExecution,
        *,
        composition_id: str,
        owner: str,
        session_id: str,
        draft: CompositionDraft,
        tool_name: str,
        revision_id: str,
        root_action_id: str,
        initial_root_budget: int | None,
        origin_visible_tools: tuple[str, ...] | None,
        origin_readonly: bool | None,
        abort: threading.Event,
        origin_invocation_id: str | None = None,
        origin_run_id: str | None = None,
    ) -> None:
        self._execution = execution
        self._composition_id = composition_id
        self._owner = owner
        self._session_id = session_id
        self._draft = draft
        self._tool_name = tool_name
        self._revision_id = revision_id
        self._root_action_id = root_action_id
        self._initial_root_budget = initial_root_budget
        self._origin_visible_tools = origin_visible_tools
        self._origin_readonly = origin_readonly
        self._origin_invocation_id = origin_invocation_id
        self._origin_run_id = origin_run_id
        self._abort = abort
        self._terminal: ToolResult | None = None

    @property
    def composition_id(self) -> str:
        return self._composition_id

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def owner(self) -> str:
        return self._owner

    @property
    def draft(self) -> CompositionDraft:
        return self._draft

    @property
    def abort_signal(self) -> threading.Event:
        return self._abort

    @property
    def revision_id(self) -> str:
        return self._revision_id

    def invoke[T](self, callback: Callable[[ToolContext, PluginServices], T]) -> T:
        return self._execution.invoke(self, callback)

    def wait_tool(self, receipt: ToolInvocationReceipt) -> ToolAwaitResult:
        self._execution.assert_wait_unleased()
        return self._execution.await_tool(self, receipt)

    def cancel_service_process(self, process_id: str) -> None:
        self._execution.cancel_foreground_service_process(self, process_id)

    def stage_terminal(self, result: ToolResult, *, for_tool: str) -> None:
        if self._terminal is not None:
            raise RuntimeError("foreground composition terminal result was already staged")
        if for_tool != self._tool_name or not isinstance(result, (ToolSuccess, ToolFailure)) or result.tool_name != self._tool_name:
            raise ValueError("foreground composition terminal result does not match its parked tool")
        self._terminal = result
