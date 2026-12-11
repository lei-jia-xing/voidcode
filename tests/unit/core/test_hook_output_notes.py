"""Post-tool notes append to a result without flattening its typed output."""

from __future__ import annotations

import json
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path
from typing import Literal

from jsonschema.protocols import Validator

from tests.fixtures.core_factory import loopback_server, open_core_for_test, write_loopback_config
from tests.fixtures.narrowing import as_sequence
from tests.provider_loopback import openai_response
from voidcode.core.engine.governance import GovernanceSnapshot, ToolGovernance
from voidcode.core.execution import _Cursor, _Execution
from voidcode.core.plugins import EffectiveTool, PluginRuntime
from voidcode.core.storage.store import EventDraft, SessionRecord, SessionStatus, SqliteStore
from voidcode.sdk.codec import decode_tool_call, decode_tool_result
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import ProviderAbortSignal
from voidcode.sdk.services import ArtifactReference
from voidcode.sdk.tools import (
    Change,
    CompositeOutput,
    EmptyOutput,
    OpaqueToolBody,
    ReadObservation,
    TablePart,
    TextOutput,
    TextPart,
    ToolCall,
    ToolDefinition,
    ToolEffect,
    ToolSuccess,
)

PLUGIN_ID = "hook-output-fixture"
NOTE = "post hook note"


def _hook_text(output: object) -> str:
    if isinstance(output, TextOutput):
        return output.text
    if isinstance(output, CompositeOutput):
        return "\n".join(str(getattr(part, "text", getattr(part, "presentation", ""))) for part in output.parts)
    return str(getattr(output, "presentation", "") or "")


PLUGIN_SOURCE = '''"""Fixture: MCP, web-style, and text tool results with one post-tool note."""

from __future__ import annotations

from hashlib import sha256

from voidcode.plugins.mcp.remote_tools import McpRemoteTool
from voidcode.plugins.mcp.types import McpToolCallResult, McpToolDescriptor
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import (
    Change,
    CompositeOutput,
    EmptyOutput,
    OpaqueToolBody,
    OutputBounds,
    ReadObservation,
    TablePart,
    TextOutput,
    TextPart,
    ToolDefinition,
    ToolEffect,
    ToolSuccess,
)

NOTE = "post hook note"


class _Manager:
    def call_tool(self, **kwargs):
        _ = kwargs
        return McpToolCallResult(content=[{"type": "text", "text": "remote mcp text"}])



def _remote_tool():
    descriptor = McpToolDescriptor(server_name="server", tool_name="remote", description="", input_schema={"type": "object"})
    return McpRemoteTool(manager=_Manager(), descriptor=descriptor, name="mcp_remote")


class _Shapes:
    definition = ToolDefinition(
        name="shape_probe",
        description="Return the result shape named by action.",
        input_schema={
            "type": "object",
            "properties": {"action": {"enum": ["web", "text"]}},
            "required": ["action"],
            "additionalProperties": False,
        },
        effects=frozenset({ToolEffect.READ}),
    )

    def invoke(self, call, *, context, services):
        action = str(call.arguments["action"])
        reference = services.spill_artifact(b"typed body", media_type="text/plain; charset=utf-8")
        coverage = (ReadObservation("note.txt", sha256(b"note").hexdigest(), (1,), 1, True, False),)
        changes = (Change("note.txt", "update"),)
        if action == "web":
            output = EmptyOutput(
                "Fetched https://example.test/",
                bounds=OutputBounds(reference=reference, source="https://example.test/"),
            )
            body = OpaqueToolBody({"url": "https://example.test/", "bytes": 10})
        else:
            output = TextOutput(
                "plain text result",
                presentation="text presentation",
                bounds=OutputBounds(reference=reference),
            )
            body = OpaqueToolBody({"kind": "text"})
        return ToolSuccess(
            call.tool_name,
            output,
            body,
            coverage,
            changes,
            steering_context=f"steer-{action}",
            result_reference=reference,
        )


def _post(outcome, context, services):
    _ = outcome, context, services
    return NOTE


def create_plugin(config=None):
    _ = config
    return Plugin(
        tools=(_remote_tool(), _Shapes()),
        post_tool=_post,
        post_tool_match=("*",),
    )
'''


def _call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": output, "reasoning_content": "output note reasoning", "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


def _decode_completed(core, session_id: str) -> dict[str, object]:
    results: dict[str, object] = {}
    for event in core.events_after(session_id):
        if event.event_type != "core.tool_completed":
            continue
        call = decode_tool_call(event.payload["call"])
        results[str(call.tool_call_id)] = decode_tool_result(event.payload["result"])
    return results


