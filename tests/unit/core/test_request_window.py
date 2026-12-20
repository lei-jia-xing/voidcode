"""C8 acceptance: the dispatch carries a measured request window, not an estimate."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from tests.fixtures.core_factory import loopback_server, register_core
from tests.fixtures.reload_plugin import PROBE_TOOL, write_reload_plugin
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.engine import Core
from voidcode.sdk.hooks import RequestWindow, WindowBucket

PLUGIN_ID = "reload-fixture"
PROMPT = "measure this exact prompt"


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": output, "reasoning_content": "window reasoning", "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


def _call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _configure(workspace: Path, server: OpenAILoopbackServer, source: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": "endpoint/exact-model"},
                "policy": {"approval_mode": "yolo"},
                "providers": {"endpoint": {"api_key": "loopback-secret-not-for-storage", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                "plugins": {"files": {"enabled": False}, PLUGIN_ID: {"path": str(source), "enabled": True}},
            }
        ),
        encoding="utf-8",
    )


def _windows(core: Core, session_id: str) -> list[Mapping[str, object]]:
    return [
        window
        for event in core.events_after(session_id)
        if event.event_type == "core.provider_intent"
        for window in [dict(event.payload).get("request_window")]
        if isinstance(window, Mapping)
    ]


def test_window_measures_the_literal_messages_of_each_dispatch(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1")
    replies = [_turn(_call("probe-1", PROBE_TOOL)), _turn(output="done")]
    with loopback_server(replies) as server:
        _configure(tmp_path / "workspace", server, source)
        core = open_core(tmp_path / "workspace", state_dir=tmp_path / "state")
        register_core(core)
        core.create_session("sess-window")
        assert core.run(PROMPT, session_id="sess-window").status == "completed"

        windows = _windows(core, "sess-window")
        assert len(windows) == 2, "one window per provider dispatch"
        first = windows[0]
        sent = server.requests[0].get("messages")
        assert isinstance(sent, list)

        # The measurement aggregates exact lengths of every string the core sent in O(1) buckets.
        expected_sys_static = [str(m.get("content") or "") for m in sent if isinstance(m, Mapping) and m.get("role") == "system"]
        expected_user = [str(m.get("content") or "") for m in sent if isinstance(m, Mapping) and m.get("role") == "user"]
        expected_assistant = [str(m.get("content") or "") for m in sent if isinstance(m, Mapping) and m.get("role") == "assistant"]
        expected_tool = [str(m.get("content") or "") for m in sent if isinstance(m, Mapping) and m.get("role") == "tool"]
        measured = sum(len(str(m.get("content") or "")) for m in sent if isinstance(m, Mapping))
        assert first["message_characters"] == measured
        assert PROMPT in json.dumps(sent)
        tool_schema_characters = int(str(first["tool_schema_characters"]))
        assert tool_schema_characters > 0
        assert int(str(first["tool_count"])) > 0

        # Decodable by clients with the shared typed shape, and free of token estimates.
        window = RequestWindow.from_payload(dict(first))
        assert window.system_static.count + window.system_dynamic.count == len(expected_sys_static)
        assert window.system_static.characters + window.system_dynamic.characters == sum(len(x) for x in expected_sys_static)
        assert window.user == WindowBucket(count=len(expected_user), characters=sum(len(x) for x in expected_user))
        assert window.assistant == WindowBucket(count=len(expected_assistant), characters=sum(len(x) for x in expected_assistant))
        assert window.tool_results == WindowBucket(count=len(expected_tool), characters=sum(len(x) for x in expected_tool))
        assert window.image_count == 0 and window.image_bytes == 0
        assert window.message_characters == measured
        assert window.total_characters == window.message_characters + window.tool_schema_characters
        assert window.tool_count == int(str(first["tool_count"]))
        assert "segments" not in first
        serialized = json.dumps(dict(first), default=str)
        assert "estimate" not in serialized
        assert "tokens" not in serialized

        # The second dispatch re-measures the grown conversation, not a cached estimate.
        assert int(str(windows[1]["message_characters"])) > int(str(windows[0]["message_characters"]))
        second = RequestWindow.from_payload(dict(windows[1]))
        assert second.tool_results.count == 1
        assert any(tool.tool_name == PROBE_TOOL and tool.calls == 1 for tool in second.tools)
