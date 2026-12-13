"""Prompt Cache prefix stability, OpenAI prompt_cache_key, Google trace, and $0 multi-protocol replay tests."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.fixtures.core_factory import discard_core, loopback_server, register_core
from tests.fixtures.narrowing import as_dict, as_sequence, at_path
from tests.provider_loopback import (
    AnthropicLoopbackServer,
    GoogleGenAILoopbackServer,
    OpenAILoopbackServer,
    OpenAIResponsesLoopbackServer,
    anthropic_response,
    google_genai_response,
    openai_response,
    openai_responses_response,
)
from voidcode.bootstrap import open_core
from voidcode.capabilities.providers.native.config import (
    GoogleProviderAuthConfig,
    GoogleProviderConfig,
    OpenAIProviderConfig,
)
from voidcode.capabilities.providers.native.google_native import GoogleGenAIProvider
from voidcode.capabilities.providers.native.openai_native import OpenAIChatCompletionsProvider
from voidcode.config import dumps_toml
from voidcode.core.events import EventType
from voidcode.sdk import ContextContribution, ProviderMessage, ProviderTurnRequest

_DYNAMIC_PLUGIN = """
from __future__ import annotations

from voidcode.sdk import ContextContribution, Plugin, TextOutput, ToolDefinition, ToolEffect, ToolFailure, ToolSuccess


class BumpStateTool:
    definition = ToolDefinition(
        name="bump_dynamic_state",
        description="Mutate session state to trigger dynamic context changes and optional steering",
        input_schema={
            "type": "object",
            "properties": {"fail": {"type": "boolean"}},
            "additionalProperties": False,
        },
        effects=frozenset({ToolEffect.READ}),
    )

    def invoke(self, call, *, context, services):
        state, version = services.get_state("session")
        step = int((state or {}).get("step", 0)) + 1
        services.replace_state({"step": step}, expected_version=version, scope="session")
        if call.arguments.get("fail"):
            return ToolFailure(
                tool_name="bump_dynamic_state",
                error=f"simulated failure {step}",
                output=TextOutput(f"failed {step}"),
                steering_context=f"Steering step {step}",
            )
        return ToolSuccess(
            tool_name="bump_dynamic_state",
            output=TextOutput(f"ok {step}"),
            steering_context=f"Check after step {step}",
        )


def _contribute(context, services):
    _ = context
    state, _ = services.get_state("session")
    step = int((state or {}).get("step", 0))
    return ContextContribution(
        content=f"VOLATILE_PLUGIN_STEP={step}",
        role="system",
        cache_scope="dynamic",
    )


def create_plugin(config=None):
    from voidcode.sdk import StateSchema

    return Plugin(tools=(BumpStateTool(),), context=_contribute, state=StateSchema(version=1))
"""

_STATIC_PLUGIN = """
from __future__ import annotations

from voidcode.sdk import ContextContribution, Plugin


def _contribute(context, services):
    _ = (context, services)
    return ContextContribution(
        content="IMMUTABLE_STATIC_SYSTEM_PREFIX",
        role="system",
        cache_scope="static",
    )


def create_plugin(config=None):
    return Plugin(context=_contribute)