def test_post_hook_note_preserves_mcp_web_and_text_output(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    source.mkdir()
    (source / "__init__.py").write_text(PLUGIN_SOURCE, encoding="utf-8")
    replies = [
        _turn(
            _call("mcp-1", "mcp_remote"),
            _call("web-1", "shape_probe", action="web"),
            _call("text-1", "shape_probe", action="text"),
        ),
        _turn(output="done"),
    ]
    with loopback_server(replies) as server:
        workspace = tmp_path / "workspace"
        write_loopback_config(workspace, server, source, plugin_id=PLUGIN_ID)
        core = open_core_for_test(tmp_path)
        core.create_session("sess-output")
        result = core.run("run all shapes", session_id="sess-output")
        assert result.status == "completed", result.error

        results = _decode_completed(core, "sess-output")
        mcp = results["mcp-1"]
        web = results["web-1"]
        text = results["text-1"]
        assert isinstance(mcp, ToolSuccess) and isinstance(web, ToolSuccess) and isinstance(text, ToolSuccess)

        # MCP publishes CompositeOutput(presentation=None); the note is an extra TextPart,
        # never a replacement of the full-result reference, remote text, or table.
        assert isinstance(mcp.output, CompositeOutput)
        assert mcp.output.presentation is None
        assert isinstance(mcp.output.parts[0], TextPart)
        assert mcp.output.parts[0].text.startswith("Full MCP result JSON: artifact://")
        assert any(isinstance(part, TextPart) and part.text == "remote mcp text" for part in mcp.output.parts)
        assert mcp.output.parts[-1] == TextPart(NOTE)
        assert mcp.output.bounds.reference is not None
        assert mcp.output.bounds.source == "mcp:server/remote"
        assert isinstance(mcp.body, OpaqueToolBody) and mcp.body.structured_content["tool"] == "remote"

        # Web keeps EmptyOutput and its result artifact reference; the note extends the
        # presentation instead of turning the result into loose text.
        assert isinstance(web.output, EmptyOutput)
        assert web.output.presentation == f"Fetched https://example.test/\n\n{NOTE}"
        assert web.output.bounds.reference is not None
        assert web.output.bounds.source == "https://example.test/"
        assert isinstance(web.body, OpaqueToolBody) and web.body.structured_content["url"] == "https://example.test/"
        assert web.steering_context == "steer-web"
        assert web.coverage and web.changes

        # Text results are the regression case: content and presentation survive.
        assert isinstance(text.output, TextOutput)
        assert text.output.text == f"plain text result\n\n{NOTE}"
        assert text.output.presentation == "text presentation"
        assert text.output.bounds.reference is not None
        assert text.steering_context == "steer-text"
        assert text.coverage and text.changes

        # All three notes are visible to the model on the very next dispatch.
        messages = as_sequence(server.requests[1]["messages"], what="messages")
        tool_messages = [str(message.get("content", "")) for message in messages if isinstance(message, dict) and message.get("role") == "tool"]
        assert len(tool_messages) == 3
        assert all(NOTE in message for message in tool_messages), tool_messages


class _Runtime(PluginRuntime):
    """Post-tool-only fake runtime: governance touches only hooks, lookup, and contributions.

    It does not call ``PluginRuntime.__init__``: there is no generation to load.
    """

    def __init__(self) -> None:
        self.last_kwargs: dict[str, object] = {}

    @property
    def post_tool_hooks(self) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
        return (("fixture", ("*",), False),)

    def post_tool_hooks_for(self, tool_name: str, effects: frozenset[ToolEffect] | None) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
        _ = effects
        return tuple(hook for hook in self.post_tool_hooks if tool_name in hook[1] or "*" in hook[1])

    def contribute_tools(self, context: ToolContext) -> tuple[EffectiveTool, ...]:
        _ = context
        return ()

    def post_tool(
        self,
        owner: str,
        *,
        session_id: str,
        run_id: str,
        tool_name: str,
        tool_call_id: str | None,
        status: Literal["ok", "error", "cancelled"],
        text: str,
        arguments: Mapping[str, object],
        readonly: bool,
        logical_turn: str = "",
        changes: tuple[Change, ...] = (),
        output: object = None,
        abort_signal: ProviderAbortSignal | None = None,
    ) -> str | None:
        _ = owner
        self.last_kwargs = {
            "session_id": session_id,
            "run_id": run_id,
            "tool_name": tool_name,
            "tool_call_id": tool_call_id,
            "status": status,
            "text": text,
            "arguments": arguments,
            "readonly": readonly,
            "logical_turn": logical_turn,
            "changes": changes,
            "abort_signal": abort_signal,
        }
        return NOTE


class _Snapshot:
    def __init__(self, runtime: _Runtime) -> None:
        self.plugin_runtime = runtime

    @property
    def tools(self) -> tuple[ToolDefinition, ...]:
        return ()

    @property
    def native_tools(self) -> Mapping[str, ToolDefinition]:
        return {}

    @property
    def revision_id(self) -> str:
        return "rev"

    def definition_of(self, name: str) -> ToolDefinition | None:
        return self.native_tools.get(name)

    def validator_of(self, name: str) -> Validator | None:
        _ = name
        return None


class _Store(SqliteStore):
    """Overlay-free store stand-in; it does not call ``SqliteStore.__init__`` (no DB)."""

    def __init__(self) -> None:
        pass

    def session_overlays(self, session_id: str) -> tuple[str, ...]:
        _ = session_id
        return ()


class _Host:
    policy_read_only = False
    approval_mode = "yolo"
    default_abort: ProviderAbortSignal | None = None
    snapshot: GovernanceSnapshot | None = None

    @property
    def store(self) -> SqliteStore:
        return _Store()

    def active_abort(self, session_id: str) -> ProviderAbortSignal | None:
        _ = session_id
        return None

    def commit_hook_events(self, execution: _Execution, events: tuple[EventDraft, ...]) -> None:
        _ = execution, events
        raise NotImplementedError("post-tool governance tests do not commit hook events")


def test_governance_preserves_every_success_field_and_reference(tmp_path: Path) -> None:
    reference = ArtifactReference(sha256(b"reference").hexdigest(), 9, "text/plain")
    coverage = (ReadObservation("note.txt", sha256(b"note").hexdigest(), (1,), 1, True, False),)
    changes = (Change("note.txt", "update"),)
    execution = _Execution(
        SessionRecord("sess-unit", str(tmp_path), SessionStatus.RUNNING, "rev", "run", 1, 0),
        _Cursor(),
        [],
        "run",
    )
    call = ToolCall("fixture_tool", {}, "call-1")
    for output in (
        TextOutput("text", "presentation"),
        EmptyOutput("presentation"),
        CompositeOutput((TextPart("part"), TablePart(columns=("a",), rows=(("1",),))), presentation=None),
    ):
        original = ToolSuccess(
            "fixture_tool",
            output,
            OpaqueToolBody({"k": "v"}),
            coverage,
            changes,
            steering_context="steer",
            result_reference=reference,
        )
        updated = ToolGovernance(_Host()).post_tool_hooks(execution, _Snapshot(_Runtime()), call, original)
        assert updated.changes == changes
        assert NOTE in _hook_text(updated.output)
        assert type(updated.output) is type(output)
        assert updated.output.bounds == output.bounds
        assert updated.body is original.body
        assert isinstance(updated, ToolSuccess)
        assert updated.coverage == coverage and updated.changes == changes
        assert updated.steering_context == "steer"
        assert updated.result_reference == reference


def test_tool_outcome_changes_forwards_tool_and_runtime_changes(tmp_path: Path) -> None:
    from voidcode.core.plugins import PluginRuntime, PluginSource

    plugin_dir = tmp_path / "obs_plugin"
    plugin_dir.mkdir()
    (plugin_dir / "__init__.py").write_text(
        "from voidcode.sdk.plugin import Plugin\n"
        "def post_tool(outcome, context, services):\n"
        "    return ','.join(f'{c.operation}:{c.path}' for c in outcome.changes) or None\n"
        "def create_plugin(config=None):\n"
        "    return Plugin(post_tool=post_tool, post_tool_match=('edit',), post_tool_mutating=False)\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with PluginRuntime((PluginSource(root=plugin_dir, plugin_id="obs", config={}),), workspace=workspace, revision_id="rev-1") as runtime:
        note = runtime.post_tool(
            "obs",
            session_id="s1",
            run_id="r1",
            tool_name="edit",
            tool_call_id="c1",
            status="ok",
            text="edited",
            arguments={},
            readonly=False,
            changes=(Change("a.py", "update"), Change("b.py", "create")),
        )
        assert note == "update:a.py,create:b.py"
