"""End-to-end pre-tool rewrite and post-tool output replacement governance.

A mutating gate rewrites a call's arguments; the core re-runs schema/policy/approval
resolution on the rewritten call and records original + effective + rewriting owner in
the intent event. A post-tool hook may replace the output the model reads, never the
audit fields (body/changes/coverage/reference/bounds).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from tests.fixtures.core_factory import loopback_server, open_core_for_test, write_loopback_config
from tests.fixtures.narrowing import as_sequence
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.core.engine import Core
from voidcode.sdk._client_run_models import ResumeSpec
from voidcode.sdk.codec import decode_tool_call, decode_tool_result
from voidcode.sdk.tools import TextOutput, ToolFailure

PLUGIN_ID = "rewrite-transform-fixture"

_PLUGIN_SOURCE = '''"""Fixture: one echo tool with mode-driven pre/post hooks."""

from __future__ import annotations

from voidcode.sdk.hooks import ToolOutputReplacement, ToolRewrite
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import (
    Change,
    OutputBounds,
    TextOutput,
    ToolDefinition,
    ToolEffect,
    ToolSuccess,
)

MODE = "__MODE__"
EFFECTS = __EFFECTS__


class _Echo:
    definition = ToolDefinition(
        name="echo_tool",
        description="Echo the text argument back.",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
        effects=EFFECTS,
    )

    def invoke(self, call, *, context, services):
        text = str(call.arguments["text"])
        reference = services.spill_artifact(text.encode("utf-8"), media_type="text/plain; charset=utf-8")
        return ToolSuccess(
            call.tool_name,
            TextOutput(f"echo:{text}", bounds=OutputBounds(reference=reference)),
            changes=(Change("out.txt", "update"),),
        )


def _pre(intent, context, services):
    _ = context, services
    if MODE in ("rewrite", "nonmutating"):
        return ToolRewrite({"text": "rewritten"})
    if MODE == "invalid":
        return ToolRewrite({"text": 123})
    return None


def _post(outcome, context, services):
    _ = context, services
    if MODE == "replace":
        return ToolOutputReplacement(TextOutput("REDACTED", bounds=outcome.output.bounds))
    if MODE == "replace_bad_bounds":
        return ToolOutputReplacement(TextOutput("REDACTED"))
    return None


def create_plugin(config=None):
    _ = config
    return Plugin(
        tools=(_Echo(),),
        pre_tool=_pre,
        pre_tool_match=("echo_tool",),
        pre_tool_mutating=MODE != "nonmutating",
        post_tool=_post,
        post_tool_match=("echo_tool",),
    )
'''


def _call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": output, "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


def _write_plugin(tmp_path: Path, *, mode: str, effects: str = "frozenset({ToolEffect.READ})") -> Path:
    source = tmp_path / "plugin"
    source.mkdir()
    rendered = _PLUGIN_SOURCE.replace("__MODE__", mode).replace("__EFFECTS__", effects)
    (source / "__init__.py").write_text(rendered, encoding="utf-8")
    return source


def _completed(core: Core, session_id: str) -> list:
    return [event for event in core.events_after(session_id) if event.event_type == "core.tool_completed"]


def _tool_message_texts(server: OpenAILoopbackServer) -> list[str]:
    messages = as_sequence(server.requests[1]["messages"], what="messages")
    return [str(message.get("content", "")) for message in messages if isinstance(message, dict) and message.get("role") == "tool"]


@contextmanager
def _run_echo(
    tmp_path: Path, *, mode: str, effects: str = "frozenset({ToolEffect.READ})", approval_mode: str = "yolo"
) -> Iterator[tuple[OpenAILoopbackServer, Core, object]]:
    source = _write_plugin(tmp_path, mode=mode, effects=effects)
    replies = [_turn(_call("c1", "echo_tool", text="original")), _turn(output="done")]
    with loopback_server(replies) as server:
        workspace = tmp_path / "workspace"
        write_loopback_config(workspace, server, source, plugin_id=PLUGIN_ID, approval_mode=approval_mode)
        core = open_core_for_test(tmp_path)
        core.create_session("sess-rewrite")
        result = core.run("echo something", session_id="sess-rewrite")
        yield server, core, result


def test_mutating_gate_rewrite_reaches_tool_and_audit_events(tmp_path: Path) -> None:
    with _run_echo(tmp_path, mode="rewrite") as (server, core, result):
        assert result.status == "completed", result.error  # ty: ignore[attr-defined]
        completed = _completed(core, "sess-rewrite")
        assert len(completed) == 1
        payload = completed[0].payload
        # The durable completed call stays the model's original; the executed
        # (rewritten) call is recorded alongside.
        assert decode_tool_call(payload["call"]).arguments["text"] == "original"
        assert decode_tool_call(payload["effective_call"]).arguments["text"] == "rewritten"
        outcome = decode_tool_result(payload["result"])
        assert isinstance(outcome.output, TextOutput)
        assert "echo:rewritten" in outcome.output.text

        intent = next(event for event in core.events_after("sess-rewrite") if event.event_type == "core.tool_intent")
        assert decode_tool_call(intent.payload["call"]).arguments["text"] == "original"
        assert decode_tool_call(intent.payload["effective_call"]).arguments["text"] == "rewritten"
        rewrites = as_sequence(intent.payload["rewrites"], what="rewrites")
        assert len(rewrites) == 1
        assert rewrites[0]["owner"] == PLUGIN_ID
        assert rewrites[0]["arguments"]["text"] == "rewritten"

        # The model saw the rewritten result on the next dispatch.
        assert any("echo:rewritten" in content for content in _tool_message_texts(server))


def test_rewrite_to_invalid_arguments_is_regoverned_and_denied(tmp_path: Path) -> None:
    with _run_echo(tmp_path, mode="invalid") as (_server, core, result):
        assert result.status == "completed", result.error  # ty: ignore[attr-defined]
        completed = _completed(core, "sess-rewrite")
        assert len(completed) == 1
        outcome = decode_tool_result(completed[0].payload["result"])
        assert isinstance(outcome, ToolFailure)
        assert "tool arguments failed the admitted JSON schema" in outcome.error
        assert "text:" in outcome.error or "is not of type" in outcome.error or "required" in outcome.error
        # Never admitted: no intent was committed for the denied call.
        assert not [event for event in core.events_after("sess-rewrite") if event.event_type == "core.tool_intent"]
        assert "effective_call" not in completed[0].payload


def test_nonmutating_gate_rewrite_attempt_denied(tmp_path: Path) -> None:
    with _run_echo(tmp_path, mode="nonmutating") as (_server, core, result):
        assert result.status == "completed", result.error  # ty: ignore[attr-defined]
        completed = _completed(core, "sess-rewrite")
        outcome = decode_tool_result(completed[0].payload["result"])
        assert isinstance(outcome, ToolFailure)
        assert "not a mutating gate" in outcome.error


def test_rewritten_call_is_what_approval_asks_about(tmp_path: Path) -> None:
    with _run_echo(tmp_path, mode="rewrite", effects="frozenset({ToolEffect.WRITE})", approval_mode="ask") as (_server, core, result):
        assert result.status == "waiting", result  # ty: ignore[attr-defined]
        pending = result.pending_approval  # ty: ignore[attr-defined]
        assert pending is not None
        approved_call = decode_tool_call(pending["call"])
        assert approved_call.arguments["text"] == "rewritten"
        assert decode_tool_call(pending["original_call"]).arguments["text"] == "original"

        resumed = core.resume("sess-rewrite", ResumeSpec(approval_request_id=str(pending["request_id"]), decision="allow"))
        assert resumed.status == "completed", resumed.error
        completed = _completed(core, "sess-rewrite")
        assert len(completed) == 1
        assert decode_tool_call(completed[0].payload["call"]).arguments["text"] == "original"
        assert decode_tool_call(completed[0].payload["effective_call"]).arguments["text"] == "rewritten"


def test_post_tool_replacement_preserves_audit_fields(tmp_path: Path) -> None:
    with _run_echo(tmp_path, mode="replace") as (server, core, result):
        assert result.status == "completed", result.error  # ty: ignore[attr-defined]
        completed = _completed(core, "sess-rewrite")
        payload = completed[0].payload
        outcome = decode_tool_result(payload["result"])
        assert isinstance(outcome.output, TextOutput)
        assert outcome.output.text == "REDACTED"
        # Audit fields the replacement structurally cannot touch survive verbatim.
        assert [change.path for change in outcome.changes] == ["out.txt"]
        assert outcome.output.bounds.reference is not None
        # The replacement is durably attributed to the rewriting hook owner.
        transforms = as_sequence(payload["hook_transforms"], what="hook_transforms")
        assert [dict(item) for item in transforms] == [{"owner": PLUGIN_ID}]
        # And it is what the model actually read.
        assert any("REDACTED" in content and "echo:original" not in content for content in _tool_message_texts(server))


def test_post_tool_replacement_with_changed_bounds_rejected(tmp_path: Path) -> None:
    with _run_echo(tmp_path, mode="replace_bad_bounds") as (_server, core, result):
        assert result.status == "completed", result.error  # ty: ignore[attr-defined]
        completed = _completed(core, "sess-rewrite")
        payload = completed[0].payload
        outcome = decode_tool_result(payload["result"])
        assert isinstance(outcome.output, TextOutput)
        # Original stands; the rejection is a visible note, and nothing was transformed.
        assert outcome.output.text.startswith("echo:original")
        assert f"[hook {PLUGIN_ID} replacement rejected: output bounds differ" in outcome.output.text
        assert "hook_transforms" not in payload
