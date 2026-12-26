"""Real-Core regressions for model-initiated persistent ask (Contract B)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import textwrap
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any
from uuid import uuid4

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.narrowing import as_mapping, at_path
from tests.fixtures.polling import wait_for
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import open_core
from voidcode.client import Client, RunHandle
from voidcode.config import dumps_toml
from voidcode.core.engine import Core, CoreResult
from voidcode.core.events import EventType
from voidcode.core.storage.store import CheckpointKind, ContinuationStatus, SessionStatus
from voidcode.sdk import ClientError
from voidcode.sdk._ask_models import AskRequest
from voidcode.sdk._ask_validation import (
    AskError,
    AskValidationError,
)
from voidcode.sdk._client_run_models import ResumeSpec
from voidcode.sdk.codec import decode_tool_result
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.tools import TextOutput, ToolCall, ToolFailure, ToolSuccess
from voidcode.transport.server import read_server_handoff

PLUGIN_ID = "ask-fixture"

_PLUGIN_CODE = """
from __future__ import annotations

from voidcode.sdk._ask_models import AskMultiSelect, AskRequestDraft
from voidcode.sdk._ask_validation import SuspendAsk
from voidcode.sdk.arguments import JsonArguments
from voidcode.sdk.commands import command, CommandResult
from voidcode.sdk.foreground import CompositionDraft
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import tool, TextOutput, ToolEffect, ToolFailure, ToolSuccess
from voidcode.sdk.views import ChoiceOption, FormField


def _question(raw):
    kind = raw.get("kind", "field")
    if kind == "multi":
        return AskMultiSelect(
            name=raw["name"],
            label=raw.get("label", raw["name"]),
            options=tuple(ChoiceOption(id=item["id"], label=item.get("label", item["id"])) for item in raw["options"]),
            required=bool(raw.get("required", True)),
            min_selections=int(raw.get("min_selections", 0)),
            max_selections=raw.get("max_selections"),
        )
    if kind != "field":
        raise ValueError(f"unknown question kind: {kind!r}")
    return FormField(
        name=raw["name"],
        label=raw.get("label", raw["name"]),
        field_type=raw.get("field_type", "text"),
        required=bool(raw.get("required", True)),
    )


def _draft(arguments):
    return AskRequestDraft(
        title=str(arguments.get("title", "Untitled ask")),
        questions=tuple(_question(raw) for raw in arguments.get("questions", ())),
        timeout_ms=arguments.get("timeout_ms"),
    )


@tool(name="ask_probe", description="ask fixture", effects=frozenset({ToolEffect.SESSION}), args=JsonArguments({}))
def ask_probe(args, *, context, services):
    services.suspend_for_ask(_draft(args))
    raise AssertionError("suspend_for_ask returned")


@tool(name="ask_twice", description="double suspend", effects={ToolEffect.SESSION}, args=JsonArguments({}))
def ask_twice(args, *, context, services):
    try:
        services.suspend_for_ask(_draft(args))
    except SuspendAsk:
        services.suspend_for_ask(_draft(args))
    raise AssertionError("second suspend_for_ask returned")


@tool(name="swallow_ask", description="swallowed suspend", effects={ToolEffect.SESSION}, args=JsonArguments({}))
def swallow_ask(args, *, context, services):
    if args.get("raise_directly"):
        raise SuspendAsk(_draft(args))
    try:
        services.suspend_for_ask(_draft(args))
    except SuspendAsk:
        if args.get("raise_replacement"):
            raise SuspendAsk(_draft(args)) from None
        return ToolSuccess("swallow_ask", TextOutput("swallowed"))
    raise AssertionError("suspend_for_ask returned")


@tool(name="compose_probe", description="composition probe", effects={ToolEffect.EXECUTE}, args=JsonArguments({}))
def compose_probe(args, *, context, services):
    allowlist = args.get("tool_allowlist")
    if allowlist is not None and not isinstance(allowlist, (list, tuple)):
        return ToolFailure("compose_probe", "tool_allowlist must be a list or tuple")
    action = (
        "hold"
        if args.get("hold")
        else "call_write"
        if args.get("call_write")
        else "call_hidden"
        if args.get("call_hidden")
        else "complete"
    )
    draft = CompositionDraft(
        action=action,
        tool_allowlist=None if allowlist is None else tuple(allowlist),
    )
    services.suspend_foreground_composition(draft)
    raise AssertionError("suspend_foreground_composition returned")


@tool(name="hidden_probe", description="nested tool probe", effects={ToolEffect.READ}, args=JsonArguments({}))
def hidden_probe(args, *, context, services):
    return ToolSuccess("hidden_probe", TextOutput("nested tool ran"))


def _composition_driver(context):
    from time import sleep

    action = context.draft.action
    if action == "hold":
        sleep(0.5)
        context.stage_terminal(ToolSuccess("compose_probe", TextOutput("driver completed")), for_tool="compose_probe")
        return
    if action not in ("call_hidden", "call_write"):
        context.stage_terminal(ToolSuccess("compose_probe", TextOutput("driver completed")), for_tool="compose_probe")
        return
    sleep(0.1)
    tool_name = "write_probe" if action == "call_write" else "hidden_probe"
    try:
        receipt = context.invoke(lambda ctx, services: services.invoke_tool(tool_name, {}, expected_revision=ctx.revision_id))
        awaited = context.wait_tool(receipt)
        if awaited.status == "completed" and isinstance(awaited.result, ToolSuccess):
            result = ToolSuccess("compose_probe", TextOutput("nested tool succeeded"))
        else:
            reason = "nested tool returned no result" if awaited.result is None else getattr(awaited.result, "error", "nested tool failed")
            result = ToolFailure("compose_probe", reason)
    except Exception as exc:
        result = ToolFailure("compose_probe", f"{type(exc).__name__}: {exc}")
    context.stage_terminal(result, for_tool="compose_probe")


