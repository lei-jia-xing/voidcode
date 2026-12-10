"""Unit tests for subagents child_tools (submit_result, send_parent) and agent://<child>/<json-path> reader."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import pytest

from tests.fixtures.fake_services import FakeServices
from voidcode.plugins.subagents.agent_reader import read_agent_resource
from voidcode.plugins.subagents.child_tools import SendParentTool, SubmitResultTool, subagents_tool_source
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.resources import ResourceProcessStatus, ResourceReadCaller, ResourceReadRequest
from voidcode.sdk.services import (
    ArtifactPage,
    ChildOutcome,
    ChildSessionSnapshot,
    DescendantNode,
    EvictedJob,
    HistoryPageView,
    ProcessOutput,
    TerminalRunCapture,
)
from voidcode.sdk.tools import TextOutput, ToolCall, ToolDefinition, ToolFailure, ToolSuccess


class _ReaderServices:
    """The narrow ``ResourceReaderServices`` surface an ``agent://`` reader may use."""

    owner = "subagents"

    def get_state(self, scope: Literal["session", "workspace"] = "session") -> tuple[Mapping[str, object] | None, int]:
        _ = scope
        return None, 0

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        raise FileNotFoundError(sha256)

    def tool_definition(self, name: str) -> ToolDefinition | None:
        _ = name
        return None

    def read_session_history(self, session_id: str, *, after_sequence: int = 0, offset: int = 0, limit: int = 100) -> HistoryPageView:
        raise NotImplementedError(f"history for {session_id!r} is not driven ({after_sequence=}, {offset=}, {limit=})")

    def read_child_snapshot(self, child_session_id: str) -> ChildSessionSnapshot | None:
        raise NotImplementedError(f"snapshot for {child_session_id!r} is not driven")

    def list_processes(self) -> tuple[ResourceProcessStatus, ...]:
        return ()

    def list_evicted_processes(self) -> tuple[EvictedJob, ...]:
        return ()

    def read_process_output(
        self,
        process_id: str,
        *,
        stream: Literal["stdout", "stderr"] = "stdout",
        offset: int = 0,
        limit: int = 65536,
    ) -> ProcessOutput:
        raise NotImplementedError(f"process output for {process_id!r} is not driven ({stream=}, {offset=}, {limit=})")


def _ctx(tmp_path: Path, session_id: str = "child-1") -> ToolContext:
    return ToolContext(workspace=tmp_path, session_id=session_id, run_id="run-1", invocation_id="inv-1", revision_id="rev-1", actor="model")


def test_subagents_tool_source_exposes_child_tools_only_inside_children(tmp_path: Path) -> None:
    root_services = FakeServices(session_id="root-1", parent_session_id=None)
    assert subagents_tool_source(_ctx(tmp_path, "root-1"), root_services) == ()

    child_services = FakeServices(session_id="child-1", parent_session_id="root-1")
    contributed = subagents_tool_source(_ctx(tmp_path, "child-1"), child_services)
    assert [item.tool.definition.name for item in contributed] == ["submit_result", "send_parent"]


def test_submit_result_validates_schema_and_lineage(tmp_path: Path) -> None:
    schema = {
        "type": "object",
        "properties": {"findings": {"type": "array", "items": {"type": "string"}}, "summary": {"type": "string"}},
        "required": ["findings", "summary"],
        "additionalProperties": False,
    }
    tool = SubmitResultTool()
    ctx = _ctx(tmp_path)

    root_res = tool.invoke(ToolCall("submit_result", {"result": "hi"}), context=ctx, services=FakeServices(parent_session_id=None))
    assert isinstance(root_res, ToolFailure)
    assert "only available inside a delegated child" in root_res.error

    child_services = FakeServices(session_id="child-1", parent_session_id="parent-1", result_schema=schema)
    bad_type = tool.invoke(ToolCall("submit_result", {"result": "plain text"}), context=ctx, services=child_services)
    assert isinstance(bad_type, ToolFailure)
    assert "requires a JSON object" in bad_type.error
    assert child_services.published_results == []

    bad_schema = tool.invoke(ToolCall("submit_result", {"result": {"findings": ["ok"]}}), context=ctx, services=child_services)
    assert isinstance(bad_schema, ToolFailure)
    assert child_services.published_results == []

    good = tool.invoke(
        ToolCall("submit_result", {"result": {"findings": ["f1"], "summary": "done"}}),
        context=ctx,
        services=child_services,
    )
    assert isinstance(good, ToolSuccess)
    assert len(child_services.published_results) == 1
    draft = child_services.published_results[0]
    assert draft.finish_run is True
    assert draft.data == {"findings": ("f1",), "summary": "done"}
    assert json.loads(draft.output) == {"findings": ["f1"], "summary": "done"}

    plain_services = FakeServices(session_id="child-2", parent_session_id="parent-1", result_schema=None)
    plain = tool.invoke(ToolCall("submit_result", {"result": "Markdown deliverable"}), context=ctx, services=plain_services)
    assert isinstance(plain, ToolSuccess)
    assert plain_services.published_results[0].output == "Markdown deliverable"
    assert plain_services.published_results[0].data is None


