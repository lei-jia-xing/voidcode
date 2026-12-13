"""Tests for Core decision extraction, typed boundary decoders, and exception convergence."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from voidcode.core.engine.run_coordinator import (
    ResumedApprovalDecision,
    ResumedApprovalOutcomeKind,
    approval_binding_changed,
    decide_resumed_approval,
)
from voidcode.core.events import EventType
from voidcode.core.execution import ApprovalRequestPayload, ToolIntentPayload
from voidcode.core.plugins import EffectiveTool
from voidcode.core.storage.store import SqliteStore, StoredEvent
from voidcode.plugins.eval import (
    _PROTOCOL,
    EvalNamespacesState,
    EvalReadyFrame,
    EvalResultFrame,
    EvalToolCallFrame,
    _decode_worker_frame,
)
from voidcode.plugins.eval import (
    _worker as eval_worker,
)
from voidcode.plugins.hooks.hook_executor import HookExecutionEvent, HookExecutionOutcome
from voidcode.plugins.hooks.hooks_plugin import _cancel_reason, _declared_texts
from voidcode.sdk.codec import encode_tool_call
from voidcode.sdk.tools import ToolCall, ToolDefinition


def test_approval_and_intent_boundary_decoders() -> None:
    call = ToolCall("edit", {"path": "a.py"}, "call-1")
    approval_event = StoredEvent(
        "s1",
        3,
        "run-1",
        EventType.APPROVAL_REQUESTED,
        "core",
        "tool",
        "rev-1",
        {
            "request_id": "req-1",
            "batch_sequence": 2,
            "call": encode_tool_call(call),
            "definition_digest": "deg-1",
            "target_id": "tgt-1",
        },
    )
    decoded_approval = ApprovalRequestPayload.from_event(approval_event)
    assert decoded_approval.request_id == "req-1"
    assert decoded_approval.batch_sequence == 2
    assert decoded_approval.definition_digest == "deg-1"
    assert decoded_approval.target_id == "tgt-1"
    assert decoded_approval.matches_call(2, call) is True
    assert decoded_approval.matches_call(1, call) is False

    bad_approval = StoredEvent("s1", 3, "run-1", EventType.APPROVAL_REQUESTED, "core", "tool", "rev-1", {"request_id": ""})
    with pytest.raises(ValueError, match="request identity"):
        ApprovalRequestPayload.from_event(bad_approval)

    intent_event = StoredEvent(
        "s1",
        4,
        "run-1",
        EventType.TOOL_INTENT,
        "core",
        "tool",
        "rev-1",
        {"batch_sequence": 2, "call": encode_tool_call(call), "replay_policy": "never"},
    )
    decoded_intent = ToolIntentPayload.from_event(intent_event)
    assert decoded_intent.replay_policy == "never"
    assert decoded_intent.matches_call(2, call) is True

    bad_intent = StoredEvent(
        "s1",
        4,
        "run-1",
        EventType.TOOL_INTENT,
        "core",
        "tool",
        "rev-1",
        {"batch_sequence": 2, "call": encode_tool_call(call), "replay_policy": 123},
    )
    with pytest.raises(ValueError, match="replay policy"):
        ToolIntentPayload.from_event(bad_intent)


def test_decide_resumed_approval_and_binding_check() -> None:
    definition = ToolDefinition(name="edit", description="edit")
    binding = EffectiveTool(definition, None, "files", "t1")
    approval = ApprovalRequestPayload(
        request_id="r1",
        batch_sequence=1,
        encoded_call=encode_tool_call(ToolCall("edit", {}, "c1")),
        definition_digest=binding.digest,
        target_id="t1",
    )
    assert approval_binding_changed(approval, binding) is False
    assert approval_binding_changed(approval, EffectiveTool(ToolDefinition(name="edit", description="changed"), None, "files", "t1")) is True
    assert approval_binding_changed(approval, EffectiveTool(definition, None, "files", "t2")) is True

    assert decide_resumed_approval(
        decision="deny",
        reason="unsafe",
        binding_changed=False,
        in_visible_scope=True,
        static_denial=None,
        gate_denial=None,
    ) == ResumedApprovalDecision(ResumedApprovalOutcomeKind.FAILURE, "user denied this invocation: unsafe")

    assert decide_resumed_approval(
        decision="allow",
        reason=None,
        binding_changed=True,
        in_visible_scope=True,
        static_denial=None,
        gate_denial=None,
    ) == ResumedApprovalDecision(ResumedApprovalOutcomeKind.FAILURE, "approved tool binding changed before dispatch")

    assert decide_resumed_approval(
        decision="allow",
        reason=None,
        binding_changed=False,
        in_visible_scope=False,
        static_denial=None,
        gate_denial=None,
    ) == ResumedApprovalDecision(ResumedApprovalOutcomeKind.FAILURE, "tool is outside the current or captured origin scope")

    assert decide_resumed_approval(
        decision="allow",
        reason=None,
        binding_changed=False,
        in_visible_scope=True,
        static_denial="read-only denies write",
        gate_denial="ignored gate",
    ) == ResumedApprovalDecision(ResumedApprovalOutcomeKind.FAILURE, "read-only denies write")

    assert decide_resumed_approval(
        decision="allow",
        reason=None,
        binding_changed=False,
        in_visible_scope=True,
        static_denial=None,
        gate_denial=None,
    ) == ResumedApprovalDecision(ResumedApprovalOutcomeKind.INVOKE, None)


def test_eval_state_and_worker_frame_boundary_decoding(monkeypatch: pytest.MonkeyPatch) -> None:
    assert EvalNamespacesState.from_state(None) == EvalNamespacesState({})
    decoded = EvalNamespacesState.from_state({"namespaces": {"default": {"x": 1}}})
    assert decoded.namespaces == {"default": {"x": 1}}

    with pytest.raises(ValueError, match="malformed namespaces"):
        EvalNamespacesState.from_state({"namespaces": []})

    assert isinstance(_decode_worker_frame({"protocol": _PROTOCOL, "type": "ready"}), EvalReadyFrame)
    tc = _decode_worker_frame({"protocol": _PROTOCOL, "type": "tool_call", "tool_name": "read", "arguments": {"path": "a.py"}, "namespace": {"x": 1}})
    assert tc == EvalToolCallFrame(tool_name="read", arguments={"path": "a.py"}, namespace={"x": 1})

    res = _decode_worker_frame(
        {
            "protocol": _PROTOCOL,
            "type": "done",
            "namespace": {},
            "volatile_names": ["fn", 123],
            "stdout": "ok",
            "stderr": "",
            "stdout_truncated": True,
            "stderr_truncated": False,
        }
    )
    assert res == EvalResultFrame(
        kind="done",
        namespace={},
        volatile_names=("fn",),
        stdout="ok",
        stderr="",
        stdout_truncated=True,
        stderr_truncated=False,
        error=None,
    )

    with pytest.raises(ValueError, match="state bad"):
        _decode_worker_frame({"protocol": _PROTOCOL, "type": "done", "state_error": "state bad", "namespace": {}})

    # Worker request decoder rejects unknown ops at read boundary.
    monkeypatch.setattr(eval_worker, "_PROTOCOL_INPUT", io.BytesIO(b'{"op":"unknown"}\n'))
    with pytest.raises(ValueError, match="unknown eval protocol operation"):
        eval_worker._read_frame()

    monkeypatch.setattr(
        eval_worker, "_PROTOCOL_INPUT", io.BytesIO(json.dumps({"op": "run", "cell_source": "1+1", "namespace": {"a": 2}}).encode() + b"\n")
    )
    req = eval_worker._read_frame()
    assert isinstance(req, eval_worker._RunRequest) and req.cell_source == "1+1" and req.namespace == {"a": 2}


def test_hooks_event_typed_fields_and_session_meta_narrow_json_handling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = HookExecutionOutcome(
        events=(
            HookExecutionEvent(payload={}, action="continue", guidance="keep checking"),
            HookExecutionEvent(payload={}, action="cancel", diagnostic="blocked here", guidance="do not retry"),
        ),
        action="cancel",
    )
    assert _declared_texts(outcome, "guidance") == ["keep checking", "do not retry"]
    assert _cancel_reason(outcome, default="fallback") == "blocked here"

    with SqliteStore(tmp_path / "voidcode.db") as store:
        rev = store.put_revision({"marker": "p1"})
        store.record_workspace_revision(str(tmp_path), rev)
        store.create_session("s1", str(tmp_path), rev)
        with store._connection:
            store._connection.execute(
                "INSERT INTO session_events "
                "(session_id, sequence, run_id, event_type, source, actor, revision_id, payload_json, payload_bytes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("s1", 1, "r1", EventType.USER_MESSAGE, "client", "user", rev, "[]", 2),
            )
        row = store.session_row("s1")
        assert row.summary is None
        assert isinstance(row.created_at, int) and isinstance(row.updated_at, int)

        def _raise_json_err(_raw: str) -> object:
            raise json.JSONDecodeError("bad", _raw, 0)

        monkeypatch.setattr("voidcode.core.storage.session_queries.json.loads", _raise_json_err)
        assert store.session_row("s1").summary is None

        def _raise_runtime(_raw: str) -> object:
            raise RuntimeError("unexpected decode bug")

        monkeypatch.setattr("voidcode.core.storage.session_queries.json.loads", _raise_runtime)
        with pytest.raises(RuntimeError, match="unexpected decode bug"):
            store.session_row("s1")