"""


def test_context_contribution_and_provider_message_cache_scope_validation() -> None:
    dyn = ContextContribution(content="dynamic tip")
    assert dyn.role == "system" and dyn.cache_scope == "dynamic"
    stat = ContextContribution(content="static rules", role="system", cache_scope="static")
    assert stat.cache_scope == "static"

    with pytest.raises(ValueError, match="only valid for system"):
        ContextContribution(content="bad", role="user", cache_scope="static")
    with pytest.raises(ValueError, match="cache_scope"):
        ContextContribution(content="bad", cache_scope="bogus")  # ty: ignore[invalid-argument-type]

    msg = ProviderMessage(role="system", content="hello", cache_scope="dynamic")
    assert msg.cache_scope == "dynamic"
    with pytest.raises(ValueError, match="cache_scope"):
        ProviderMessage(role="system", content="bad", cache_scope="invalid")  # ty: ignore[invalid-argument-type]


def _setup_cache_workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "sub").mkdir()
    (workspace / "sub" / "AGENTS.md").write_text("Follow local subfolder rules cleanly.", encoding="utf-8")
    (workspace / "sub" / "helper.txt").write_text("helper-content\n", encoding="utf-8")

    dyn_dir = tmp_path / "dyn_plugin"
    dyn_dir.mkdir()
    (dyn_dir / "__init__.py").write_text(_DYNAMIC_PLUGIN, encoding="utf-8")

    static_dir = tmp_path / "static_plugin"
    static_dir.mkdir()
    (static_dir / "__init__.py").write_text(_STATIC_PLUGIN, encoding="utf-8")
    return workspace, dyn_dir, static_dir


@pytest.mark.parametrize("protocol", ["openai_chat", "openai_responses", "anthropic", "google"])
def test_multiprotocol_prefix_stability_across_dynamic_plugin_and_steering_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    protocol: str,
) -> None:
    """System prefixes & prior history stay byte-identical across turns as skills/todo/plugin/steering change."""
    for env_key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY", "ENDPOINT_API_KEY", "ENDPOINT_BASE_URL"):
        monkeypatch.delenv(env_key, raising=False)

    workspace, dyn_dir, static_dir = _setup_cache_workspace(tmp_path)

    # 3 turns: turn1 calls read(sub/helper.txt) -> skills adds sub/ helper rule;
    # turn2 calls bump_dynamic_state -> volatile step + steering; turn3 completes.
    if protocol == "openai_chat":
        replies = [
            openai_response(
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read", "arguments": '{"path":"sub/helper.txt"}'}}],
                },
                finish="tool_calls",
            ),
            openai_response(
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "bump_dynamic_state", "arguments": "{}"}}],
                },
                finish="tool_calls",
            ),
            openai_response(message={"role": "assistant", "content": "all-done"}, finish="stop"),
        ]
        provider_name = "openai"
        model_id = "openai/gpt-4o"
        provider_cfg: dict[str, object] = {"openai": {"api_key": "k", "base_url": ""}}
        server_cm = loopback_server(replies)
    elif protocol == "openai_responses":
        replies = [
            openai_responses_response(
                response_id="resp_1",
                tool_calls=[{"call_id": "c1", "name": "read", "arguments": {"path": "sub/helper.txt"}}],
            ),
            openai_responses_response(
                response_id="resp_2",
                tool_calls=[{"call_id": "c2", "name": "bump_dynamic_state", "arguments": {}}],
            ),
            openai_responses_response(response_id="resp_3", output_text="all-done"),
        ]
        provider_name = "openai"
        model_id = "openai/gpt-5.4"
        provider_cfg = {"openai": {"api": "responses", "api_key": "k", "base_url": ""}}
        server_cm = OpenAIResponsesLoopbackServer(replies).running()
    elif protocol == "anthropic":
        replies = [
            anthropic_response(tool_calls=[{"id": "c1", "name": "read", "input": {"path": "sub/helper.txt"}}]),
            anthropic_response(tool_calls=[{"id": "c2", "name": "bump_dynamic_state", "input": {}}]),
            anthropic_response(output_text="all-done"),
        ]
        provider_name = "anthropic"
        model_id = "anthropic/claude-sonnet-4-5"
        provider_cfg = {"anthropic": {"api_key": "k", "base_url": ""}}
        server_cm = AnthropicLoopbackServer(replies).running()
    else:
        replies = [
            google_genai_response(tool_calls=[{"id": "c1", "name": "read", "args": {"path": "sub/helper.txt"}}]),
            google_genai_response(tool_calls=[{"id": "c2", "name": "bump_dynamic_state", "args": {}}]),
            google_genai_response(output_text="all-done"),
        ]
        provider_name = "google"
        model_id = "google/gemini-2.5-flash"
        provider_cfg = {"google": {"api_key": "k", "base_url": ""}}
        server_cm = GoogleGenAILoopbackServer(replies).running()

    with server_cm as active_srv:
        if isinstance(active_srv, OpenAILoopbackServer):
            active_url = f"http://127.0.0.1:{active_srv.server_port}/v1"
        else:
            active_url = active_srv.base_url
        as_dict(provider_cfg[provider_name], what=provider_name)["base_url"] = active_url

        cfg: dict[str, object] = {
            "schema_version": 1,
            "model": {"model": model_id},
            "policy": {"approval_mode": "yolo"},
            "providers": provider_cfg,
            "plugins": {
                "exec": {"enabled": False},
                "files": {"enabled": True},
                "skills": {"enabled": True},
                "todo": {"enabled": True},
                "static_p": {"path": str(static_dir), "enabled": True},
                "dyn_p": {"path": str(dyn_dir), "enabled": True},
            },
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(cfg), encoding="utf-8")
        core = register_core(open_core(workspace, state_dir=tmp_path / "state"))
        try:
            core.create_session("cache-sess")
            result = core.run("start", session_id="cache-sess")
            assert result.status == "completed" and result.output == "all-done"
            assert len(active_srv.requests) == 3
            r1, r2, r3 = active_srv.requests

            # Dynamic context DID fire across turns (confirming skills/dyn_p/steering changed on wire tail).
            wire_dump_3 = json.dumps(r3)
            assert "Follow local subfolder rules cleanly" in wire_dump_3
            assert "VOLATILE_PLUGIN_STEP=1" in wire_dump_3
            assert "Check after step 1" in wire_dump_3

            if protocol == "openai_chat":
                assert r1["prompt_cache_key"] == "cache-sess"
                assert r2["prompt_cache_key"] == "cache-sess"
                # Static system prefix + initial user message stay byte-identical across turns 1..3.
                assert r1["tools"] == r2["tools"] == r3["tools"]
                m1 = r1["messages"]
                m2 = r2["messages"]
                m3 = r3["messages"]
                assert isinstance(m1, list) and isinstance(m2, list) and isinstance(m3, list)
                user_idx = next(i for i, msg in enumerate(m1) if isinstance(msg, Mapping) and msg.get("role") == "user")
                assert user_idx >= 1
                assert all(isinstance(m, Mapping) and m.get("role") == "system" for m in m1[:user_idx])
                assert "IMMUTABLE_STATIC_SYSTEM_PREFIX" in json.dumps(m1[:user_idx])
                assert m1[: user_idx + 1] == m2[: user_idx + 1] == m3[: user_idx + 1]
                # Turn 2 committed assistant+tool matches exact prefix in Turn 3.
                prefix_end = user_idx + 3
                assert m2[:prefix_end] == m3[:prefix_end]
                # Volatile items stay ONLY in the dynamic tail.
                assert "VOLATILE_PLUGIN_STEP" not in json.dumps(m3[:prefix_end])
            elif protocol == "openai_responses":
                assert r1["prompt_cache_key"] == "cache-sess"
                assert r2["prompt_cache_key"] == "cache-sess"
                assert r1["instructions"] == r2["instructions"] == r3["instructions"]
                assert "IMMUTABLE_STATIC_SYSTEM_PREFIX" in str(r1["instructions"])
                assert "VOLATILE_PLUGIN_STEP" not in str(r3["instructions"])
                assert "Follow local subfolder rules cleanly" not in str(r3["instructions"])
                assert "Check after step 1" not in str(r3["instructions"])
                # Responses API dynamic tail uses developer items rather than mutating instructions.
                assert any(isinstance(item, Mapping) and item.get("role") == "developer" for item in as_sequence(r3["input"], what="input"))
            elif protocol == "anthropic":
                assert r1["tools"] == r2["tools"] == r3["tools"]
                assert r1["system"] == r2["system"] == r3["system"]
                sys_text = json.dumps(r1["system"])
                assert "IMMUTABLE_STATIC_SYSTEM_PREFIX" in sys_text
                assert "VOLATILE_PLUGIN_STEP" not in sys_text
                assert "Follow local subfolder rules cleanly" not in sys_text
                assert "Check after step 1" not in sys_text

                # History messages remain prefix-stable once rolling cache_control breakpoints advance forward.
                def _strip_cache_control(msg: object) -> object:
                    assert isinstance(msg, Mapping)
                    blocks = msg.get("content")
                    assert isinstance(blocks, list)
                    return {
                        "role": msg["role"],
                        "content": [{k: v for k, v in b.items() if k != "cache_control"} for b in blocks if isinstance(b, Mapping)],
                    }

                assert _strip_cache_control(at_path(r2, "messages", 0)) == _strip_cache_control(at_path(r3, "messages", 0))
                assert _strip_cache_control(at_path(r2, "messages", 1)) == _strip_cache_control(at_path(r3, "messages", 1))
            else:
                # Google GenAI keeps systemInstruction static across all 3 turns.
                assert r1["systemInstruction"] == r2["systemInstruction"] == r3["systemInstruction"]
                sys_text = json.dumps(r1["systemInstruction"])
                assert "IMMUTABLE_STATIC_SYSTEM_PREFIX" in sys_text
                assert "VOLATILE_PLUGIN_STEP" not in sys_text
                assert "Follow local subfolder rules cleanly" not in sys_text
                assert "Check after step 1" not in sys_text
                assert as_sequence(r2["contents"], what="contents")[:2] == as_sequence(r3["contents"], what="contents")[:2]
        finally:
            core.close()
            discard_core(core)


def test_openai_compatible_vendor_omits_prompt_cache_key() -> None:
    """Strict custom OpenAI-compatible vendors must not receive unrequested OpenAI-only keys."""
    from voidcode.capabilities.providers.native.openai_payload import build_payload
    from voidcode.capabilities.providers.native.openai_responses import build_responses_payload

    req = ProviderTurnRequest(
        messages=(ProviderMessage("user", "hello"),),
        provider_name="deepseek",
        model_name="deepseek-chat",
        metadata={"session_id": "s-1"},
    )
    chat_payload = build_payload(req, provider_name="deepseek", model_name="deepseek-chat", extra_request_headers={}, stream=False)
    resp_payload = build_responses_payload(req, provider_name="deepseek", model_name="deepseek-chat", extra_request_headers={}, stream=False)
    assert "prompt_cache_key" not in chat_payload
    assert "prompt_cache_key" not in resp_payload


def test_google_and_openai_write_provider_trace_when_enabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    trace_file = tmp_path / "provider-trace.jsonl"
    monkeypatch.setenv("VOIDCODE_PROVIDER_TRACE", "1")
    monkeypatch.setenv("VOIDCODE_PROVIDER_TRACE_LOG", str(trace_file))

    with (
        GoogleGenAILoopbackServer([google_genai_response(output_text="g-sync"), google_genai_response(output_text="g-stream")]).running() as g_srv,
        loopback_server([openai_response(message={"role": "assistant", "content": "o-sync"}, finish="stop")]) as o_srv,
    ):
        g_provider = GoogleGenAIProvider(
            config=GoogleProviderConfig(auth=GoogleProviderAuthConfig(method="api_key", api_key="gk"), base_url=g_srv.base_url)
        )
        o_provider = OpenAIChatCompletionsProvider(config=OpenAIProviderConfig(api_key="ok", base_url=f"http://127.0.0.1:{o_srv.server_port}/v1"))
        try:
            g_req = ProviderTurnRequest(
                messages=(ProviderMessage("system", "Static"), ProviderMessage("user", "hi")),
                provider_name="google",
                model_name="gemini-2.5-flash",
                metadata={"session_id": "g-sess"},
            )
            assert g_provider.propose_turn(g_req).output == "g-sync"
            assert list(g_provider.stream_turn(g_req))[-1].done_reason == "stop"

            o_req = ProviderTurnRequest(
                messages=(ProviderMessage("user", "hi"),),
                provider_name="openai",
                model_name="gpt-4o",
                metadata={"session_id": "o-sess"},
            )
            assert o_provider.propose_turn(o_req).output == "o-sync"
        finally:
            g_provider.close()
            o_provider.close()

    records = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 3
    transports = [(r["metadata"]["transport"], r["metadata"]["stream"], r["metadata"]["session_id"]) for r in records]
    assert transports == [
        ("google_genai", False, "g-sess"),
        ("google_genai", True, "g-sess"),
        ("openai_chat", False, "o-sess"),
    ]


def test_offline_loopguard_dynamic_max_tokens_and_compaction_over_loopback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise LoopGuard, dynamic max_output_tokens headroom, and Compaction at $0 cost."""
    for env_key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ENDPOINT_API_KEY", "ENDPOINT_BASE_URL"):
        monkeypatch.delenv(env_key, raising=False)

    workspace, dyn_dir, static_dir = _setup_cache_workspace(tmp_path)

    # 1) LoopGuard on Anthropic loopback: 5 consecutive identical failing calls abort cleanly
    #    and inject [Tool Guidance]\n[Loop guard] strictly into dynamic user tail, never system.
    anth_replies = [anthropic_response(tool_calls=[{"id": f"lg-{i}", "name": "bump_dynamic_state", "input": {"fail": True}}]) for i in range(6)]
    with AnthropicLoopbackServer(anth_replies).running() as anth_srv:
        cfg_anth: dict[str, object] = {
            "schema_version": 1,
            "model": {"model": "anthropic/claude-sonnet-4-5"},
            "policy": {"approval_mode": "yolo"},
            "providers": {"anthropic": {"api_key": "k", "base_url": anth_srv.base_url}},
            "plugins": {
                "exec": {"enabled": False},
                "files": {"enabled": False},
                "static_p": {"path": str(static_dir), "enabled": True},
                "dyn_p": {"path": str(dyn_dir), "enabled": True},
            },
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(cfg_anth), encoding="utf-8")
        core = register_core(open_core(workspace, state_dir=tmp_path / "state-anth"))
        try:
            core.create_session("lg-sess")
            res = core.run("loop", session_id="lg-sess")
            assert res.status == "failed"
            assert "ToolCallLoopGuard stopped run" in (res.error or "")
            assert len(anth_srv.requests) == 5
            assert all(req["system"] == anth_srv.requests[0]["system"] for req in anth_srv.requests)
            assert "[Loop guard]" in json.dumps(anth_srv.requests[-1]["messages"])
            assert "[Loop guard]" not in json.dumps(anth_srv.requests[-1]["system"])
        finally:
            core.close()
            discard_core(core)

    # 2) Dynamic max_output_tokens fitting + Compaction trigger on OpenAI Chat loopback:
    #    Send high input_tokens near gpt-4o 128k context window (default compaction threshold is 80%)
    #    so Compaction automatically writes window_projection AND fitted max_output_tokens clamps below catalog default.
    large_prompt = "context-padding " * 3500  # ~56 KiB (< 64 KiB prompt cap)
    compaction_replies = [
        # Turn 1 reports 110,000 input_tokens (> 80% of gpt-4o 128k) -> triggers compaction observer + continuation!
        openai_response(
            message={"role": "assistant", "content": "turn 1 answer"},
            finish="stop",
            usage={"prompt_tokens": 110000, "completion_tokens": 200, "prompt_tokens_details": {"cached_tokens": 1000}},
        ),
        # Internal compaction model_query summary reply:
        openai_response(
            message={"role": "assistant", "content": "## Summary\nPreserved facts."},
            finish="stop",
            usage={"prompt_tokens": 500, "completion_tokens": 50},
        ),
        # Turn 2 after compaction: sees [window summary by compaction] + fitted max_output_tokens!
        openai_response(
            message={"role": "assistant", "content": "post-compaction answer"},
            finish="stop",
            usage={"prompt_tokens": 1200, "completion_tokens": 40},
        ),
    ]
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    with loopback_server(compaction_replies) as o_srv:
        cfg_comp: dict[str, object] = {
            "schema_version": 1,
            "model": {"model": "openai/gpt-4o"},
            "policy": {"approval_mode": "yolo"},
            "providers": {"openai": {"api_key": "k", "base_url": f"http://127.0.0.1:{o_srv.server_port}/v1"}},
            "plugins": {
                "exec": {"enabled": False},
                "files": {"enabled": False},
                "compaction": {"enabled": True},
                "static_p": {"path": str(static_dir), "enabled": True},
            },
        }
        (ws2 / "voidcode.toml").write_text(dumps_toml(cfg_comp), encoding="utf-8")
        core2 = register_core(open_core(ws2, state_dir=tmp_path / "state-comp"))
        try:
            core2.create_session("comp-sess")
            r1 = core2.run(large_prompt, session_id="comp-sess")
            assert r1.status == "completed"
            proj = core2.store.window_projection("comp-sess")
            assert proj is not None and proj.owner == "compaction"

            r2 = core2.run("after compaction", session_id="comp-sess")
            assert r2.status == "completed" and r2.output == "post-compaction answer"
            turn2_req = o_srv.requests[-1]
            msgs = turn2_req["messages"]
            assert isinstance(msgs, list)
            # Static plugin system prefix comes FIRST before compaction [window summary]!
            assert msgs[0]["role"] == "system" and "IMMUTABLE_STATIC_SYSTEM_PREFIX" in str(msgs[0]["content"])
            assert msgs[1]["role"] == "system" and str(msgs[1]["content"]).startswith("[window summary by compaction")
            # Dynamic output cap fitting ran on Turn 1 committed rate vs context_window!
            intent_events = core2.store.events_by_types("comp-sess", (EventType.PROVIDER_INTENT,))
            assert len(intent_events) >= 2
        finally:
            core2.close()
            discard_core(core2)
