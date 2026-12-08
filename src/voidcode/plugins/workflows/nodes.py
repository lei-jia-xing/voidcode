"""Node orchestration: spawn, join, park, finish, structured delivery, and cancellation."""

from __future__ import annotations

import asyncio
import threading
import weakref
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, Literal, overload

from voidcode.sdk.child_schema import canonical_result_schema
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import PluginServices, StateConflict, StructuredChildResult

from ._node_completion import (  # noqa: F401
    _cancel_run_children,
    _cancellation_note,
    _finish_node,
    _FinishedNode,
    _FinishNode,
    _JoinNode,
    _park_node,
    _ParkNode,
    _settled_open_nodes,
)
from ._node_planning import (  # noqa: F401
    _AbandonedNode,
    _attach_node_child,
    _CancelledNode,
    _check_topology,
    _ChildNotRecorded,
    _EffectivePlan,
    _NodePlan,
    _ParkedNode,
    _PausedRun,
    _require_run,
    _resolve_effective_plan,
    _settled_structured,
    _stage_pending_node,
    _StagedNode,
    _unavailable_output_message,
)
from .constants import (
    _ACTIVATION_YIELD_SECONDS,
    _STATE_CONFLICT_ATTEMPTS,
    _TERMINAL_RUN,
    JOIN_SLICE_SECONDS,
    MAX_CONCURRENT_NODES,
)
from .state import _state_lock, _store


def _commit_lock_factory() -> threading.Lock:
    return threading.Lock()


def _node_semaphore_factory() -> threading.Semaphore:
    return threading.Semaphore(MAX_CONCURRENT_NODES)


def _shutdown_executor(executor: ThreadPoolExecutor | None) -> None:
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)


def _checked_node_args(
    agent_name: str,
    prompt: str,
    key: str,
    depends_on: Sequence[str],
    tool_allowlist: Sequence[str] | None,
    max_steps: int | None,
) -> tuple[tuple[str, ...], tuple[str, ...] | None]:
    """Validate one node's static arguments; returns (deps, scoped allowlist)."""
    if not isinstance(agent_name, str) or not agent_name:
        raise ValueError(f"node '{key}' agent must be a non-empty agent name")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError(f"node '{key}' prompt must be non-empty text")
    if not isinstance(key, str) or not key:
        raise ValueError("workflow node key must be a non-empty string")
    if isinstance(depends_on, (str, bytes, bytearray)) or not isinstance(depends_on, Sequence):
        raise ValueError(f"node '{key}' depends_on must be a sequence of non-empty keys")
    deps = tuple(depends_on)
    if any(not isinstance(dep, str) or not dep for dep in deps):
        raise ValueError(f"node '{key}' depends_on must list non-empty keys")
    if key in deps:
        raise ValueError(f"node '{key}' cannot depend on itself")
    if tool_allowlist is not None and (
        not isinstance(tool_allowlist, (list, tuple)) or any(not isinstance(name, str) or not name for name in tool_allowlist)
    ):
        raise ValueError(f"node '{key}' tool_allowlist must list non-empty tool names or be null")
    if max_steps is not None and (type(max_steps) is not int or max_steps < 1):
        raise ValueError(f"node '{key}' max_steps must be a positive integer or null")
    return deps, (None if tool_allowlist is None else tuple(tool_allowlist))


