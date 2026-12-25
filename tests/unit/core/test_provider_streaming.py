"""Streamed turns aggregate to propose_turn shape with observational progress."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.engine import Core
from voidcode.sdk.provider import ProviderExecutionError


def _call(identity: str, tool_name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": tool_name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(message={"role": "assistant", "content": output, "tool_calls": list(calls)}, finish="tool_calls" if calls else "stop")


def _configure(tmp_path: Path, server: OpenAILoopbackServer) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": "endpoint/exact-model"},
                "policy": {"approval_mode": "yolo"},
                "providers": {"endpoint": {"api_key": "stream-secret", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                "plugins": {"files": {"enabled": False}},
            }
        ),
        encoding="utf-8",
    )
    return workspace


def _open(tmp_path: Path) -> Core:
    return open_core(tmp_path / "workspace", state_dir=tmp_path / "state")


def test_streamed_turn_aggregates_to_propose_shape_with_progress(tmp_path: Path) -> None:
    with loopback_server([_turn(output="streamed answer")]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            result = core.run("Stream me an answer.")
            assert result.status == "completed", result.error
            assert result.output == "streamed answer"
            assert server.requests[0]["stream"] is True
            events = core.store.events(result.session_id)
            progress = [event for event in events if event.event_type == "core.provider_progress"]
            assert progress, "a streamed turn emits observational progress before its turn"
            assert "".join(str(event.payload["text_delta"]) for event in progress) == "streamed answer"
            turn = next(event for event in events if event.event_type == "core.model_turn")
            assert max(event.sequence for event in progress) < turn.sequence
            assert progress[0].payload["dispatch_sequence"] == turn.payload["dispatch_sequence"]


@pytest.mark.parametrize("output", [None, "I am going to use a tool."])
def test_tool_calls_finish_without_calls_fails_durably(tmp_path: Path, output: str | None) -> None:
    reply = openai_response(message={"role": "assistant", "content": output}, finish="tool_calls")
    with loopback_server([reply]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            result = core.run("Use a tool.")
            assert result.status == "failed"
            assert result.error == "provider indicated tool calls but returned none"
            events = core.store.events(result.session_id)
            assert len([event for event in events if event.event_type == "core.model_turn"]) == 1
            assert len([event for event in events if event.event_type == "core.run_failed"]) == 1
            assert not [event for event in events if event.event_type in {"core.tool_intent", "core.run_completed"}]
        assert len(server.requests) == 1
        assert server.requests[0]["stream"] is True


def test_empty_stop_finish_remains_valid(tmp_path: Path) -> None:
    with loopback_server([_turn()]) as server:
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            result = core.run("Reply without text.")
            assert result.status == "completed", result.error
        assert len(server.requests) == 1


def test_provider_error_secret_is_redacted_from_the_interrupted_event(tmp_path: Path) -> None:
    secret = "stream-secret"
    with loopback_server([]) as server:
        server.chat_status = 401
        server.replies.append({"error": {"message": f"invalid api key {secret}", "code": "invalid_api_key"}})
        _configure(tmp_path, server)
        with _open(tmp_path) as core:
            result = core.run("Fail with a credential echo.")
            assert result.status != "completed"
            events = core.store.events(result.session_id)
            interrupted = next(event for event in events if event.event_type == "core.provider_interrupted")
            assert secret not in json.dumps(dict(interrupted.payload))
            assert "[redacted]" in str(interrupted.payload["error"])


@pytest.mark.parametrize("done_reason", ["stop", "completed", "tool_calls"])
def test_non_streamable_provider_falls_back_to_propose_turn(tmp_path: Path, done_reason: str) -> None:
    """SDK providers use the same settlement invariant without streaming."""
    source = tmp_path / "plugin"
    source.mkdir(parents=True, exist_ok=True)
    (source / "__init__.py").write_text(
        "from voidcode.sdk.plugin import Plugin\n"
        "from voidcode.sdk.provider import ProviderTurnResult\n"
        "class PlainProvider:\n"
        "    configuration_mode = 'workspace'\n"
        "    name = 'plain'\n"
        "    def propose_turn(self, request):\n"
        f"        return ProviderTurnResult(output='plain answer', tool_calls=(), done_reason={done_reason!r})\n"
        "def create_plugin(config=None):\n"
        "    return Plugin(providers=(PlainProvider(),))\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": "plain/exact-model"},
                "policy": {"approval_mode": "yolo"},
                "providers": {"plain": {"api_key": "plain-secret", "base_url": "http://127.0.0.1:1/v1"}},
                "plugins": {"files": {"enabled": False}, "plain-fixture": {"path": str(source)}},
            }
        ),
        encoding="utf-8",
    )
    with _open(tmp_path) as core:
        result = core.run("Answer without streaming.")
        events = core.store.events(result.session_id)
        if done_reason == "tool_calls":
            assert result.status == "failed"
            assert result.error == "provider indicated tool calls but returned none"
            assert len([event for event in events if event.event_type == "core.run_failed"]) == 1
            assert not [event for event in events if event.event_type in {"core.tool_intent", "core.run_completed"}]
        else:
            assert result.status == "completed", result.error
            assert result.output == "plain answer"
        assert not [event for event in events if event.event_type == "core.provider_progress"]
        assert any(event.event_type == "core.model_turn" for event in events)


def test_unknown_provider_stream_is_not_configured(tmp_path: Path) -> None:
    from voidcode.core.plugins import PluginRuntime

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with PluginRuntime((), workspace=workspace, revision_id="rev-stream") as runtime:
        assert runtime.provider_supports_streaming("missing") is False
        with pytest.raises(ProviderExecutionError, match="not configured"):
            next(iter(runtime.stream_turn(_turn_request(), provider="missing")))


def test_non_streamable_provider_stream_is_unsupported_feature(tmp_path: Path) -> None:
    from voidcode.core.plugins import PluginRuntime, PluginSource

    source = tmp_path / "plugin"
    source.mkdir(parents=True, exist_ok=True)
    (source / "__init__.py").write_text(
        """from voidcode.sdk.plugin import Plugin
class PlainProvider:
    configuration_mode = "workspace"
    name = 'plain'
    def propose_turn(self, request):
        raise AssertionError('unreachable')
def create_plugin(config=None):
    return Plugin(providers=(PlainProvider(),))
""",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with PluginRuntime((PluginSource(root=source, plugin_id="plain-fixture", config={}),), workspace=workspace, revision_id="rev-stream") as runtime:
        assert runtime.provider_supports_streaming("plain") is False
        with pytest.raises(ProviderExecutionError) as excinfo:
            next(iter(runtime.stream_turn(_turn_request(), provider="plain")))
        assert excinfo.value.kind == "unsupported_feature"
        assert excinfo.value.retryable is False


def _turn_request():
    from voidcode.sdk.provider import ProviderMessage, ProviderTurnRequest

    return ProviderTurnRequest(messages=(ProviderMessage("user", "hi"),), provider_name="plain", model_name="m")
