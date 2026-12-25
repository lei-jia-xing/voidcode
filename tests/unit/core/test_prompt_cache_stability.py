"""Prompt-cache prefix-stability regression tests (codifying OMP's 4 real production cache-busters)."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path
from typing import ClassVar

from tests.fixtures.core_factory import open_core_for_test
from voidcode.bootstrap import open_core
from voidcode.capabilities.providers.native.anthropic_native import AnthropicMessagesProvider
from voidcode.config import dumps_toml
from voidcode.sdk import (
    ProviderMessage,
    ProviderTurnRequest,
    ProviderTurnResult,
    ToolCall,
)
from voidcode.sdk.provider import ProviderConfigurationMode, TurnProvider


class _RecordingProvider(TurnProvider):
    """In-process provider recording every dispatched ProviderTurnRequest for prefix-stability checks."""

    configuration_mode: ClassVar[ProviderConfigurationMode] = "workspace"

    def __init__(self, script: list[ProviderTurnResult]) -> None:
        self._script = list(script)
        self.requests: list[ProviderTurnRequest] = []

    @property
    def name(self) -> str:
        return "mock"

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        self.requests.append(request)
        if self._script:
            return self._script.pop(0)
        return ProviderTurnResult(output="ok")


def _static_prefix_digest(request: ProviderTurnRequest) -> str:
    static_parts = [msg.content or "" for msg in request.messages if msg.role == "system" and msg.cache_scope == "static"]
    return hashlib.sha256("\n---\n".join(static_parts).encode("utf-8")).hexdigest()


def _assert_static_precedes_dynamic(request: ProviderTurnRequest) -> None:
    seen_non_static = False
    for msg in request.messages:
        if msg.role == "system" and msg.cache_scope == "static":
            assert not seen_non_static, "static system message appeared after dynamic/non-static message, breaking prefix caching"
        else:
            seen_non_static = True


def _write_recording_plugin(root: Path, plugin_id: str = "mock_provider") -> Path:
    pkg = root / plugin_id
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(
        """from voidcode.sdk import Plugin, ProviderTurnRequest, ProviderTurnResult, ToolCall

REQUESTS: list[ProviderTurnRequest] = []
RESPONSES: list[ProviderTurnResult] = []


class _Provider:
    configuration_mode = "workspace"
    name = "mock"

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        REQUESTS.append(request)
        if RESPONSES:
            return RESPONSES.pop(0)
        return ProviderTurnResult(output="done")


def create_plugin(config=None) -> Plugin:
    del config
    return Plugin(providers=(_Provider(),))
""",
        encoding="utf-8",
    )
    return pkg


def test_static_prefix_stays_byte_identical_across_turns_failed_lookups_and_rewind(tmp_path: Path) -> None:
    """Verify OMP cache-busters #1-#3: multi-turn stability, failed skill:// lookup, and /rewind fork."""
    ws = tmp_path / "ws"
    ws.mkdir()
    plugin_root = _write_recording_plugin(tmp_path / "ext_plugins")
    (ws / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": "mock/test-model", "reasoning_effort": "medium"},
                "policy": {"approval_mode": "yolo"},
                "providers": {
                    "mock": {"api_key": "test-key", "base_url": "http://127.0.0.1:1"},
                },
                "plugins": {
                    "mock_provider": {"enabled": True, "path": str(plugin_root)},
                },
            }
        ),
        encoding="utf-8",
    )
    with open_core(ws, state_dir=tmp_path / "state") as core:
        # Access the loaded mock_provider module through sys.modules via the runtime's loaded provider object.
        provider_obj, _owner = core.plugin_runtime._providers["mock"]
        mod = sys.modules[type(provider_obj).__module__]
        mod.REQUESTS.clear()
        mod.RESPONSES[:] = [
            # Turn 1 step 1: invoke read("skill://nonexistent-skill") to simulate failed dynamic lookup (#21526).
            ProviderTurnResult(
                tool_calls=(ToolCall(tool_name="read", arguments={"path": "skill://nonexistent-skill"}, tool_call_id="c1"),),
            ),
            # Turn 1 step 2: finish turn 1.
            ProviderTurnResult(output="handled missing skill"),
            # Turn 2: ordinary follow-up turn.
            ProviderTurnResult(output="second turn ok"),
            # Turn 3 (after /rewind fork): new branch turn.
            ProviderTurnResult(output="rewound branch ok"),
        ]

        sess = core.create_session("cache-test")
        res1 = core.run("Check skill://nonexistent-skill", session_id=sess.session_id)
        assert res1.status == "completed"
        res2 = core.run("Continue work", session_id=sess.session_id)
        assert res2.status == "completed"

        points = core.rewind_points(sess.session_id)
        assert len(points) >= 2
        forked = core.rewind_session(sess.session_id, before_sequence=points[-1].sequence)
        res3 = core.run("Try alternative path on rewound branch", session_id=forked.session.session_id)
        assert res3.status == "completed"

        requests: list[ProviderTurnRequest] = list(mod.REQUESTS)
        assert len(requests) == 4

        digests = [_static_prefix_digest(req) for req in requests]
        assert len(set(digests)) == 1, f"static system prefix drifted across turns/failed lookup/rewind: {digests}"
        for req in requests:
            _assert_static_precedes_dynamic(req)
            # Reasoning effort stays stable across all turns (no per-turn fallback drift, OMP #6877).
            assert req.reasoning_effort == "medium"


def test_anthropic_wire_cache_control_marks_static_system_only_never_dynamic() -> None:
    """Verify Anthropic serialization keeps static system separate from volatile dynamic context."""
    messages = (
        ProviderMessage(role="system", content="Static core prompt", cache_scope="static"),
        ProviderMessage(role="system", content="[skills context]\nStatic skills header", cache_scope="static"),
        ProviderMessage(role="system", content="[todo context]\nDynamic volatile checklist", cache_scope="dynamic"),
        ProviderMessage(role="user", content="Fix the bug"),
    )
    provider = AnthropicMessagesProvider()
    system_text, wire_messages = provider._messages_and_system(ProviderTurnRequest(messages=messages, model_name="claude-sonnet-4-5"))
    assert system_text is not None
    assert "Static core prompt" in system_text
    assert "Static skills header" in system_text
    assert "Dynamic volatile checklist" not in system_text
    # Dynamic context moved out of static system into wire messages so system prefix stays cache-stable.
    assert any("Dynamic volatile checklist" in str(msg) for msg in wire_messages)


def test_tool_definition_catalog_order_is_deterministic_across_reopens(tmp_path: Path) -> None:
    """Verify tool schemas serialized for provider requests never shuffle order across restarts."""
    with open_core_for_test(tmp_path) as core1:
        names1 = tuple(core1.plugin_runtime.tool_bindings)
    with open_core_for_test(tmp_path) as core2:
        names2 = tuple(core2.plugin_runtime.tool_bindings)
    assert names1 == names2
    assert len(names1) > 0
