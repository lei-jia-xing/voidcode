"""Catalog introspection services: enumeration with session visibility, status tri-state, trace."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from tests.fixtures.core_factory import loopback_server, open_core_for_test, write_loopback_config
from tests.fixtures.reload_plugin import PROBE_TOOL, SERVICES_TOOL, write_reload_plugin
from tests.provider_loopback import openai_response
from voidcode.core.engine import Core
from voidcode.core.events import EventType

PLUGIN_ID = "reload-fixture"


def _call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": output, "reasoning_content": "s3 reasoning", "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


def _catalog_probe(names: list[str]) -> list[dict[str, object]]:
    return [
        _turn(_call("probe-1", SERVICES_TOOL, action="catalog", names=names)),
        _turn(output="done"),
    ]


def _tool_result(core: Core, session_id: str, tool_name: str) -> dict[str, object]:
    for event in reversed(core.events_after(session_id)):
        if event.event_type != EventType.TOOL_COMPLETED:
            continue
        call = event.payload.get("call")
        if not isinstance(call, Mapping) or call.get("tool_name") != tool_name:
            continue
        result = event.payload.get("result")
        if isinstance(result, Mapping):
            output = result.get("output")
            if isinstance(output, Mapping) and isinstance(output.get("text"), str):
                parsed = json.loads(str(output["text"]))
                assert isinstance(parsed, dict)
                return parsed
            if result.get("error"):
                raise AssertionError(f"tool {tool_name} failed: {result['error']}")
    raise AssertionError(f"no completed result for {tool_name}")


def test_catalog_enumeration_and_status_tristate(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1", services_probe=True)
    names = [SERVICES_TOOL, PROBE_TOOL, "read", "definitely_missing_tool"]
    with loopback_server(_catalog_probe(names)) as server:
        write_loopback_config(tmp_path / "workspace", server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path)
        core.create_session("s")
        assert core.run("probe the catalog", session_id="s").status == "completed"
        catalog = _tool_result(core, "s", SERVICES_TOOL)

    tools = catalog["tools"]
    assert isinstance(tools, list)
    assert SERVICES_TOOL in tools and PROBE_TOOL in tools
    assert catalog["statuses"] == {
        SERVICES_TOOL: "visible",
        PROBE_TOOL: "visible",
        "read": "unknown",
        "definitely_missing_tool": "unknown",
    }
    commands = catalog["commands"]
    assert isinstance(commands, list) and "reload" in commands
    assert isinstance(catalog["providers"], list) and "endpoint" in catalog["providers"]
    views = catalog["views"]
    assert isinstance(views, list) and all(
        isinstance(view, dict) and isinstance(view.get("name"), str) and isinstance(view.get("owner"), str) for view in views
    )
    queries = catalog["queries"]
    assert isinstance(queries, list) and all(isinstance(name, str) for name in queries)
    assert catalog["trace_session"] == "s"
    assert isinstance(catalog["trace_spans"], int) and catalog["trace_spans"] >= 1


def test_catalog_enumeration_includes_subscription_introspection(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1", services_probe=True, observe=True, lifecycle_hooks=True)
    names = [SERVICES_TOOL, PROBE_TOOL, "reload", "definitely_missing_tool"]
    with loopback_server(_catalog_probe(names)) as server:
        write_loopback_config(tmp_path / "workspace", server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path)
        core.create_session("s")
        assert core.run("probe the catalog", session_id="s").status == "completed"
        catalog = _tool_result(core, "s", SERVICES_TOOL)

    assert catalog["tool_owners"] == {
        SERVICES_TOOL: PLUGIN_ID,
        PROBE_TOOL: PLUGIN_ID,
        "reload": "core",
        "definitely_missing_tool": None,
    }
    observers = {entry["owner"]: entry["kinds"] for entry in catalog["observers"]}
    assert observers[PLUGIN_ID] == ["invocation_finished"]
    hooks = {entry["owner"]: entry["hooks"] for entry in catalog["hooks"]}
    assert {"run_start", "run_end"} <= set(hooks[PLUGIN_ID])
    assert not {"session_start", "session_end"} & set(hooks[PLUGIN_ID])
    assert "pre_tool" not in hooks[PLUGIN_ID]
    config = catalog["config"]
    assert config["model"] == "endpoint/exact-model"
    assert config["approval_mode"] == "yolo"
    assert config["read_only"] is False
    assert PLUGIN_ID in config["plugins"]


def test_scoped_child_hides_admitted_tools_as_invisible(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    write_reload_plugin(source, tool_output="v1", services_probe=True)
    names = [SERVICES_TOOL, PROBE_TOOL, "definitely_missing_tool"]
    with loopback_server(_catalog_probe(names)) as server:
        write_loopback_config(tmp_path / "workspace", server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path)
        core.create_session("parent")
        child_id = core.spawn_child("parent", "probe the catalog", tool_allowlist=(SERVICES_TOOL,))
        outcome = core.join_child("parent", child_id, timeout_seconds=60)
        assert outcome.status == "completed", outcome
        catalog = _tool_result(core, child_id, SERVICES_TOOL)

    tools = catalog["tools"]
    assert isinstance(tools, list)
    assert SERVICES_TOOL in tools
    assert PROBE_TOOL not in tools
    assert catalog["statuses"] == {
        SERVICES_TOOL: "visible",
        PROBE_TOOL: "invisible",
        "definitely_missing_tool": "unknown",
    }
    assert catalog["trace_session"] == child_id
