"""Workflow node completion, parking, lease callables, and cancellation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from voidcode.sdk.child_schema import validate_child_text
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import ChildOutcome, ChildServices, PluginServices, StateServices, StructuredChildResult, StructuredQueryParseError

from ._node_planning import _require_run, _settled_structured, _unavailable_output_message
from .artifacts import _read_full_artifact
from .constants import _TERMINAL_RUN, INLINE_OUTPUT_BYTES, NodeStatus, RunStatus
from .state import WorkflowNode, WorkflowRun, _store


@dataclass(frozen=True, slots=True)
class _FinishedNode:
    """The committed result of one finish callback; the driver raises control flow outside the lease."""

    node: WorkflowNode
    text: str | None
    error: str | None = None
    cancelled: bool = False
    structured: StructuredChildResult | None = None


@dataclass(frozen=True, slots=True)
class _JoinNode:
    child_session_id: str
    timeout_seconds: float

    def __call__(self, context: ToolContext, services: PluginServices) -> ChildOutcome:
        _ = context
        return services.join_child(self.child_session_id, timeout_seconds=self.timeout_seconds)


@dataclass(frozen=True, slots=True)
class _FinishNode:
    run_id: str
    key: str
    outcome: ChildOutcome

    def __call__(self, context: ToolContext, services: PluginServices) -> _FinishedNode:
        return _finish_node(context, services, self.run_id, self.key, self.outcome)


@dataclass(frozen=True, slots=True)
class _ParkNode:
    run_id: str
    key: str
    outcome: ChildOutcome

    def __call__(self, context: ToolContext, services: PluginServices) -> None:
        _park_node(context, services, self.run_id, self.key, self.outcome)


def _finish_node(context: ToolContext, services: PluginServices, run_id: str, key: str, outcome: ChildOutcome) -> _FinishedNode:
    """Persist one terminal node outcome; control-flow errors are returned, never raised after staging.

    Core commits a leased callback's staged state only when the callback returns: raising
    after ``replace_state`` revokes the lease and discards the row. Every terminal branch
    below therefore stages the node's durable truth and returns it; the driver raises
    ``ValueError``/``_CancelledNode`` after the commit landed. Only pre-stage validation
    (unknown node/child, nonterminal outcome) raises here. A completed child whose full
    output was not captured keeps its real completed status with the committed preview
    and capture cause; only the ``str`` consumption fails, visibly, outside the lease.
    """
    _ = context
    state, run, version = _require_run(services, run_id)
    node = run.node(key)
    if node is None or node.child_session_id != outcome.child_session_id:
        raise ValueError(f"node '{key}' has no child to finish")
    if run.status in _TERMINAL_RUN:
        # The run already settled; still record this node's own terminal truth so
        # no row keeps lying as running/waiting, then yield to the settled run.
        if outcome.status == "completed":
            terminal: NodeStatus = "completed"
        elif outcome.status == "failed":
            terminal = "failed"
        elif outcome.status == "cancelled":
            terminal = "cancelled"
        elif outcome.status == "interrupted":
            terminal = "interrupted"
        else:
            raise ValueError(f"cannot finish workflow node '{key}' from child status {outcome.status!r}")
        if node.status in ("pending", "running", "waiting", "interrupted"):
            node = replace(
                node,
                status=terminal,
                run_id=outcome.run_id,
                output_preview=outcome.output_preview,
                output_error=outcome.output_error,
                history_error=outcome.history_error,
                error=outcome.error if terminal != "completed" else None,
                budget_exhaustion=outcome.budget_exhaustion,
            )
            _store(services).save(state.with_run(run.with_node(node)), version)
        if run.status == "cancelled":
            return _FinishedNode(node=node, text=None, cancelled=True)
        if run.status == "failed":
            return _FinishedNode(node=node, text=None, error=f"node '{key}' ends with failed run '{run_id}'")
        return _FinishedNode(node=node, text=None, error=f"node '{key}' ends with {run.status} run '{run_id}'")
    if node.status == "completed" and node.output is not None and node.output_sha256 is None:
        return _FinishedNode(node=node, text=node.output, structured=_settled_structured(node, node.output))
    if outcome.status not in ("completed", "failed", "cancelled"):
        raise ValueError(f"cannot finish workflow node '{key}' from child status {outcome.status!r}")
    if outcome.run_id is not None:
        services.acknowledge_child_completion(outcome.child_session_id, outcome.run_id)
    # A sha always wins: outcome.output is a bounded preview when the full bytes spilled.
    # Missing output (None) is not empty output (""): only persist "" when the child
    # genuinely produced no text without a preview or capture cause.
    output: str | None = None
    output_sha256: str | None = outcome.output_sha256
    output_bytes: int | None = outcome.output_bytes
    preview_only = False
    if output_sha256 is None:
        if outcome.output is None:
            if outcome.output_preview is not None or outcome.output_error is not None:
                preview_only = True
            else:
                output = ""
        else:
            text = outcome.output
            if len(text.encode("utf-8")) > INLINE_OUTPUT_BYTES:
                reference = services.spill_artifact(text, media_type="text/plain; charset=utf-8")
                output_sha256 = reference.sha256
                output_bytes = reference.bytes
            else:
                output = text
    if outcome.status == "completed":
        status: NodeStatus = "completed"
    elif outcome.status == "failed":
        status = "failed"
    else:
        status = "cancelled"
    # Read the full bytes BEFORE staging: a missing artifact raises here while
    # nothing is staged, so the node row is never lost to lease rollback.
    text: str | None = None
    if status == "completed" and not preview_only:
        if output_sha256 is not None:
            text = _read_full_artifact(services, output_sha256).decode("utf-8")
        else:
            text = output
    error = outcome.error if status != "completed" else None
    data: Mapping[str, object] | None = None
    parse_error: StructuredQueryParseError | None = None
    if status == "completed" and not preview_only and text is not None and node.result_schema is not None:
        validated, failure = validate_child_text(node.result_schema, text)
        if failure is not None:
            parse_error = failure
        else:
            assert validated is not None
            data = validated
    node = replace(
        node,
        status=status,
        run_id=outcome.run_id,
        output=output,
        output_sha256=output_sha256,
        output_bytes=output_bytes,
        output_preview=outcome.output_preview,
        output_error=outcome.output_error,
        history_error=outcome.history_error,
        error=error,
        budget_exhaustion=outcome.budget_exhaustion,
        data=data,
        parse_error=parse_error,
    )
    run = run.with_node(node)
    _store(services).save(state.with_run(run), version)
    if status == "failed":
        return _FinishedNode(node=node, text=None, error=f"node '{key}' failed: {error or 'no error reported'}")
    if status == "cancelled":
        return _FinishedNode(node=node, text=None, cancelled=True)
    if preview_only:
        return _FinishedNode(node=node, text=None, error=_unavailable_output_message(key, outcome.run_id, outcome.output_error))
    assert text is not None
    structured: StructuredChildResult | None = None
    if node.result_schema is not None:
        # Exactly one of data/parse_error was persisted above; the constructor enforces it.
        structured = StructuredChildResult(
            child_session_id=outcome.child_session_id,
            run_id=outcome.run_id,
            raw_text=text,
            data=data,
            parse_error=parse_error,
            output_uri=None if node.output_sha256 is None else f"artifact://{node.output_sha256}",
            output_bytes=node.output_bytes,
        )
    return _FinishedNode(node=node, text=text, structured=structured)


def _park_node(context: ToolContext, services: StateServices, run_id: str, key: str, outcome: ChildOutcome) -> None:
    _ = context
    state, run, version = _require_run(services, run_id)
    node = run.node(key)
    if node is None or run.status in _TERMINAL_RUN:
        return
    status: NodeStatus = "interrupted" if outcome.status == "interrupted" else "waiting"
    # The parked run owns this row now: prior-run output and capture data must not linger.
    # The declared schema is spec, not run output, so it stays; its reading is cleared.
    run = run.with_node(
        replace(
            node,
            status=status,
            run_id=outcome.run_id,
            output=None,
            output_sha256=None,
            output_bytes=None,
            output_preview=outcome.output_preview,
            output_error=outcome.output_error,
            history_error=outcome.history_error,
            error=outcome.error,
            budget_exhaustion=outcome.budget_exhaustion,
            data=None,
            parse_error=None,
        )
    )
    _store(services).save(state.with_run(run), version)


def _cancel_run_children(services: ChildServices, run: WorkflowRun, *, reason: str) -> tuple[str, ...]:
    """Cancel every open node child and its subtree; returns best-effort failure notes.

    The run owns only the direct node children; their descendants are owned by those
    children. `cancel_descendant_subtree` is the one mutation that stops the whole
    delegated subtree with a run-bound expectation, so a newer child run is never
    cancelled by a stale workflow row.
    """
    descendants = {node.session_id: node for node in services.list_descendants()}
    failures: list[str] = []
    for node in run.nodes:
        if node.status in ("completed", "failed", "cancelled", "skipped"):
            continue
        child_id = node.child_session_id
        if child_id is None:
            try:
                child_id = services.find_child(idempotency_key=f"workflow:{run.run_id}:{node.key}")
            except (ValueError, RuntimeError) as exc:
                failures.append(f"{node.key}: {exc}")
                continue
        if child_id is None:
            continue
        snapshot = descendants.get(child_id)
        try:
            if snapshot is None:
                services.cancel_child(child_id, reason=reason)
            else:
                services.cancel_descendant_subtree(child_id, expected_run_id=snapshot.run_id, reason=reason)
        except (ValueError, RuntimeError, PermissionError) as exc:
            failures.append(f"{node.key}: {type(exc).__name__}: {exc}")
    return tuple(failures)


def _cancellation_note(failures: Sequence[str]) -> str:
    return "" if not failures else "; cancellation: " + "; ".join(failures[:3])


def _settled_open_nodes(run: WorkflowRun, status: RunStatus) -> WorkflowRun:
    """Rewrite rows left open by a failed/cancelled run as cancelled, never lying `running`."""
    if status not in ("failed", "cancelled"):
        return run
    nodes = tuple(
        replace(node, status="cancelled", budget_exhaustion=None) if node.status in ("pending", "running", "waiting", "interrupted") else node
        for node in run.nodes
    )
    return replace(run, nodes=nodes)
