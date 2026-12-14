"""Services acceptance: typed messages, bounded event reads, and governed queries."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from tests.fixtures.core_factory import loopback_server, open_core_for_test, write_loopback_config
from tests.fixtures.reload_plugin import SERVICES_TOOL, write_reload_plugin
from tests.provider_loopback import openai_response
from voidcode.core.engine import Core

PLUGIN_ID = "reload-fixture"


def _call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": output, "reasoning_content": "s3 reasoning", "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


def _messages(request: Mapping[str, object]) -> list[Mapping[str, object]]:
    raw = request.get("messages")
    assert isinstance(raw, list)
    return [message for message in raw if isinstance(message, Mapping)]


def _tool_result(core: Core, session_id: str, tool_name: str) -> str:
    for event in reversed(core.events_after(session_id)):
        if event.event_type != "core.tool_completed":
            continue
        call = event.payload.get("call")
        if not isinstance(call, Mapping) or call.get("tool_name") != tool_name:
            continue
        result = event.payload.get("result")
        if isinstance(result, Mapping):
            output = result.get("output")
            if isinstance(output, Mapping) and isinstance(output.get("text"), str):
                return str(output["text"])
            if result.get("error"):
                raise AssertionError(f"tool {tool_name} failed: {result['error']}")
    raise AssertionError(f"no completed result for {tool_name}")


def test_user_role_continuation_is_rendered_verbatim(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1", services_probe=True)
    replies = [
        _turn(output="initial"),
        _turn(output="reminder acted on"),
    ]
    with loopback_server(replies) as server:
        write_loopback_config(tmp_path / "workspace", server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path, auto_drain=False)
        core.create_session("sess-cont")
        assert core.run("start root", session_id="sess-cont").status == "completed"
        core.store.enqueue_continuation(
            "cont-1",
            PLUGIN_ID,
            "sess-cont",
            f"plugin.{PLUGIN_ID}",
            "run-1",
            core.revision_id,
            {"text": "<system-reminder>finish the plan</system-reminder>"},
            root_id="root-1",
            role="user",
        )
        drained = core.drain_continuations("sess-cont")
        assert len(drained) == 1
        assert drained[0].status == "completed"
        cont_request = server.requests[-1]
        rendered = _messages(cont_request)
        reminder_messages = [message for message in rendered if message.get("role") == "user"]
        assert reminder_messages, rendered
        reminder_texts = [str(message.get("content", "")) for message in reminder_messages]
        assert "<system-reminder>finish the plan</system-reminder>" in reminder_texts
        # The core did not re-wrap it as system prose.
        system_texts = [str(message.get("content", "")) for message in rendered if message.get("role") == "system"]
        assert not any("finish the plan" in text for text in system_texts)


def test_bounded_event_read_and_governed_model_query(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1", services_probe=True)
    replies = [
        _turn(_call("events-1", SERVICES_TOOL, action="events", limit=5, include_payload=False)),
        _turn(output="events read"),
        _turn(_call("query-1", SERVICES_TOOL, action="query", text="summarize the workspace")),
        # The governed query is a nested single dispatch: it consumes the next reply.
        _turn(output="a quiet answer"),
        _turn(output="query done"),
    ]
    with loopback_server(replies) as server:
        write_loopback_config(tmp_path / "workspace", server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path)
        core.create_session("sess-read")
        assert core.run("read events", session_id="sess-read").status == "completed"
        views = json.loads(_tool_result(core, "sess-read", SERVICES_TOOL))
        assert views["count"] <= 5
        assert views["session"] == "sess-read"
        assert all(payload_present is False for payload_present in views["payloads"])

        assert core.run("ask the model", session_id="sess-read").status == "completed"
        queried = json.loads(_tool_result(core, "sess-read", SERVICES_TOOL))
        assert queried["answer"] == "a quiet answer"
        query_request = next(
            request for request in reversed(server.requests) if _messages(request) == [{"role": "user", "content": "summarize the workspace"}]
        )
        assert not query_request.get("tools")
        facts = [event for event in core.events_after("sess-read") if event.event_type == "core.model_query"]
        assert facts and facts[0].payload["model"] == "exact-model"
