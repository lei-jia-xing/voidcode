"""Unit tests for MCP elicitation -> Core ``ask`` schema mapping and restart safety."""

from __future__ import annotations

import asyncio
import threading

import pytest
from mcp import types

from voidcode.plugins.mcp._elicitation import (
    MCP_ELICITATION_ACTION,
    ElicitationBridge,
    elicit_params_to_ask,
    make_mcp_foreground_driver,
)
from voidcode.plugins.mcp.remote_tools import _project_tool_result
from voidcode.sdk.foreground import CompositionDraft
from voidcode.sdk.tools import ToolFailure


def test_elicit_form_maps_primitives_enums_optional_arrays_and_empty_schema() -> None:
    params = types.ElicitRequestFormParams(
        message="Configure release settings",
        requestedSchema={
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "title": "Environment",
                    "enum": ["staging", "prod"],
                    "enumNames": ["Staging", "Production"],
                },
                "replicas": {"anyOf": [{"type": "integer"}, {"type": "null"}], "title": "Replicas"},
                "canary_pct": {"type": "number", "title": "Canary %"},
                "notes": {"type": "string", "format": "multiline"},
                "dry_run": {"type": "boolean"},
                "checks": {
                    "type": "array",
                    "title": "Checks",
                    "minItems": 1,
                    "items": {"oneOf": [{"const": "lint", "title": "Lint"}, {"const": "tests", "title": "Tests"}]},
                },
            },
            "required": ["target", "dry_run", "checks"],
        },
    )

    ask_args, accept_builder = elicit_params_to_ask(server_name="demo", tool_name="release", params=params)
    assert ask_args["title"] == "Configure release settings"
    questions = {q["name"]: q for q in ask_args["questions"]}  # type: ignore[index]
    assert questions["target"] == {
        "kind": "field",
        "name": "target",
        "label": "Environment",
        "field_type": "text",
        "required": True,
        "options": [{"id": "staging", "label": "Staging"}, {"id": "prod", "label": "Production"}],
    }
    assert questions["replicas"]["field_type"] == "integer"
    assert questions["replicas"]["required"] is False
    assert questions["canary_pct"]["field_type"] == "number"
    assert questions["notes"]["field_type"] == "multiline"
    assert questions["dry_run"]["field_type"] == "boolean"
    assert questions["checks"] == {
        "kind": "multi",
        "name": "checks",
        "label": "Checks",
        "options": [{"id": "lint", "label": "Lint"}, {"id": "tests", "label": "Tests"}],
        "required": True,
        "min_selections": 1,
        "max_selections": None,
    }

    res = accept_builder(
        {
            "target": "prod",
            "replicas": 3,
            "canary_pct": 0.25,
            "notes": "go live",
            "dry_run": False,
            "checks": ("lint", "tests"),
        }
    )
    assert res == types.ElicitResult(
        action="accept",
        content={
            "target": "prod",
            "replicas": 3,
            "canary_pct": 0.25,
            "notes": "go live",
            "dry_run": False,
            "checks": ["lint", "tests"],
        },
    )

    empty_params = types.ElicitRequestFormParams(message="Proceed?", requestedSchema={"type": "object", "properties": {}})
    empty_args, empty_builder = elicit_params_to_ask(server_name="demo", tool_name="ping", params=empty_params)
    assert len(empty_args["questions"]) == 1  # type: ignore[arg-type]
    assert empty_builder({"_confirm": True}) == types.ElicitResult(action="accept", content={})
    assert empty_builder({"_confirm": False}) == types.ElicitResult(action="decline")


def test_elicit_url_params_maps_to_boolean_confirmation() -> None:
    params = types.ElicitRequestURLParams(
        message="Authorize OAuth token",
        url="https://example.invalid/oauth/start",
        elicitationId="elicit-url-1",
    )
    ask_args, accept_builder = elicit_params_to_ask(server_name="demo", tool_name="connect", params=params)
    assert ask_args["title"] == "Authorize OAuth token"
    assert ask_args["context"][0]["view_type"] == "notice"  # type: ignore[index]
    assert "https://example.invalid/oauth/start" in ask_args["context"][0]["data"]["message"]  # type: ignore[index]
    assert accept_builder({"_confirm": True}) == types.ElicitResult(action="accept")
    assert accept_builder({"_confirm": False}) == types.ElicitResult(action="decline")


def test_elicit_unsupported_schema_type_fails_visibly() -> None:
    params = types.ElicitRequestFormParams(
        message="Bad schema",
        requestedSchema={"type": "object", "properties": {"nested": {"type": "object"}}},
    )
    with pytest.raises(ValueError, match="unsupported MCP elicitation schema type"):
        elicit_params_to_ask(server_name="demo", tool_name="bad", params=params)


def test_mcp_driver_stages_non_replay_failure_when_call_missing_after_restart() -> None:
    staged: list[tuple[object, str]] = []

    class _FakeContext:
        payload = CompositionDraft(
            action=MCP_ELICITATION_ACTION,
            payload={"call_id": "lost-call", "server": "demo", "tool": "deploy", "public_tool": "mcp__demo__deploy"},
            tool_allowlist=("ask",),
        ).as_payload()
        abort_signal = threading.Event()

        def stage_terminal(self, result: object, *, for_tool: str) -> None:
            staged.append((result, for_tool))

    driver = make_mcp_foreground_driver(
        claim_bridge=lambda _cid: None,
        release_bridge=lambda _cid: None,
        project_result=_project_tool_result,
    )
    driver(_FakeContext())  # type: ignore[arg-type]
    assert len(staged) == 1
    result, tool_name = staged[0]
    assert tool_name == "mcp__demo__deploy"
    assert isinstance(result, ToolFailure)
    assert "not replayed" in result.error


def test_bridge_cancel_active_resolves_loop_future() -> None:
    loop = asyncio.new_event_loop()
    try:
        future: asyncio.Future[types.ElicitResult] = loop.create_future()
        bridge = ElicitationBridge(
            call_id="c1",
            server_name="demo",
            remote_tool_name="deploy",
            public_tool_name="mcp__demo__deploy",
            allow_elicitation=True,
            loop=loop,
        )
        from voidcode.plugins.mcp._elicitation import PendingElicitation

        bridge.post_elicitation(
            PendingElicitation(
                ask_args={"title": "Confirm", "questions": []},
                accept_builder=lambda _a: types.ElicitResult(action="accept"),
                response_future=future,
            )
        )
        bridge.cancel_active("cancel")
        loop.run_until_complete(asyncio.sleep(0))
        assert future.done()
        assert future.result() == types.ElicitResult(action="cancel")
    finally:
        loop.close()