@dataclass
class WorkflowContext:
    """The driver handle a trusted workflow script uses for delegated agent nodes.

    This is trusted code, not a sandbox: the script runs as configured plugin code
    with full Python. Every method below runs its core work inside short ``invoke``
    leases and persists before returning; the script itself holds no lease and no commit.
    """

    invoke: Any
    run_id: str
    task: object
    session_id: str = ""
    activation: threading.Event | None = None
    abort: threading.Event | None = None
    _commit_lock: Any = field(default_factory=_commit_lock_factory, repr=False, compare=False)
    _node_slots: Any = field(default_factory=_node_semaphore_factory, repr=False, compare=False)
    _stop: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)
    _executor: ThreadPoolExecutor | None = field(default=None, repr=False, compare=False)
    _executor_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def stop_nodes(self) -> None:
        """Tell node threads to leave their join loops before the run settles."""
        self._stop.set()

    def close(self) -> None:
        """Abandon any remaining node threads without joining them."""
        self.stop_nodes()
        with self._executor_lock:
            executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def _node_executor(self) -> ThreadPoolExecutor:
        with self._executor_lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_NODES, thread_name_prefix="workflow-node")
                weakref.finalize(self, _shutdown_executor, self._executor)
            return self._executor

    async def _run_node(self, function: Any, *args: object) -> Any:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._node_executor(), function, *args)

    def _raises_if_stopped(self, key: str) -> None:
        if self._stop.is_set():
            raise _AbandonedNode(key)
        if self.abort is not None and self.abort.is_set():
            raise InterruptedError(f"node '{key}' interrupted by driver abort")
        if self.activation is None:
            return
        while self.activation.is_set():
            if self._stop.wait(_ACTIVATION_YIELD_SECONDS):
                raise _AbandonedNode(key)
            if self.abort is not None and self.abort.is_set():
                raise InterruptedError(f"node '{key}' interrupted by driver abort")

    async def agent(
        self,
        agent_name: str,
        prompt: str,
        *,
        key: str,
        depends_on: Sequence[str] = (),
        label: str = "",
        tool_allowlist: Sequence[str] | None = None,
        max_steps: int | None = None,
    ) -> str:
        """Run one named-agent child node, or reuse its durable outcome by key."""
        deps, scoped = _checked_node_args(agent_name, prompt, key, depends_on, tool_allowlist, max_steps)
        return await self._run_node(self._drive_node_guarded, agent_name, prompt, key, deps, label, scoped, max_steps, None)

    async def agent_structured(
        self,
        agent_name: str,
        prompt: str,
        *,
        key: str,
        result_schema: Mapping[str, object],
        depends_on: Sequence[str] = (),
        label: str = "",
        tool_allowlist: Sequence[str] | None = None,
        max_steps: int | None = None,
    ) -> StructuredChildResult:
        """Run one named-agent child node with a declared delivery shape, or reuse it by key.

        The child is instructed to deliver exactly one JSON object matching
        ``result_schema``; the returned reading carries validated ``data`` or a
        callable ``parse_error`` — never a guess. The schema is part of the
        node's effective input: reusing a key requires the same schema, and a
        key must stay on one method (``agent`` vs ``agent_structured``).
        """
        deps, scoped = _checked_node_args(agent_name, prompt, key, depends_on, tool_allowlist, max_steps)
        if not isinstance(result_schema, Mapping):
            raise ValueError(f"node '{key}' result_schema must be an object")
        try:
            canonical_schema = canonical_result_schema(result_schema)
        except ValueError as exc:
            raise ValueError(f"node '{key}' {exc}") from exc
        return await self._run_node(self._drive_node_structured_guarded, agent_name, prompt, key, deps, label, scoped, max_steps, canonical_schema)

    def _drive_node_guarded(
        self,
        agent_name: str,
        prompt: str,
        key: str,
        depends_on: tuple[str, ...],
        label: str,
        tool_allowlist: tuple[str, ...] | None,
        max_steps: int | None,
        result_schema: Mapping[str, object] | None,
    ) -> str:
        with self._node_slots:
            return self._drive_node(agent_name, prompt, key, depends_on, label, tool_allowlist, max_steps, result_schema, structured=False)

    def _drive_node_structured_guarded(
        self,
        agent_name: str,
        prompt: str,
        key: str,
        depends_on: tuple[str, ...],
        label: str,
        tool_allowlist: tuple[str, ...] | None,
        max_steps: int | None,
        result_schema: Mapping[str, object],
    ) -> StructuredChildResult:
        with self._node_slots:
            return self._drive_node(agent_name, prompt, key, depends_on, label, tool_allowlist, max_steps, result_schema, structured=True)

    @overload
    def _drive_node(
        self,
        agent_name: str,
        prompt: str,
        key: str,
        depends_on: tuple[str, ...],
        label: str,
        tool_allowlist: tuple[str, ...] | None,
        max_steps: int | None,
        result_schema: Mapping[str, object] | None,
        *,
        structured: Literal[False],
    ) -> str: ...

    @overload
    def _drive_node(
        self,
        agent_name: str,
        prompt: str,
        key: str,
        depends_on: tuple[str, ...],
        label: str,
        tool_allowlist: tuple[str, ...] | None,
        max_steps: int | None,
        result_schema: Mapping[str, object],
        *,
        structured: Literal[True],
    ) -> StructuredChildResult: ...

    def _drive_node(
        self,
        agent_name: str,
        prompt: str,
        key: str,
        depends_on: tuple[str, ...],
        label: str,
        tool_allowlist: tuple[str, ...] | None,
        max_steps: int | None,
        result_schema: Mapping[str, object] | None,
        *,
        structured: bool,
    ) -> str | StructuredChildResult:

        def stage(context: ToolContext, services: PluginServices) -> _StagedNode:
            return _stage_pending_node(
                context, services, self.run_id, key, depends_on, agent_name, prompt, tool_allowlist, max_steps, result_schema=result_schema
            )

        self._raises_if_stopped(key)
        staged = self._commit(stage)
        if staged.settled is not None:
            if structured:
                # A fingerprint match means the settled node declared this same schema.
                assert staged.settled_structured is not None
                return staged.settled_structured
            return staged.settled
        plan = staged.plan
        assert plan is not None

        self._raises_if_stopped(key)

        def attach(context: ToolContext, services: PluginServices) -> _NodePlan:
            return _attach_node_child(context, services, self.run_id, key, plan, label)

        try:
            node = self._commit(attach).node
        except _ChildNotRecorded as broken:
            # The child exists but the row does not name it. Record it in a separate
            # best-effort commit, then park so a later resume can adopt/join it.
            self._record_child(key, broken.child_id)
            raise _ParkedNode(
                key,
                "interrupted",
                f"child '{broken.child_id}' was created but its node could not be recorded: {broken.cause}",
            ) from broken
        child_id = node.child_session_id
        if child_id is None:
            raise ValueError(f"node '{key}' has no child to drive")
        while True:
            self._raises_if_stopped(key)
            outcome = self.invoke(_JoinNode(child_id, JOIN_SLICE_SECONDS))
            if outcome.status in ("completed", "failed"):
                finished = self._commit(_FinishNode(self.run_id, key, outcome))
                # The node truth already committed inside the lease; control flow
                # raises here so a terminal row is never lost to lease rollback.
                if finished.cancelled:
                    raise _CancelledNode(key)
                if finished.error is not None:
                    raise ValueError(finished.error)
                assert finished.text is not None
                if structured:
                    assert finished.structured is not None
                    return finished.structured
                return finished.text
            if outcome.status in ("waiting", "interrupted"):
                self._commit(_ParkNode(self.run_id, key, outcome))
                raise _ParkedNode(key, outcome.status, outcome.error)
            if outcome.status == "cancelled":
                finished = self._commit(_FinishNode(self.run_id, key, outcome))
                if finished.error is not None:
                    raise ValueError(finished.error)
                if not finished.cancelled:
                    raise AssertionError(f"node '{key}' finish swallowed its cancellation")
                raise _CancelledNode(key)
            # "running" past this slice: release the lease and re-drive.

    def _record_child(self, key: str, child_id: str) -> None:
        """Best-effort durable adoption after a spawn whose row save failed."""

        def adopt(_context: ToolContext, services: PluginServices) -> None:
            state, run, version = _require_run(services, self.run_id)
            if run.status in _TERMINAL_RUN:
                return
            node = run.node(key)
            if node is None or node.child_session_id is not None:
                return
            run = run.with_node(replace(node, status="running", child_session_id=child_id))
            _store(services).save(state.with_run(run), version)

        try:
            self._commit(adopt)
        except Exception:  # noqa: BLE001 - the park reason still names the created child
            return

    def _commit(self, callback: Any) -> Any:
        """One serialized state commit; node/run writers and commands share the session lock."""
        with self._commit_lock, _state_lock(self.session_id):
            for attempt in range(_STATE_CONFLICT_ATTEMPTS):
                try:
                    return self.invoke(callback)
                except StateConflict:
                    if attempt + 1 >= _STATE_CONFLICT_ATTEMPTS:
                        raise
            raise AssertionError("workflow state-conflict retry exhausted without a result")
