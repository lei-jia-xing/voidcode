"""Owner-bound driver handles for background actions and foreground compositions."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from ..sdk.foreground import CompositionDraft, ForegroundContext
from ..sdk.invocation import ToolContext
from ..sdk.json_values import own_json_object
from ..sdk.services import PluginServices, ToolAwaitResult, ToolInvocationReceipt
from ..sdk.tools import ToolFailure, ToolResult, ToolSuccess

if TYPE_CHECKING:
    from .background_execution import BackgroundExecution


class BackgroundContext:
    """The long-lived driver handle for one claimed background action.

    The driver keeps only this object across its whole run. Each `invoke` opens a fresh
    owner/revision-bound lease, runs the callback, and commits its staged work atomically —
    so progress is durable invoke by invoke, never at the end of the run. Commits never
    take the session run lock: the driver must not block (or be blocked by) model turns.
    """

    def __init__(
        self,
        execution: BackgroundExecution,
        *,
        action_id: str,
        owner: str,
        session_id: str,
        action: Mapping[str, object],
        revision_id: str,
        root_action_id: str,
        initial_root_budget: int | None,
        origin_visible_tools: tuple[str, ...] | None,
        origin_readonly: bool | None,
        abort: threading.Event,
        activation_requested: threading.Event,
    ) -> None:
        self._execution = execution
        self._action_id = action_id
        self._owner = owner
        self._session_id = session_id
        self._action = own_json_object(action)
        self._revision_id = revision_id
        self._root_action_id = root_action_id
        self._initial_root_budget = initial_root_budget
        self._origin_visible_tools = origin_visible_tools
        self._origin_readonly = origin_readonly
        self._abort = abort
        self._activation_requested = activation_requested

    @property
    def action_id(self) -> str:
        return self._action_id

    @property
    def owner(self) -> str:
        return self._owner

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def revision_id(self) -> str:
        return self._revision_id

    @property
    def payload(self) -> Mapping[str, object]:
        return self._action

    @property
    def abort_signal(self) -> threading.Event:
        return self._abort

    @property
    def activation_requested(self) -> threading.Event:
        return self._activation_requested

    def invoke[T](self, callback: Callable[[ToolContext, PluginServices], T]) -> T:
        return self._execution.invoke(self, callback)

    def wait_tool(self, receipt: ToolInvocationReceipt) -> ToolAwaitResult:
        self._execution.assert_wait_unleased()
        return self._execution.await_tool(self, receipt)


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