def test_send_parent_tool_validates_modes_and_forwards_progress_or_await(tmp_path: Path) -> None:
    tool = SendParentTool()
    ctx = _ctx(tmp_path)
    child_services = FakeServices(session_id="child-1", parent_session_id="parent-1")

    prog = tool.invoke(ToolCall("send_parent", {"message": "50% complete", "progress": True}), context=ctx, services=child_services)
    assert isinstance(prog, ToolSuccess)
    assert prog.body is not None and prog.body.as_payload()["kind"] == "progress"
    assert prog.body.as_payload()["await_reply"] is False

    ask = tool.invoke(ToolCall("send_parent", {"message": "Which module?", "await_reply": True}), context=ctx, services=child_services)
    assert isinstance(ask, ToolSuccess)
    assert ask.body is not None and ask.body.as_payload()["kind"] == "question"
    assert ask.body.as_payload()["await_reply"] is True

    conflict = tool.invoke(
        ToolCall("send_parent", {"message": "bad", "progress": True, "await_reply": True}),
        context=ctx,
        services=child_services,
    )
    assert isinstance(conflict, ToolFailure)
    assert "cannot await a parent reply" in conflict.error


def test_agent_reader_traverses_json_path_and_surfaces_accepted_yield(tmp_path: Path) -> None:
    services = FakeServices()
    payload = {
        "summary": "all checks ok",
        "items": [{"file": "src/a.py", "line": 42}, {"file": "with space/b.py", "line": 9}],
    }
    reference = services.spill_artifact(json.dumps(payload), media_type="text/plain; charset=utf-8")
    snapshot = ChildSessionSnapshot(
        descendant=DescendantNode(session_id="child-1", parent_session_id="session-1", depth=1, status="completed", run_id="run-1"),
        latest_outcome=ChildOutcome(
            child_session_id="child-1",
            status="completed",
            output=json.dumps(payload),
            run_id="run-1",
            output_sha256=reference.sha256,
            output_bytes=reference.bytes,
            accepted_yield=True,
        ),
        terminal_run=TerminalRunCapture(
            run_id="run-1",
            terminal_sequence=5,
            status="completed",
            capture="artifact",
            stop_cause="completed",
            output_sha256=reference.sha256,
            output_bytes=reference.bytes,
            accepted_yield=True,
        ),
    )

    class _AgentServices(_ReaderServices):
        def read_child_snapshot(self, child_session_id: str) -> ChildSessionSnapshot | None:
            return snapshot if child_session_id == "child-1" else None

        def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
            return services.read_artifact(sha256, offset=offset, limit=limit)

    caller = ResourceReadCaller(session_id="session-1", workspace=tmp_path, revision_id="rev-1", run_id="run-1")

    root_page = read_agent_resource(ResourceReadRequest(uri="agent://child-1"), caller, _AgentServices())
    assert root_page is not None and isinstance(root_page.output, TextOutput)
    assert "Accepted yield: yes." in root_page.output.text
    latest = root_page.body["latest_output"]
    assert isinstance(latest, Mapping) and latest["accepted_yield"] is True

    summary_page = read_agent_resource(ResourceReadRequest(uri="agent://child-1/summary"), caller, _AgentServices())
    assert summary_page is not None and summary_page.body["raw_content"] == "all checks ok"
    assert summary_page.body["accepted_yield"] is True

    nested = read_agent_resource(ResourceReadRequest(uri="agent://child-1/items/0/file"), caller, _AgentServices())
    assert nested is not None and nested.body["raw_content"] == "src/a.py"

    encoded = read_agent_resource(ResourceReadRequest(uri="agent://child-1/items/1/file"), caller, _AgentServices())
    assert encoded is not None and encoded.body["raw_content"] == "with space/b.py"

    assert read_agent_resource(ResourceReadRequest(uri="agent://unknown/summary"), caller, _AgentServices()) is None

    for bad_uri, pattern in (
        ("agent://child-1/missing", "not found"),
        ("agent://child-1/items/9", "out of bounds"),
        ("agent://child-1/items/bad", "non-negative integer"),
        ("agent://child-1/", "non-empty slash-separated"),
        ("agent://child-1?progress=1", "queries or fragments"),
    ):
        with pytest.raises(ValueError, match=pattern):
            read_agent_resource(ResourceReadRequest(uri=bad_uri), caller, _AgentServices())
