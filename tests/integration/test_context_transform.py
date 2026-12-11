"""End-to-end dynamic context transform: replacement reaches the provider, the static
prefix stays byte-identical, and a failing transform falls back fail-closed."""

from __future__ import annotations

from pathlib import Path

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server, open_core_for_test
from tests.fixtures.narrowing import as_mapping, as_sequence
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.config import dumps_toml

STATIC_PLUGIN_ID = "static-fixture"
DYNAMIC_PLUGIN_ID = "dynamic-fixture"

_STATIC_SOURCE = '''"""Fixture: immutable static prefix contributor."""

from __future__ import annotations

from voidcode.sdk import ContextContribution, Plugin


def _contribute(context, services):
    _ = context, services
    return ContextContribution(content="IMMUTABLE_STATIC_SYSTEM_PREFIX", role="system", cache_scope="static")


def create_plugin(config=None):
    _ = config
    return Plugin(context=_contribute)
'''

_DYNAMIC_SOURCE = '''"""Fixture: dynamic contributor with a mode-driven transform."""

from __future__ import annotations

from voidcode.sdk import ContextContribution, DynamicContextSegment, Plugin

MODE = "__MODE__"


def _contribute(context, services):
    _ = context, services
    return ContextContribution(content="DYNAMIC_ORIGINAL", cache_scope="dynamic")


def _transform(segments, context, services):
    _ = context, services
    if MODE == "broken":
        raise RuntimeError("boom")
    return tuple(
        DynamicContextSegment(
            owner=segment.owner,
            content="DYNAMIC_TRANSFORMED",
            role=segment.role,
        )
        for segment in segments
    )


def create_plugin(config=None):
    _ = config
    return Plugin(context=_contribute, context_transform=_transform)
'''


def _write_config(workspace: Path, server: OpenAILoopbackServer, plugin_dirs: dict[str, Path]) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    config = {
        "schema_version": 1,
        "model": {"model": "endpoint/exact-model"},
        "policy": {"approval_mode": "yolo", "read_only": False},
        "providers": {
            "endpoint": {
                "api_key": "loopback-secret-not-for-storage",
                "base_url": f"http://127.0.0.1:{server.server_port}/v1",
            }
        },
        "plugins": {
            **bundled_plugin_config("providers"),
            **{plugin_id: {"path": str(path), "enabled": True} for plugin_id, path in plugin_dirs.items()},
        },
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")


def _run(tmp_path: Path, *, mode: str) -> tuple[Path, Path, list[dict[str, object]]]:
    static_dir = tmp_path / "static_plugin"
    static_dir.mkdir()
    (static_dir / "__init__.py").write_text(_STATIC_SOURCE, encoding="utf-8")
    dynamic_dir = tmp_path / "dynamic_plugin"
    dynamic_dir.mkdir()
    (dynamic_dir / "__init__.py").write_text(_DYNAMIC_SOURCE.replace("__MODE__", mode), encoding="utf-8")

    replies = [
        openai_response(
            message={
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "noop_probe", "arguments": "{}"}}],
            },
            finish="tool_calls",
        ),
        openai_response(message={"role": "assistant", "content": "done"}, finish="stop"),
    ]
    return static_dir, dynamic_dir, replies


def _message_texts(server: OpenAILoopbackServer, request_index: int) -> list[str]:
    messages = as_sequence(server.requests[request_index]["messages"], what="messages")
    return [str(as_mapping(message, what="message").get("content", "")) for message in messages]


def test_context_transform_replaces_dynamic_and_preserves_static_prefix(tmp_path: Path) -> None:
    static_dir, dynamic_dir, replies = _run(tmp_path, mode="transform")
    with loopback_server(replies) as server:
        workspace = tmp_path / "workspace"
        _write_config(workspace, server, {STATIC_PLUGIN_ID: static_dir, DYNAMIC_PLUGIN_ID: dynamic_dir})
        core = open_core_for_test(tmp_path)
        core.create_session("sess-ctx")
        result = core.run("go", session_id="sess-ctx")
        assert result.status == "completed", result.error

        first = _message_texts(server, 0)
        second = _message_texts(server, 1)
        # Dynamic segment was replaced before either dispatch...
        assert any("DYNAMIC_TRANSFORMED" in text for text in first)
        assert not any("DYNAMIC_ORIGINAL" in text for text in first)
        assert any("DYNAMIC_TRANSFORMED" in text for text in second)
        # ...while the static prefix message is byte-identical across dispatches.
        static_first = [text for text in first if "IMMUTABLE_STATIC_SYSTEM_PREFIX" in text]
        static_second = [text for text in second if "IMMUTABLE_STATIC_SYSTEM_PREFIX" in text]
        assert static_first and static_first == static_second
        # No failure was recorded.
        assert not [e for e in core.events_after("sess-ctx") if e.payload.get("kind") == "context_transform"]


def test_context_transform_failure_falls_back_and_records_hook_event(tmp_path: Path) -> None:
    static_dir, dynamic_dir, replies = _run(tmp_path, mode="broken")
    with loopback_server(replies) as server:
        workspace = tmp_path / "workspace"
        _write_config(workspace, server, {STATIC_PLUGIN_ID: static_dir, DYNAMIC_PLUGIN_ID: dynamic_dir})
        core = open_core_for_test(tmp_path)
        core.create_session("sess-ctx")
        result = core.run("go", session_id="sess-ctx")
        assert result.status == "completed", result.error

        first = _message_texts(server, 0)
        # Fail-closed: the untransformed dynamic segment is what the model received,
        # with a visible steering note saying the transform did not apply.
        assert any("DYNAMIC_ORIGINAL" in text for text in first)
        assert any("context transform" in text and "untransformed" in text for text in first)

        recorded = [e for e in core.events_after("sess-ctx") if e.payload.get("kind") == "context_transform"]
        assert recorded, "transform fallback must be durable"
        assert recorded[0].payload["owner"] == DYNAMIC_PLUGIN_ID
        assert recorded[0].payload["outcome"] == "failed"
        assert "boom" in str(recorded[0].payload["failure"])
        # One record per owner per logical turn (two dispatches ran), never more.
        assert len(recorded) == 2
        assert all(item.payload["owner"] == DYNAMIC_PLUGIN_ID for item in recorded)
