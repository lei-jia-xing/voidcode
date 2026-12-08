"""Workflow node planning, staging, topology checks, and child attachment."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from voidcode.capabilities.agent_queries import AGENT_DEFINITIONS, AgentDefinitionRequest, apply_agent_profile, resolve_agent_model
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import (
    PluginServices,
    QueryContractError,
    QueryUnavailable,
    StateConflict,
    StateServices,
    StructuredChildResult,
)

from .artifacts import _read_full_artifact
from .state import WorkflowNode, WorkflowRun, WorkflowState, _clock_ms, _digest, _store


class _ParkedNode(Exception):
    def __init__(self, key: str, status: str, error: str | None) -> None:
        super().__init__(f"node '{key}' parked: {status}")
        self.key = key
        self.status = status
        self.error = error


class _AbandonedNode(Exception):
    """A node thread left its join loop because the run already settled or stopped."""

    def __init__(self, key: str) -> None:
        super().__init__(f"node '{key}' abandoned")
        self.key = key


class _ChildNotRecorded(Exception):
    """A keyed child was created but its node row could not persist the id."""

    def __init__(self, child_id: str, cause: BaseException) -> None:
        super().__init__(f"child '{child_id}' was created but its node could not be recorded: {cause}")
        self.child_id = child_id
        self.cause = cause


class _CancelledNode(Exception):
    def __init__(self, key: str) -> None:
        super().__init__(f"node '{key}' cancelled")
        self.key = key


class _PausedRun(Exception):
    pass


@dataclass(frozen=True, slots=True)
class _NodePlan:
    node: WorkflowNode


def _require_run(services: StateServices, run_id: str) -> tuple[WorkflowState, WorkflowRun, int]:
    state, version = _store(services).load()
    run = state.runs.get(run_id)
    if run is None:
        raise ValueError(f"unknown workflow run: {run_id!r}")
    return state, run, version


def _unavailable_output_message(key: str, run_id: str | None, output_error: str | None) -> str:
    cause = output_error or "no full output was captured"
    return f"node '{key}' completed but its full output is unavailable for run '{run_id or 'unknown'}': {cause}"


@dataclass(frozen=True, slots=True)
class _EffectivePlan:
    agent_name: str
    body: str
    readonly: bool
    scope: tuple[str, ...] | None
    budget: int | None
    effective_input: str
    result_schema: Mapping[str, object] | None = None
    model: str | None = None


@dataclass(frozen=True, slots=True)
class _StagedNode:
    node: WorkflowNode | None
    plan: _EffectivePlan | None
    settled: str | None
    settled_structured: StructuredChildResult | None = None


def _resolve_effective_plan(
    services: PluginServices,
    run_id: str,
    key: str,
    depends_on: Sequence[str],
    agent_name: str,
    prompt: str,
    tool_allowlist: tuple[str, ...] | None,
    max_steps: int | None,
    result_schema: Mapping[str, object] | None = None,
) -> _EffectivePlan:
    try:
        profile = AGENT_DEFINITIONS.ask(services, AgentDefinitionRequest(name=agent_name))
    except QueryUnavailable as exc:
        raise ValueError(f"named agents are unavailable; cannot run node '{key}': {exc}") from exc
    except QueryContractError as exc:
        raise ValueError(f"named agent '{agent_name}' answered malformed data: {exc}") from exc
    if profile is None:
        raise ValueError(f"unknown agent: {agent_name!r}")
    body, readonly, scope, budget = apply_agent_profile(profile, prompt, tool_allowlist, max_steps)
    model = resolve_agent_model(profile, services)
    _state, run, _version = _require_run(services, run_id)
    digest_input: dict[str, object] = {
        "body": body,
        "readonly": readonly,
        "scope": None if scope is None else list(scope),
        "budget": budget,
        "depends_on": list(depends_on),
        "input_sha256": run.input_sha256,
    }
    # An undeclared schema or resolved model is omitted (not hashed as null) so pre-change resumes
    # keep matching; a declared value alters the fingerprint.
    if result_schema is not None:
        digest_input["result_schema"] = result_schema
    if model is not None:
        digest_input["model"] = model
    effective_input = _digest(digest_input)
    return _EffectivePlan(
        agent_name=agent_name,
        body=body,
        readonly=readonly,
        scope=scope,
        budget=budget,
        effective_input=effective_input,
        result_schema=result_schema,
        model=model,
    )


def _check_topology(run: WorkflowRun, key: str, depends_on: Sequence[str], existing: WorkflowNode | None, effective_input: str) -> None:
    if existing is not None:
        if tuple(existing.depends_on) != tuple(depends_on):
            raise ValueError(f"node '{key}' changed its dependencies; refusing to resume a different graph")
        if existing.effective_input_sha256 is not None and existing.effective_input_sha256 != effective_input:
            raise ValueError(f"node '{key}' changed its effective input; refusing to reuse a different outcome")
        return
    for dep in depends_on:
        dependency = run.node(dep)
        if dependency is None:
            raise ValueError(f"node '{key}' depends on unknown key '{dep}'")
        if dependency.status != "completed":
            raise ValueError(f"node '{key}' depends on '{dep}', which is {dependency.status}")


def _settled_structured(node: WorkflowNode, full_text: str) -> StructuredChildResult | None:
    """Rebuild the structured reading of a completed node; ``None`` when undeclared.

    A declared schema without exactly one persisted reading (or without the
    child that produced it) is a corrupt row: refuse loudly instead of
    re-validating or guessing — the reuse must equal what finish persisted.
    """
    if node.result_schema is None:
        return None
    if (node.data is None) == (node.parse_error is None):
        raise ValueError(f"node '{node.key}' has a declared schema but no single structured reading; refusing to guess it")
    if node.child_session_id is None:
        raise ValueError(f"node '{node.key}' has a structured reading but no child session; refusing to guess it")
    return StructuredChildResult(
        child_session_id=node.child_session_id,
        run_id=node.run_id,
        raw_text=full_text,
        data=node.data,
        parse_error=node.parse_error,
        output_uri=None if node.output_sha256 is None else f"artifact://{node.output_sha256}",
        output_bytes=node.output_bytes,
    )


def _stage_pending_node(
    _context: ToolContext,
    services: PluginServices,
    run_id: str,
    key: str,
    depends_on: Sequence[str],
    agent_name: str,
    prompt: str,
    tool_allowlist: tuple[str, ...] | None,
    max_steps: int | None,
    result_schema: Mapping[str, object] | None = None,
) -> _StagedNode:
    """First short invoke: persist the pending node and its effective spec, spawn nothing."""
    plan = _resolve_effective_plan(services, run_id, key, depends_on, agent_name, prompt, tool_allowlist, max_steps, result_schema=result_schema)
    state, run, version = _require_run(services, run_id)
    if run.status in ("cancelled", "completed", "failed"):
        raise ValueError(f"workflow run '{run_id}' is {run.status}; no new node is accepted")
    if run.status == "paused":
        raise _PausedRun
    existing = run.node(key)
    _check_topology(run, key, depends_on, existing, plan.effective_input)
    if existing is not None:
        if existing.status == "completed" and existing.output_sha256 is not None:
            settled = _read_full_artifact(services, existing.output_sha256).decode("utf-8")
            return _StagedNode(node=existing, plan=None, settled=settled, settled_structured=_settled_structured(existing, settled))
        if existing.status == "completed" and existing.output is not None:
            return _StagedNode(node=existing, plan=None, settled=existing.output, settled_structured=_settled_structured(existing, existing.output))
        if existing.status == "completed" and existing.output_sha256 is None:
            # Preview-only capture failure persisted by _finish_node: no full text
            # exists to return, and redriving cannot manufacture it. Fail visibly
            # here (nothing staged yet, so raising inside is safe).
            raise ValueError(_unavailable_output_message(key, existing.run_id, existing.output_error))
        if existing.status in ("failed", "cancelled", "skipped"):
            raise ValueError(f"node '{key}' already ended as {existing.status}; refusing to replay it")
        return _StagedNode(node=existing, plan=plan, settled=None)
    node = WorkflowNode(
        key=key,
        status="pending",
        depends_on=tuple(depends_on),
        agent=agent_name,
        effective_input_sha256=plan.effective_input,
        result_schema=plan.result_schema,
    )
    run = replace(run, nodes=(*run.nodes, node), updated_at=_clock_ms())
    _store(services).save(state.with_run(run), version)
    return _StagedNode(node=node, plan=plan, settled=None)


def _attach_node_child(_context: ToolContext, services: PluginServices, run_id: str, key: str, plan: _EffectivePlan, label: str) -> _NodePlan:
    """Second short invoke: create or recover the child, then record its id."""
    state, run, version = _require_run(services, run_id)
    if run.status in ("cancelled", "completed", "failed"):
        raise ValueError(f"workflow run '{run_id}' is {run.status}; no new node is accepted")
    if run.status == "paused":
        raise _PausedRun
    node = run.node(key)
    if node is None:
        raise ValueError(f"node '{key}' has no staged plan to attach")
    _check_topology(run, key, node.depends_on, node, plan.effective_input)
    if node.child_session_id is not None:
        return _NodePlan(node)
    idempotency_key = f"workflow:{run_id}:{key}"
    # A crash (or a lost state CAS) can leave the keyed child without its node row.
    # find_child is a pure read bound to this parent/owner, so adopt before spawning;
    # this also works after a resume that captured a new root action identity.
    existing_child = services.find_child(idempotency_key=idempotency_key)
    if existing_child is not None:
        descendants = {item.session_id: item for item in services.list_descendants()}
        snapshot = descendants.get(existing_child)
        # Adopt only a child that actually started. A pristine reserved-but-unstarted
        # child is repaired by the core's keyed spawn path (same action root), never
        # adopted into a join that could wait on it forever.
        if snapshot is not None and (snapshot.run_id is not None or snapshot.status != "idle"):
            node = replace(node, status="running", child_session_id=existing_child)
            _store(services).save(state.with_run(run.with_node(node)), version)
            return _NodePlan(node)
    # Always spawn under the same key and spec: the core reuses the mapped child,
    # repairs a pristine reserved-but-unstarted one, and refuses a different spec.
    child_id = services.spawn_child(
        plan.body,
        label=label or f"{run.workflow}:{key}",
        tool_allowlist=plan.scope,
        max_steps=plan.budget,
        readonly=plan.readonly,
        notify_on_completion=False,
        idempotency_key=idempotency_key,
        result_schema=plan.result_schema,
        model=plan.model,
    )
    if _context.emit_tool_progress is not None:
        _context.emit_tool_progress(
            {
                "stream": "stdout",
                "text": f"workflow {run.workflow}: node '{key}' spawned {child_id[:8]}\n",
                "run_id": run_id,
                "node_key": key,
                "child_session_id": child_id,
            }
        )
    node = replace(node, status="running", child_session_id=child_id)
    try:
        _store(services).save(state.with_run(run.with_node(node)), version)
    except StateConflict:
        # The outer _commit retry re-reads and adopts by key; a commit-stage conflict
        # is recoverable and must not strand the created child.
        raise
    except Exception as exc:
        raise _ChildNotRecorded(child_id, exc) from exc
    return _NodePlan(node)
