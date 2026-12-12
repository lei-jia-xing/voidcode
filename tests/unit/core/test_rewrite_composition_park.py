"""C2 regression: a rewritten composition park binds the original call."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from voidcode.core.cancellation import Cancellation
from voidcode.core.engine._tool_suspension import park_suspended_tool
from voidcode.core.execution import RewriteStep, _Cursor, _Execution
from voidcode.core.plugins import EffectiveTool, ToolSuspension
from voidcode.core.plugins._contracts import FrozenStaged
from voidcode.core.storage.store import SessionRecord, SessionStatus
from voidcode.sdk.codec import encode_tool_call
from voidcode.sdk.foreground import CompositionDraft, SuspendComposition
from voidcode.sdk.tools import ToolCall, ToolDefinition, ToolEffect


class _Host:
    revision_id = "rev"

    def now_ms(self) -> int:
        return 1_700_000_000_000

    def __init__(self) -> None:
        self.captured: dict[str, Any] = {}

    @property
    def commit_pipeline(self):
        return self

    def commit(self, execution: _Execution, status: SessionStatus, kind: object, *events: object, **kwargs: Any) -> tuple:
        _ = execution, status, kind, events
        self.captured = kwargs
        return ()

    def result(self, execution: _Execution, **kwargs: Any) -> str:
        _ = execution, kwargs
        return "parked"


def test_composition_park_action_binds_original_call(tmp_path: Path) -> None:
    definition = ToolDefinition(
        name="eval_tool",
        description="Eval.",
        effects=frozenset({ToolEffect.EXECUTE}),
    )
    effective = EffectiveTool(definition=definition, tool=None, owner="fixture", target_id="eval_tool", digest="d0")
    cursor = _Cursor()
    cursor.intent_sequence = 7
    cursor.root_id = "root-1"
    execution = _Execution(
        SessionRecord("sess-unit", str(tmp_path), SessionStatus.RUNNING, "rev", "run", 1, 0),
        cursor,
        [],
        "run",
    )
    host = _Host()
    suspension = ToolSuspension(
        SuspendComposition(CompositionDraft(action="run", payload={"k": 1})),
        FrozenStaged(),
    )
    original = ToolCall("eval_tool", {"text": "original"}, "c1")
    rewritten = ToolCall("eval_tool", {"text": "rewritten"}, "c1")
    outcome = park_suspended_tool(
        host,  # ty: ignore[invalid-argument-type]
        execution,
        rewritten,
        effective,
        suspension,
        Cancellation(),
        origin_visible_tools=("eval_tool",),
        origin_readonly=False,
        original_call=original,
        rewrites=(RewriteStep(owner="fixture", arguments={"text": "rewritten"}),),
    )
    assert outcome == "parked"
    staged = host.captured["staged_continuations"]
    assert len(staged) == 1
    action = staged[0].payload["action"]
    # The background driver validates action.call against the intent's original
    # call; binding the effective call here would StoreConflict the composition.
    assert action["call"] == encode_tool_call(original)
    assert action["effective_call"] == encode_tool_call(rewritten)
    assert [dict(step) for step in action["rewrites"]] == [{"owner": "fixture", "arguments": {"text": "rewritten"}}]