@tool(name="write_probe", description="approval probe", effects=frozenset({ToolEffect.WRITE}), args=JsonArguments({}))
def write_probe(args, *, context, services):
    return ToolSuccess("write_probe", TextOutput("wrote"))


@command(name="ask_suspend_cmd", description="suspend from command", args=JsonArguments({}))
def ask_suspend_command(args, *, invocation, services):
    draft = AskRequestDraft(title="cmd", questions=(FormField(name="q", label="Q"),))
    services.suspend_for_ask(draft)
    return CommandResult(status="ok", output="unreachable")


def create_plugin(config):
    return Plugin(
        tools=(ask_probe, ask_twice, swallow_ask, compose_probe, hidden_probe, write_probe),
        commands=(ask_suspend_command,),
        foreground_composition=_composition_driver,
    )
"""

_HOOK_PLUGIN_CODE = """
from __future__ import annotations

from voidcode.sdk._ask_models import AskRequestDraft
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.views import FormField


def _hook(lifecycle, context, services):
    services.suspend_for_ask(AskRequestDraft(title="hook", questions=(FormField(name="q", label="Q"),)))
    return None


def create_plugin(config):
    return Plugin(run_start=_hook)
"""


def _call(identity: str, tool_name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": tool_name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(message={"role": "assistant", "content": output, "tool_calls": list(calls)}, finish="tool_calls" if calls else "stop")


def _configure(tmp_path: Path, server: OpenAILoopbackServer, *, approval: str = "yolo", plugin_code: str = _PLUGIN_CODE) -> Path:
    source = tmp_path / "plugin"
    source.mkdir(parents=True, exist_ok=True)
    (source / "__init__.py").write_text(plugin_code, encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": "endpoint/exact-model"},
                "policy": {"approval_mode": approval, "read_only": False},
                "providers": {"endpoint": {"api_key": "ask-fixture-secret", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                "plugins": {"files": {"enabled": False}, PLUGIN_ID: {"path": str(source)}},
            }
        ),
        encoding="utf-8",
    )
    return workspace


def _open(tmp_path: Path) -> Core:
    return open_core(tmp_path / "workspace", state_dir=tmp_path / "state")


def _questions(tag: str) -> list[dict[str, object]]:
    return [
        {"kind": "field", "name": "q1", "label": f"First {tag}", "field_type": "text", "required": True},
        {"kind": "field", "name": "n", "label": f"Count {tag}", "field_type": "integer", "required": True},
        {
            "kind": "multi",
            "name": "tags",
            "label": f"Tags {tag}",
            "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
            "required": True,
            "min_selections": 1,
        },
    ]


def _payload(event: object) -> Mapping[str, object]:
    payload = getattr(event, "payload", None)
    assert isinstance(payload, Mapping), payload
    return payload


def _completions(core: Core, session_id: str) -> list[Any]:
    return [event for event in core.store.events(session_id) if event.event_type == EventType.TOOL_COMPLETED and not _payload(event).get("deferred")]


def test_ask_park_answer_adopts_typed_body_and_continues(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "ask_probe", title="Pick", questions=_questions("one")), output=None), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("ask me", session_id="s")
            assert parked.status == "waiting", parked
            assert parked.pending_ask is not None
            request_id = str(at_path(parked.pending_ask, "request", "request_id"))
            assert at_path(parked.as_payload(), "pending_ask", "request", "request_id") == request_id
            requested = [event for event in core.store.events("s") if event.event_type == EventType.ASK_REQUESTED]
            assert len(requested) == 1
            checkpoint = core.store.checkpoint("s")
            assert checkpoint is not None and checkpoint.kind == "ready"
            assert as_mapping(checkpoint.payload)["ask_sequence"] == requested[0].sequence
            assert as_mapping(checkpoint.payload)["ask_request_id"] == request_id
            answered = core.answer_ask("s", request_id, {"q1": "hello", "n": 3, "tags": ["a", "b"]}, expected_revision=core.revision_id)
            assert answered.status == "completed", answered
            done = _completions(core, "s")
            assert len(done) == 1
            ask_answered = [event for event in core.store.events("s") if event.event_type == EventType.ASK_ANSWERED]
            assert len(ask_answered) == 1
            assert ask_answered[0].sequence < done[0].sequence
            result = decode_tool_result(as_mapping(_payload(done[0])["result"]))
            assert isinstance(result, ToolSuccess)
            assert result.body is not None
            assert result.body.as_payload() == {"answers": {"q1": "hello", "n": 3, "tags": ["a", "b"]}, "status": "answered"}
            assert isinstance(result.output, TextOutput)
            assert "First one: hello" in result.output.text and "Count one: 3" in result.output.text and "Tags one:" in result.output.text
            intents = [
                event
                for event in core.store.events("s")
                if event.event_type == EventType.TOOL_INTENT and as_mapping(_payload(event)["call"])["tool_name"] == "ask_probe"
            ]
            assert len(intents) == 1
            cleared = core.store.checkpoint("s")
            assert cleared is not None
            assert as_mapping(cleared.payload)["ask_sequence"] is None and as_mapping(cleared.payload)["ask_request_id"] is None


def test_ask_cancel_adopts_failure_and_continues(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "ask_probe", title="Pick", questions=_questions("one"))), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("ask me", session_id="s")
            assert parked.status == "waiting"
            request_id = str(at_path(parked.pending_ask, "request", "request_id"))
            cancelled = core.cancel_ask("s", request_id, expected_revision=core.revision_id)
            assert cancelled.status == "completed", cancelled
            done = _completions(core, "s")
            assert len(done) == 1
            result = decode_tool_result(as_mapping(_payload(done[0])["result"]))
            assert isinstance(result, ToolFailure) and "cancelled by the user" in result.error
            answered = [event for event in core.store.events("s") if event.event_type == EventType.ASK_ANSWERED]
            assert len(answered) == 1 and _payload(answered[0])["status"] == "cancelled"


def test_ask_double_answer_refused(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "ask_probe", title="Pick", questions=_questions("one"))), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("ask me", session_id="s")
            request_id = str(at_path(parked.pending_ask, "request", "request_id"))
            core.answer_ask("s", request_id, {"q1": "hello", "n": 3, "tags": ["a"]}, expected_revision=core.revision_id)
            with pytest.raises(AskError, match="already answered"):
                core.answer_ask("s", request_id, {"q1": "again", "n": 4, "tags": ["b"]}, expected_revision=core.revision_id)
            with pytest.raises(AskError, match="already answered"):
                core.cancel_ask("s", request_id, expected_revision=core.revision_id)
            assert len([event for event in core.store.events("s") if event.event_type == EventType.ASK_ANSWERED]) == 1


def test_ask_unknown_request_refused(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "ask_probe", title="Pick", questions=_questions("one"))), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("ask me", session_id="s")
            request_id = str(at_path(parked.pending_ask, "request", "request_id"))
            with pytest.raises(AskError, match="not the live parked ask"):
                core.answer_ask("s", "nope", {"q1": "x", "n": 1, "tags": ["a"]}, expected_revision=core.revision_id)
            with pytest.raises(ValueError, match="stale"):
                core.answer_ask("s", request_id, {"q1": "x", "n": 1, "tags": ["a"]}, expected_revision="deadbeef")
            done = core.answer_ask("s", request_id, {"q1": "x", "n": 1, "tags": ["a"]}, expected_revision=core.revision_id)
            assert done.status == "completed"


def test_ask_validation_failure_keeps_park(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "ask_probe", title="Pick", questions=_questions("one"))), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("ask me", session_id="s")
            request_id = str(at_path(parked.pending_ask, "request", "request_id"))
            with pytest.raises(AskValidationError):
                core.answer_ask("s", request_id, {"q1": "", "n": "abc", "tags": []}, expected_revision=core.revision_id)
            assert core.session("s").status == "waiting"
            assert len([event for event in core.store.events("s") if event.event_type == EventType.ASK_ANSWERED]) == 0
            done = core.answer_ask("s", request_id, {"q1": "ok", "n": 1, "tags": ["a"]}, expected_revision=core.revision_id)
            assert done.status == "completed"


def test_ask_expiry_sweep_settles_typed_failure(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "ask_probe", title="Pick", questions=_questions("one"), timeout_ms=50)), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("ask me", session_id="s")
            assert parked.status == "waiting"
            request_id = str(at_path(parked.pending_ask, "request", "request_id"))
            time.sleep(0.15)
            core.sweep_expired_asks()
            answered = [event for event in core.store.events("s") if event.event_type == EventType.ASK_ANSWERED]
            assert len(answered) == 1 and _payload(answered[0])["status"] == "expired"
            assert _payload(answered[0])["request_id"] == request_id
            done = _completions(core, "s")
            assert len(done) == 1
            result = decode_tool_result(as_mapping(_payload(done[0])["result"]))
            assert isinstance(result, ToolFailure) and "expired without an answer" in result.error
            assert core.session("s").status == "completed"
            with pytest.raises(AskError, match="expir"):
                core.answer_ask("s", request_id, {"q1": "late", "n": 1, "tags": ["a"]}, expected_revision=core.revision_id)


def test_ask_late_answer_enforces_expiry(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "ask_probe", title="Pick", questions=_questions("one"), timeout_ms=50)), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("ask me", session_id="s")
            request_id = str(at_path(parked.pending_ask, "request", "request_id"))
            time.sleep(0.15)
            with pytest.raises(AskError, match="expir"):
                core.answer_ask("s", request_id, {"q1": "late", "n": 1, "tags": ["a"]}, expected_revision=core.revision_id)
            answered = [event for event in core.store.events("s") if event.event_type == EventType.ASK_ANSWERED]
            assert len(answered) == 1 and _payload(answered[0])["status"] == "expired"
            assert core.session("s").status == "completed"


def test_ask_unattended_refused_no_park(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "ask_probe", title="Pick", questions=_questions("one"))), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            result = core.run("ask me", session_id="s", interaction="unattended")
            assert result.status == "completed", result
            assert result.pending_ask is None and "pending_ask" not in result.as_payload()
            assert len([event for event in core.store.events("s") if event.event_type == EventType.ASK_REQUESTED]) == 0
            done = _completions(core, "s")
            assert len(done) == 1
            outcome = decode_tool_result(as_mapping(_payload(done[0])["result"]))
            assert isinstance(outcome, ToolFailure) and "unsupported while unattended" in outcome.error


def test_approval_unattended_refused_run_continues(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "write_probe")), _turn(output="done")]) as server:
        _configure(tmp_path, server, approval="ask")
        with _open(tmp_path) as core:
            core.create_session("s")
            result = core.run("write it", session_id="s", interaction="unattended")
            assert result.status == "completed", result
            assert len([event for event in core.store.events("s") if event.event_type == EventType.APPROVAL_REQUESTED]) == 0
            done = _completions(core, "s")
            assert len(done) == 1
            outcome = decode_tool_result(as_mapping(_payload(done[0])["result"]))
            assert isinstance(outcome, ToolFailure) and "approval is unsupported while unattended" in outcome.error


def test_resume_interaction_overrides_mode(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "write_probe"), _call("c2", "write_probe")), _turn(output="done")]) as server:
        _configure(tmp_path, server, approval="ask")
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("write twice", session_id="s")
            assert parked.status == "waiting"
            approvals = [event for event in core.store.events("s") if event.event_type == EventType.APPROVAL_REQUESTED]
            assert len(approvals) == 1
            resumed = core.resume(
                "s",
                ResumeSpec(
                    approval_request_id=str(_payload(approvals[0])["request_id"]),
                    decision="allow",
                    interaction="unattended",
                ),
            )
            assert resumed.status == "completed", resumed
            approvals = [event for event in core.store.events("s") if event.event_type == EventType.APPROVAL_REQUESTED]
            assert len(approvals) == 1
            done = _completions(core, "s")
            assert len(done) == 2
            first = decode_tool_result(as_mapping(_payload(done[0])["result"]))
            second = decode_tool_result(as_mapping(_payload(done[1])["result"]))
            assert isinstance(first, ToolSuccess)
            assert isinstance(second, ToolFailure) and "approval is unsupported while unattended" in second.error


def test_ask_sequential_parks_resolve_in_order(tmp_path: Path) -> None:
    with loopback_server(
        [
            _turn(
                _call("c1", "ask_probe", title="First", questions=_questions("one")),
                _call("c2", "ask_probe", title="Second", questions=_questions("two")),
            ),
            _turn(output="done"),
        ]
    ) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("ask twice", session_id="s")
            assert parked.status == "waiting"
            first_id = str(at_path(parked.pending_ask, "request", "request_id"))
            assert str(at_path(parked.pending_ask, "request", "title")) == "First"
            again = core.answer_ask("s", first_id, {"q1": "one", "n": 1, "tags": ["a"]}, expected_revision=core.revision_id)
            assert again.status == "waiting"
            assert again.pending_ask is not None
            second_id = str(at_path(again.pending_ask, "request", "request_id"))
            assert second_id != first_id
            assert str(at_path(again.pending_ask, "request", "title")) == "Second"
            done = core.answer_ask("s", second_id, {"q1": "two", "n": 2, "tags": ["b"]}, expected_revision=core.revision_id)
            assert done.status == "completed", done
            assert len(_completions(core, "s")) == 2


def test_ask_second_suspend_while_parked_refused(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "ask_probe", title="Pick", questions=_questions("one"))), _turn(output="done")]) as server:
        workspace = _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("ask me", session_id="s")
            assert parked.status == "waiting"
            context = ToolContext(
                workspace=workspace,
                session_id="s",
                run_id=uuid4().hex,
                invocation_id=uuid4().hex,
                revision_id=core.revision_id,
                actor="model",
            )
            outcome = core.plugin_runtime.invoke(
                ToolCall("ask_probe", {"title": "Second", "questions": _questions("two")}),
                context=context,
                readonly=False,
            )
            assert isinstance(outcome.result, ToolFailure) and "AskAlreadyParked" in outcome.result.error
            assert len([event for event in core.store.events("s") if event.event_type == EventType.ASK_REQUESTED]) == 1
            request_id = str(at_path(parked.pending_ask, "request", "request_id"))
            done = core.answer_ask("s", request_id, {"q1": "x", "n": 1, "tags": ["a"]}, expected_revision=core.revision_id)
            assert done.status == "completed"


def test_ask_second_stage_on_lease_refused(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "ask_twice", title="Pick", questions=_questions("one"))), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            result = core.run("ask twice", session_id="s")
            assert result.status == "completed", result
            assert len([event for event in core.store.events("s") if event.event_type == EventType.ASK_REQUESTED]) == 0
            done = _completions(core, "s")
            assert len(done) == 1
            outcome = decode_tool_result(as_mapping(_payload(done[0])["result"]))
            assert isinstance(outcome, ToolFailure) and "AskAlreadyParked" in outcome.error


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({}, "swallowed"),
        ({"raise_directly": True}, "suspension must be staged through PluginServices"),
        ({"raise_replacement": True}, "suspension must be staged through PluginServices"),
    ],
)
def test_ask_requires_the_suspension_staged_by_its_service(tmp_path: Path, arguments: dict[str, bool], error: str) -> None:
    with loopback_server([_turn(_call("c1", "swallow_ask", title="Pick", questions=_questions("one"), **arguments)), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            result = core.run("swallow", session_id="s")
            assert result.status == "completed", result
            assert len([event for event in core.store.events("s") if event.event_type == EventType.ASK_REQUESTED]) == 0
            done = _completions(core, "s")
            assert len(done) == 1
            outcome = decode_tool_result(as_mapping(_payload(done[0])["result"]))
            assert isinstance(outcome, ToolFailure) and error in outcome.error


def test_composition_suspend_parks_and_adopts_driver_result(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "compose_probe")), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("compose", session_id="s")
            assert parked.status == "waiting", parked
            assert parked.pending_composition is not None
            assert parked.as_payload()["pending_composition"] is not None
            wait_for(
                lambda: any(event.event_type == EventType.COMPOSITION_SETTLED for event in core.store.events("s")),
                what="foreground composition terminal event",
            )
            wait_for(
                lambda: len(_completions(core, "s")) == 1,
                what="foreground composition tool completion",
            )
            requested = [event for event in core.store.events("s") if event.event_type == EventType.COMPOSITION_REQUESTED]
            settled = [event for event in core.store.events("s") if event.event_type == EventType.COMPOSITION_SETTLED]
            assert len(requested) == len(settled) == 1
            outcome = decode_tool_result(_completions(core, "s")[0].payload["result"])
            assert isinstance(outcome, ToolSuccess) and isinstance(outcome.output, TextOutput)
            assert outcome.output.text == "driver completed"


def test_await_foreground_composition_waits_for_final_resumed_result(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "compose_probe")), _turn(output="final after eval")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("compose", session_id="s")
            assert parked.status == "waiting" and parked.pending_composition is not None
            settled = core.await_foreground_composition(parked)
            assert settled.status == "completed", settled
            assert settled.output == "final after eval"
            assert settled.pending_composition is None


def test_await_result_retries_when_session_resumes_between_checks() -> None:
    from types import SimpleNamespace

    from voidcode.core.engine.foreground_composition import ForegroundCompositionManager

    waiting_session = SimpleNamespace(status=SessionStatus.WAITING, run_id="r1")
    running_session = SimpleNamespace(status=SessionStatus.RUNNING, run_id="r1")
    done_session = SimpleNamespace(session_id="s", status=SessionStatus.COMPLETED, run_id="r1", last_event_sequence=0)
    waiting_cp = SimpleNamespace(kind=CheckpointKind.APPROVAL_WAIT, payload={"composition_id": "comp-1"})
    done_cp = SimpleNamespace(kind=CheckpointKind.TERMINAL, payload={})
    # First read sees WAITING; second read (after has_active_workers=False) sees RUNNING;
    # next loop sees COMPLETED.
    sessions = iter([waiting_session, running_session, done_session, done_session])
    checkpoints = iter([waiting_cp, waiting_cp, done_cp, done_cp])
    store = SimpleNamespace(
        session=lambda _sid: next(sessions),
        checkpoint=lambda _sid: next(checkpoints),
        background_action=lambda _cid: SimpleNamespace(status=ContinuationStatus.COMPLETED),
        events=lambda _sid: (),
    )
    host = SimpleNamespace(
        closed=False,
        commit_generation=0,
        revision_id="rev-1",
        store=store,
        background=SimpleNamespace(has_active_workers=lambda: False),
        wait_for_commit=lambda _gen, _timeout: 0,
    )
    manager = ForegroundCompositionManager(host)  # type: ignore[arg-type]
    parked = CoreResult(
        session_id="s",
        run_id="r1",
        revision_id="rev-1",
        status=SessionStatus.WAITING,
        output=None,
        error=None,
        pending_composition={"composition_id": "comp-1"},
    )
    settled = manager.await_result(parked)
    assert settled.status is SessionStatus.COMPLETED


def test_shutdown_waits_for_the_adopted_composition_to_finish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from voidcode.core.engine import foreground_composition

    with loopback_server([_turn(_call("c1", "compose_probe")), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core, ThreadPoolExecutor(max_workers=1) as pool:
            adopting = Event()
            release = Event()
            quiescing = Event()
            settled: list[SessionStatus] = []
            settle = foreground_composition.finish_resumed_settlement
            quiesce = core.background.quiesce

            def hold_settlement(*args, **kwargs) -> None:
                adopting.set()
                assert release.wait(10)
                try:
                    settle(*args, **kwargs)
                finally:
                    settled.append(core.store.session("s").status)

            def observe_shutdown() -> None:
                quiescing.set()
                quiesce()

            monkeypatch.setattr(foreground_composition, "finish_resumed_settlement", hold_settlement)
            monkeypatch.setattr(core.background, "quiesce", observe_shutdown)
            core.create_session("s")
            assert core.run("compose", session_id="s").status == "waiting"
            assert adopting.wait(10)
            closing = pool.submit(core.close)
            try:
                assert quiescing.wait(10)
                with pytest.raises(TimeoutError):
                    closing.result(timeout=0.2)
            finally:
                release.set()
            closing.result(timeout=10)
            assert settled == [SessionStatus.COMPLETED]


@pytest.mark.parametrize("remote", [False, True])
def test_run_handle_cancels_adopted_foreground_composition(tmp_path: Path, remote: bool) -> None:
    adopted, release = Event(), Event()
    later_started, later_release = Event(), Event()
    token = "local-adoption-fixture"

    def hold(_payload: Mapping[str, object], index: int) -> dict[str, object] | None:
        if index == 2:
            adopted.set()
            assert release.wait(20)
        elif index == 3:
            later_started.set()
            assert later_release.wait(20)
        return None

    with loopback_server([_turn(_call("c1", "compose_probe")), _turn(output="must not complete"), _turn(output="new run")]) as server:
        server.before_reply = hold
        workspace = _configure(tmp_path, server)
        state = tmp_path / "state"
        process: subprocess.Popen[bytes] | None = None
        endpoint = ""
        try:
            if remote:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "voidcode",
                        "-C",
                        str(workspace),
                        "--state-dir",
                        str(state),
                        "serve",
                        "--port",
                        "0",
                        "--bearer-token",
                        token,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                wait_for(lambda: read_server_handoff(state) is not None, what="foreground adoption server")
                handoff = read_server_handoff(state)
                assert handoff is not None and isinstance(endpoint := handoff["endpoint"], str)

                async def healthy() -> bool:
                    try:
                        async with Client.remote(endpoint, token=token) as client:
                            return (await client.health()).status == "ok"
                    except ClientError:
                        return False

                wait_for(lambda: asyncio.run(healthy()), what="foreground adoption server health")

            async def exercise() -> None:
                client = Client.remote(endpoint, token=token) if remote else Client.local(workspace, state_dir=state)
                async with client:
                    session = await client.create_session("s")
                    handle = await session.start("compose")
                    assert isinstance(handle, RunHandle)
                    parked = await handle.wait()
                    assert parked.status == "waiting" and parked.pending_composition is not None
                    try:
                        async with asyncio.timeout(10):
                            while not adopted.is_set():
                                await asyncio.sleep(0.01)
                        current = await session.info()
                        assert current.run_id == handle.id and current.status == "running"
                        assert (await handle.cancel()).cancellation_requested
                    finally:
                        release.set()
                    async with asyncio.timeout(10):
                        while (await session.info()).status != "interrupted":
                            await asyncio.sleep(0.01)
                    recovered = await session.attach_run(handle.admission)
                    assert (await recovered.wait()).status == "interrupted"
                    later = await session.start("new")
                    assert isinstance(later, RunHandle) and later.id != handle.id
                    try:
                        async with asyncio.timeout(10):
                            while not later_started.is_set():
                                await asyncio.sleep(0.01)
                        current = await session.info()
                        assert current.run_id == later.id and current.status == "running"
                        assert not (await handle.cancel()).cancellation_requested
                        assert (await session.info()).status == "running"
                    finally:
                        later_release.set()
                    assert (await later.wait()).output == "new run"

            asyncio.run(exercise())
        finally:
            release.set()
            later_release.set()
            if process is not None:
                process.terminate()
                process.wait(timeout=15)


def test_cancel_parked_composition_settles_before_driver_deferred_request(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "compose_probe", hold=True)), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("compose", session_id="s")
            assert parked.status == "waiting" and parked.pending_composition is not None
            assert core.cancel_session("s") is True
            settled = [event for event in core.store.events("s") if event.event_type == EventType.COMPOSITION_SETTLED]
            assert len(settled) == 1
            assert _payload(settled[0])["status"] == "cancelled"


def test_restart_terminalizes_foreground_deferred_request_without_replaying_source(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "compose_probe", call_hidden=True)), _turn(output="done")]) as server:
        workspace = _configure(tmp_path, server)
        child = textwrap.dedent(
            """
            import os
            import sys
            import time
            from pathlib import Path
            from voidcode.bootstrap import open_core

            core = open_core(Path(sys.argv[1]), state_dir=Path(sys.argv[2]))
            original = core.drain_deferred_requests
            def crash_after_foreground_request(*args, **kwargs):
                if kwargs.get("foreground_composition_id") is not None:
                    os._exit(73)
                return original(*args, **kwargs)
            core.drain_deferred_requests = crash_after_foreground_request
            core.create_session("s")
            core.run("compose", session_id="s")
            while True:
                time.sleep(1)
            """
        )
        crashed = subprocess.run(
            [sys.executable, "-c", child, str(workspace), str(tmp_path / "state")],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert crashed.returncode == 73, crashed.stderr
        from voidcode.core.storage.store import SqliteStore

        store = SqliteStore(tmp_path / "state" / "voidcode.db")
        try:
            before_recovery = store.events("s")
            deferred_before_recovery = [
                event
                for event in before_recovery
                if event.event_type == EventType.TOOL_DEFERRED and isinstance(_payload(event).get("foreground_composition_id"), str)
            ]
            checkpoint = store.checkpoint("s")
            assert len(deferred_before_recovery) == 1
            assert checkpoint is not None
            assert checkpoint.payload.get("composition_id") == _payload(deferred_before_recovery[0])["foreground_composition_id"]
            assert checkpoint.payload.get("foreground_resume_payload") is None
        finally:
            store.close()

        with _open(tmp_path) as core:

            def recovery_finished() -> bool:
                current = core.store.events("s")
                return any(event.event_type == EventType.COMPOSITION_SETTLED for event in current) and any(
                    event.event_type in {EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED}
                    and isinstance(_payload(event).get("call"), Mapping)
                    and as_mapping(_payload(event)["call"]).get("tool_name") == "compose_probe"
                    for event in current
                )

            wait_for(recovery_finished, what="composition and outer tool recovery after crash")
            events = core.store.events("s")
            requested = [event for event in events if event.event_type == EventType.COMPOSITION_REQUESTED]
            settled = [event for event in events if event.event_type == EventType.COMPOSITION_SETTLED]
            deferred = [
                event
                for event in events
                if event.event_type == EventType.TOOL_DEFERRED and isinstance(_payload(event).get("foreground_composition_id"), str)
            ]
            cancelled = [
                event
                for event in events
                if event.event_type == EventType.TOOL_DEFERRED_CANCELLED and isinstance(_payload(event).get("foreground_composition_id"), str)
            ]
            assert len(requested) == len(settled) == len(deferred) == len(cancelled) == 1
            assert cancelled[0].payload["request_id"] == deferred[0].payload["request_id"]
            assert cancelled[0].payload["status"] == "interrupted"
            outer = [
                event
                for event in events
                if event.event_type in {EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED}
                and isinstance(_payload(event).get("call"), Mapping)
                and as_mapping(_payload(event)["call"]).get("tool_name") == "compose_probe"
            ]
            assert len(outer) == 1
            result = decode_tool_result(as_mapping(_payload(outer[0])["result"]))
            assert isinstance(result, ToolFailure)
            nested = [
                event
                for event in events
                if event.event_type in {EventType.TOOL_INTENT, EventType.TOOL_COMPLETED, EventType.TOOL_INTERRUPTED}
                and isinstance(_payload(event).get("call"), Mapping)
                and as_mapping(_payload(event)["call"]).get("tool_name") == "hidden_probe"
            ]
            assert nested == []


def test_foreground_tool_allowlist_empty_is_enforced_by_core(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "compose_probe", call_hidden=True, tool_allowlist=[])), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            core.run("compose with no tools", session_id="s")
            wait_for(
                lambda: len(_completions(core, "s")) == 1,
                what="composition with an empty nested-tool allowlist",
            )
            outcome = decode_tool_result(_completions(core, "s")[0].payload["result"])
            assert isinstance(outcome, ToolFailure)
            nested = [
                event
                for event in core.store.events("s")
                if event.event_type == EventType.TOOL_COMPLETED
                and isinstance(_payload(event).get("call"), Mapping)
                and as_mapping(_payload(event)["call"]).get("tool_name") == "hidden_probe"
            ]
            assert len(nested) == 1
            nested_result = decode_tool_result(as_mapping(_payload(nested[0])["result"]))
            assert isinstance(nested_result, ToolFailure)
            assert nested_result.diagnostics is not None
            assert nested_result.diagnostics.details["reason"] == "outside_origin_scope"


def test_foreground_tool_allowlist_none_uses_captured_scope(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "compose_probe", call_hidden=True)), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            core.run("compose with captured tools", session_id="s")
            wait_for(
                lambda: len(_completions(core, "s")) == 1,
                what="composition with captured nested-tool scope",
            )
            outcome = decode_tool_result(_completions(core, "s")[0].payload["result"])
            assert isinstance(outcome, ToolSuccess) and isinstance(outcome.output, TextOutput)
            assert outcome.output.text == "nested tool succeeded"


def test_foreground_nested_approval_cancel_settles_composition(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "compose_probe", call_write=True, tool_allowlist=["write_probe"])), _turn(output="done")]) as server:
        _configure(tmp_path, server, approval="ask")
        with _open(tmp_path) as core:
            core.create_session("s")
            outer_approval = core.run("compose with a nested approval", session_id="s")
            assert outer_approval.status == "waiting" and outer_approval.pending_approval is not None
            parked = core.resume(
                "s",
                ResumeSpec(
                    approval_request_id=str(outer_approval.pending_approval["request_id"]),
                    decision="allow",
                ),
            )
            assert parked.status == "waiting"
            assert parked.pending_composition is not None

            def nested_approval():
                events = core.store.events("s")
                has_nested_deferred = any(
                    event.event_type == EventType.TOOL_DEFERRED
                    and isinstance(_payload(event).get("call"), Mapping)
                    and as_mapping(_payload(event)["call"]).get("tool_name") == "write_probe"
                    and isinstance(_payload(event).get("foreground_composition_id"), str)
                    for event in events
                )
                if not has_nested_deferred:
                    return None
                return next(
                    (
                        event
                        for event in events
                        if event.event_type == EventType.APPROVAL_REQUESTED
                        and isinstance(_payload(event).get("call"), Mapping)
                        and as_mapping(_payload(event)["call"]).get("tool_name") == "write_probe"
                    ),
                    None,
                )

            wait_for(lambda: nested_approval() is not None, what="foreground nested approval")

            # The approval event lands before the driver commits its WAITING park;
            # cancelling inside that window loses the settle CAS to the parking
            # commit and reports False ("moved on"), so wait for the park itself.
            def nested_approval_parked() -> bool:
                cp = core.store.checkpoint("s")
                return (
                    core.session("s").status is SessionStatus.WAITING
                    and cp is not None
                    and cp.kind is not CheckpointKind.TERMINAL
                    and cp.payload.get("approval_sequence") is not None
                )

            wait_for(nested_approval_parked, what="nested approval parked")
            approval = nested_approval()
            assert approval is not None
            request_id = str(approval.payload["request_id"])
            # A settle that loses a concurrent commit race reports False; like a
            # real client, retry until the cancellation lands.
            wait_for(lambda: core.cancel_session("s") is True, what="cancellation lands on the parked composition")
            # Cancellation signals the live run; the settle is committed by that run.
            wait_for(
                lambda: any(event.event_type == EventType.COMPOSITION_SETTLED for event in core.store.events("s")),
                what="foreground composition settle after cancellation",
            )
            events = core.store.events("s")
            settled = [event for event in events if event.event_type == EventType.COMPOSITION_SETTLED]
            assert len(settled) == 1
            assert any(
                event.event_type == EventType.APPROVAL_DECIDED
                and _payload(event).get("request_id") == request_id
                and _payload(event).get("decision") == "deny"
                for event in events
            )
            assert any(event.event_type == EventType.TOOL_DEFERRED_CANCELLED and _payload(event).get("status") == "cancelled" for event in events)
            assert core.session("s").status == "interrupted"


def test_ask_suspend_outside_tool_refused(tmp_path: Path) -> None:
    with loopback_server([]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            refused = core.invoke_command("s", "ask_suspend_cmd", {}, expected_revision=core.revision_id)
            assert refused.status == "error" and refused.error is not None and "tool-callback lease" in refused.error


def test_ask_suspend_from_hook_refused(tmp_path: Path) -> None:
    with loopback_server([]) as server:
        _configure(tmp_path, server, plugin_code=_HOOK_PLUGIN_CODE)
        with _open(tmp_path) as core:
            with pytest.raises(RuntimeError, match="tool-callback lease"):
                core.plugin_runtime.run_lifecycle(PLUGIN_ID, "session_start", session_id="s", run_id="r")


def test_ask_session_cancel_while_parked_settles_interrupted(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "ask_probe", title="Pick", questions=_questions("one"))), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("ask me", session_id="s")
            assert parked.status == "waiting"
            request_id = str(at_path(parked.pending_ask, "request", "request_id"))
            assert core.cancel_session("s") is True
            assert core.session("s").status == "interrupted"
            interrupted = [event for event in core.store.events("s") if event.event_type == EventType.RUN_INTERRUPTED]
            assert len(interrupted) == 1 and interrupted[0].payload["stop_cause"] == "user_stop"
            assert any(event.event_type == EventType.TOOL_INTERRUPTED for event in core.store.events("s"))
            with pytest.raises(AskError):
                core.answer_ask("s", request_id, {"q1": "x", "n": 1, "tags": ["a"]}, expected_revision=core.revision_id)


def test_ask_reconnect_rerenders_request(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "ask_probe", title="Pick", questions=_questions("one"))), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("ask me", session_id="s")
            assert parked.status == "waiting"
            request_id = str(at_path(parked.pending_ask, "request", "request_id"))
        with _open(tmp_path) as core:
            requested = [event for event in core.store.events("s") if event.event_type == EventType.ASK_REQUESTED]
            assert len(requested) == 1
            request = AskRequest.from_payload(as_mapping(_payload(requested[0])["request"]))
            assert request.request_id == request_id and request.title == "Pick"
            assert [question.name for question in request.questions] == ["q1", "n", "tags"]
            done = core.answer_ask("s", request_id, {"q1": "x", "n": 1, "tags": ["a"]}, expected_revision=core.revision_id)
            assert done.status == "completed", done


def test_resume_refuses_ask_parked_session(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "ask_probe", title="Pick", questions=_questions("one"))), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("ask me", session_id="s")
            assert parked.status == "waiting"
            request_id = str(at_path(parked.pending_ask, "request", "request_id"))
            with pytest.raises(ValueError, match="ask.answer"):
                core.resume("s")
            assert core.session("s").status == "waiting"
            done = core.answer_ask("s", request_id, {"q1": "x", "n": 1, "tags": ["a"]}, expected_revision=core.revision_id)
            assert done.status == "completed", done
            intents = [
                event
                for event in core.store.events("s")
                if event.event_type == EventType.TOOL_INTENT and as_mapping(_payload(event)["call"])["tool_name"] == "ask_probe"
            ]
            assert len(intents) == 1


def test_bundled_ask_tool_round_trips_structured_answer(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "ask", title="Pick", questions=_questions("bundled"))), _turn(output="done")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            core.create_session("s")
            parked = core.run("ask me", session_id="s")

            assert parked.status == "waiting"
            assert parked.pending_ask is not None
            request = AskRequest.from_payload(as_mapping(parked.pending_ask["request"]))
            assert request.owner == "ask"
            assert request.title == "Pick"

            answered = core.answer_ask(
                "s",
                request.request_id,
                {"q1": "hello", "n": 3, "tags": ["a", "b"]},
                expected_revision=core.revision_id,
            )
            assert answered.status == "completed", answered
            completed = _completions(core, "s")
            assert len(completed) == 1
            result = decode_tool_result(as_mapping(_payload(completed[0])["result"]))
            assert isinstance(result, ToolSuccess)
            assert result.body is not None
            assert result.body.as_payload() == {"answers": {"q1": "hello", "n": 3, "tags": ["a", "b"]}, "status": "answered"}


def test_cancel_session_closes_non_composition_parked_ask_and_approval_gates(tmp_path: Path) -> None:
    with loopback_server([_turn(_call("c1", "ask_probe", title="Pick", questions=_questions("one")))]) as server:
        _configure(tmp_path / "ask", server)
        with _open(tmp_path / "ask") as core:
            core.create_session("s-ask")
            parked = core.run("ask me", session_id="s-ask")
            assert parked.status == "waiting" and parked.pending_ask is not None
            request_id = str(at_path(parked.pending_ask, "request", "request_id"))
            assert core.cancel_session("s-ask", reason="user aborted ask") is True
            events = core.store.events("s-ask")
            assert any(
                event.event_type == EventType.ASK_ANSWERED
                and _payload(event).get("request_id") == request_id
                and _payload(event).get("status") == "cancelled"
                for event in events
            )
            assert core.session("s-ask").status is SessionStatus.INTERRUPTED

    with loopback_server([_turn(_call("c2", "write_probe"))]) as server:
        _configure(tmp_path / "approval", server, approval="ask")
        with _open(tmp_path / "approval") as core:
            core.create_session("s-app")
            parked = core.run("write something", session_id="s-app")
            assert parked.status == "waiting" and parked.pending_approval is not None
            request_id = str(parked.pending_approval["request_id"])
            assert core.cancel_session("s-app", reason="user aborted approval") is True
            events = core.store.events("s-app")
            assert any(
                event.event_type == EventType.APPROVAL_DECIDED
                and _payload(event).get("request_id") == request_id
                and _payload(event).get("decision") == "deny"
                for event in events
            )
            assert core.session("s-app").status is SessionStatus.INTERRUPTED
