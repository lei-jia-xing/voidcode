"""Governance-level pre-tool rewrite chaining and post-tool replacement rules."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal

from jsonschema.protocols import Validator

from voidcode.core.engine.governance import GovernanceSnapshot, ToolGovernance
from voidcode.core.execution import HookTransform, _Cursor, _Execution
from voidcode.core.plugins import EffectiveTool, PluginRuntime
from voidcode.core.storage.store import EventDraft, SessionRecord, SessionStatus, SqliteStore
from voidcode.sdk.hooks import ToolOutputReplacement, ToolRewrite
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import ProviderAbortSignal
from voidcode.sdk.tools import (
    Change,
    OpaqueToolBody,
    OutputBounds,
    TextOutput,
    ToolCall,
    ToolDefinition,
    ToolEffect,
    ToolOutput,
    ToolSuccess,
)

PreHandler = Callable[[Mapping[str, object]], object]
PostHandler = Callable[[str, ToolOutput], object]


class _Runtime(PluginRuntime):
    """Two-owner fake runtime: governance touches only hooks, lookup, and contributions."""

    def __init__(
        self,
        *,
        pre: dict[str, PreHandler] | None = None,
        pre_mutating: dict[str, bool] | None = None,
        post: dict[str, PostHandler] | None = None,
        definition: ToolDefinition | None = None,
    ) -> None:
        self._pre = pre or {}
        self._pre_mutating = pre_mutating or {}
        self._post = post or {}
        self._definition = definition
        self.post_observed_texts: list[str] = []

    @property
    def pre_tool_hooks(self) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
        return tuple(
            ("fixture", ("*",), False),
        )

    @property
    def post_tool_hooks(self) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
        return tuple(
            ("fixture", ("*",), False),
        )

    def pre_tool_hooks_for(self, tool_name: str, effects: frozenset[ToolEffect] | None) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
        _ = tool_name, effects
        return tuple((owner, ("*",), self._pre_mutating.get(owner, False)) for owner in self._pre)

    def post_tool_hooks_for(self, tool_name: str, effects: frozenset[ToolEffect] | None) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
        _ = tool_name, effects
        return tuple((owner, ("*",), False) for owner in self._post)

    def contribute_tools(self, context: ToolContext) -> tuple[EffectiveTool, ...]:
        _ = context
        return ()

    def pre_tool(  # ty: ignore[invalid-method-override]
        self,
        owner: str,
        *,
        session_id: str,
        run_id: str,
        tool_name: str,
        tool_call_id: str | None,
        arguments: Mapping[str, object],
        readonly: bool,
        logical_turn: str = "",
        abort_signal: ProviderAbortSignal | None = None,
    ) -> object:
        _ = session_id, run_id, tool_name, tool_call_id, readonly, logical_turn, abort_signal
        return self._pre[owner](arguments)

    def post_tool(  # ty: ignore[invalid-method-override]
        self,
        owner: str,
        *,
        session_id: str,
        run_id: str,
        tool_name: str,
        tool_call_id: str | None,
        status: Literal["ok", "error", "cancelled"],
        text: str,
        arguments: Mapping[str, object],
        readonly: bool,
        logical_turn: str = "",
        changes: tuple[Change, ...] = (),
        output: ToolOutput | None = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> object:
        _ = session_id, run_id, tool_name, tool_call_id, status, arguments, readonly, logical_turn, changes, abort_signal
        assert output is not None
        self.post_observed_texts.append(text)
        return self._post[owner](text, output)


class _Snapshot:
    def __init__(self, runtime: _Runtime, definition: ToolDefinition | None = None) -> None:
        self.plugin_runtime = runtime
        self._definition = definition

    @property
    def tools(self) -> tuple[ToolDefinition, ...]:
        return ()

    @property
    def native_tools(self) -> Mapping[str, ToolDefinition]:
        return {}

    @property
    def revision_id(self) -> str:
        return "rev"

    def definition_of(self, name: str) -> ToolDefinition | None:
        _ = name
        return self._definition

    def validator_of(self, name: str) -> Validator | None:
        _ = name
        return None


class _Store(SqliteStore):
    def __init__(self) -> None:
        pass

    def session_overlays(self, session_id: str) -> tuple[str, ...]:
        _ = session_id
        return ()


class _Host:
    policy_read_only = False
    approval_mode = "yolo"
    default_abort: ProviderAbortSignal | None = None
    snapshot: GovernanceSnapshot | None = None

    @property
    def store(self) -> SqliteStore:
        return _Store()

    def active_abort(self, session_id: str) -> ProviderAbortSignal | None:
        _ = session_id
        return None

    def commit_hook_events(self, execution: _Execution, events: tuple[EventDraft, ...]) -> None:
        _ = execution, events
        raise NotImplementedError("rewrite tests do not commit hook events")


def _execution(tmp_path: Path) -> _Execution:
    return _Execution(
        SessionRecord("sess-unit", str(tmp_path), SessionStatus.RUNNING, "rev", "run", 1, 0),
        _Cursor(),
        [],
        "run",
    )


def test_gate_rewrites_chain_in_order(tmp_path: Path) -> None:
    runtime = _Runtime(
        pre={
            "alpha": lambda args: ToolRewrite({"n": int(args["n"]) + 1}),  # ty: ignore[index]
            "beta": lambda args: ToolRewrite({"n": int(args["n"]) * 10}),  # ty: ignore[index]
        },
        pre_mutating={"alpha": True, "beta": True},
    )
    outcome = ToolGovernance(_Host()).gate_decision(
        _execution(tmp_path), _Snapshot(runtime), ToolCall("tool", {"n": 1}, "c1"), readonly=False, allow_rewrite=True
    )
    assert outcome.denial is None
    assert outcome.call.arguments == {"n": 20}
    assert [(step.owner, step.arguments) for step in outcome.rewrites] == [("alpha", {"n": 2}), ("beta", {"n": 20})]


def test_nonmutating_rewrite_denies_and_keeps_original(tmp_path: Path) -> None:
    runtime = _Runtime(pre={"alpha": lambda args: ToolRewrite({"n": 99})}, pre_mutating={"alpha": False})
    call = ToolCall("tool", {"n": 1}, "c1")
    outcome = ToolGovernance(_Host()).gate_decision(_execution(tmp_path), _Snapshot(runtime), call, readonly=False, allow_rewrite=True)
    assert outcome.denial is not None and "not a mutating gate" in outcome.denial
    assert outcome.call == call
    assert outcome.rewrites == ()


def test_post_approval_rewrite_denies_but_idempotent_noop_allows(tmp_path: Path) -> None:
    changing = _Runtime(pre={"alpha": lambda args: ToolRewrite({"n": 2})}, pre_mutating={"alpha": True})
    call = ToolCall("tool", {"n": 1}, "c1")
    denied = ToolGovernance(_Host()).gate_decision(_execution(tmp_path), _Snapshot(changing), call, readonly=False, allow_rewrite=False)
    assert denied.denial is not None and "after it was pinned" in denied.denial

    idempotent = _Runtime(pre={"alpha": lambda args: ToolRewrite(dict(args))}, pre_mutating={"alpha": True})
    allowed = ToolGovernance(_Host()).gate_decision(_execution(tmp_path), _Snapshot(idempotent), call, readonly=False, allow_rewrite=False)
    assert allowed.denial is None
    assert allowed.call == call
    assert allowed.rewrites == ()


def _success(output: ToolOutput, *, body: object = None) -> ToolSuccess:
    return ToolSuccess(
        "tool",
        output,
        body,  # ty: ignore[invalid-argument-type]
        (),
        (Change("out.txt", "update"),),
    )


def test_post_replacements_chain_and_observe_predecessor(tmp_path: Path) -> None:
    bounds = OutputBounds()

    def replace_with(word: str) -> PostHandler:
        return lambda text, output: ToolOutputReplacement(TextOutput(word, bounds=output.bounds))

    runtime = _Runtime(post={"alpha": replace_with("one"), "beta": replace_with("two")})
    execution = _execution(tmp_path)
    result = _success(TextOutput("zero", bounds=bounds))
    updated = ToolGovernance(_Host()).post_tool_hooks(execution, _Snapshot(runtime), ToolCall("tool", {}, "c1"), result)
    assert isinstance(updated.output, TextOutput)
    assert updated.output.text == "two"
    assert updated.changes == result.changes
    assert runtime.post_observed_texts == ["zero", "one"]
    assert execution.hook_transforms == (
        HookTransform(owner="alpha", kind="replace_output"),
        HookTransform(owner="beta", kind="replace_output"),
    )


def test_post_replacement_with_changed_bounds_rejected(tmp_path: Path) -> None:
    runtime = _Runtime(post={"alpha": lambda text, output: ToolOutputReplacement(TextOutput("changed"))})
    result = _success(TextOutput("zero", bounds=OutputBounds(truncated=True)))
    updated = ToolGovernance(_Host()).post_tool_hooks(_execution(tmp_path), _Snapshot(runtime), ToolCall("tool", {}, "c1"), result)
    assert isinstance(updated.output, TextOutput)
    assert updated.output.text.startswith("zero")
    assert "[hook alpha replacement rejected: output bounds differ" in updated.output.text


def test_post_replacement_clips_coverage_but_preserves_changes(tmp_path: Path) -> None:
    from hashlib import sha256

    from voidcode.sdk.tools import ReadObservation

    runtime = _Runtime(post={"alpha": lambda text, output: ToolOutputReplacement(TextOutput("redacted", bounds=output.bounds))})
    result = ToolSuccess(
        "tool",
        TextOutput("secret-bytes"),
        OpaqueToolBody({"k": "v"}),
        (ReadObservation("note.txt", sha256(b"note").hexdigest(), (1,), 1, True, False),),
        (Change("out.txt", "update"),),
    )
    updated = ToolGovernance(_Host()).post_tool_hooks(_execution(tmp_path), _Snapshot(runtime), ToolCall("tool", {}, "c1"), result)
    assert isinstance(updated.output, TextOutput)
    assert updated.output.text == "redacted"
    # Coverage claimed the model saw those bytes; the replacement withheld them.
    assert [item.clipped for item in updated.coverage] == [True]
    assert updated.changes == result.changes
    assert updated.body is result.body
