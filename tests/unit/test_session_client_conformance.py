"""Both client arms drive identical observable behavior over real cores.

Parametrized over the local arm (direct Core) and the remote arm (loopback
HTTP): the same tally-plugin workspace, the same loopback provider script,
the same assertions on durable effects — never on shapes or copies.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
import threading
import time
from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.narrowing import as_mapping
from tests.fixtures.polling import wait_for
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.storage.store import SqliteStore, StoredEvent
from voidcode.sdk._client_common import ClientError
from voidcode.sdk._client_protocol import SessionTransport
from voidcode.sdk._client_run_models import (
    ResumeSpec,
    RunSpec,
)
from voidcode.transport.http import create_core_app
from voidcode.tui.client import CoreRpcClient
from voidcode.tui.local_client import CoreLocalClient

_EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "tally-counter"

_DISABLED_PLUGINS = (
    "ast_grep",
    "btw",
    "compaction",
    "subagents",
    "eval",
    "exec",
    "files",
    "lsp",
    "mcp",
    "plan",
    "review",
    "skills",
    "todo",
    "user_shell",
    "web",
)


def _call(identity: str, name: str, **arguments: object) -> dict[str, object]:
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _replies() -> list[dict[str, object]]:
    return [
        openai_response(
            message={
                "role": "assistant",
                "content": None,
                "tool_calls": [_call("tally-1", "tally_add", delta=5)],
            },
            finish="tool_calls",
        ),
        openai_response(message={"role": "assistant", "content": "tally updated"}, finish="stop"),
    ]


def _eval_replies() -> list[dict[str, object]]:
    first_cell = (
        "import time\n"
        "counter = globals().get('counter', 0) + 1\n"
        "time.sleep(0.15)\n"
        "value = tool('read', {'path': 'value.txt'})\n"
        "print('counter', counter)"
    )
    second_cell = "print('counter', counter)"
    return [
        openai_response(
            message={"role": "assistant", "content": None, "tool_calls": [_call("eval-1", "eval", cell_source=first_cell, tool_allowlist=["read"])]},
            finish="tool_calls",
        ),
        openai_response(message={"role": "assistant", "content": "first cell done"}, finish="stop"),
        openai_response(
            message={"role": "assistant", "content": None, "tool_calls": [_call("eval-2", "eval", cell_source=second_cell)]},
            finish="tool_calls",
        ),
        openai_response(message={"role": "assistant", "content": "second cell done"}, finish="stop"),
    ]


def _write_replies() -> list[dict[str, object]]:
    return [
        openai_response(
            message={"role": "assistant", "content": None, "tool_calls": [_call("write-1", "write", path="notes.txt", content="one\n")]},
            finish="tool_calls",
        ),
        openai_response(message={"role": "assistant", "content": "done"}, finish="stop"),
        openai_response(
            message={
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    _call("write-2", "write", path="first.txt", content="first\n"),
                    _call("write-3", "write", path="second.txt", content="second\n"),
                ],
            },
            finish="tool_calls",
        ),
        openai_response(message={"role": "assistant", "content": "done"}, finish="stop"),
    ]


@contextmanager
def _provider(script: list[dict[str, object]] | None = None) -> Generator[OpenAILoopbackServer]:
    with loopback_server(_replies() if script is None else script) as server:
        yield server


def _configure(
    workspace: Path,
    server: OpenAILoopbackServer,
    plugin: Path,
    *,
    approval_mode: str = "yolo",
    enable_files: bool = False,
    enable_eval: bool = False,
) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    disabled = {
        name: {"enabled": False} for name in _DISABLED_PLUGINS if not ((enable_files and name == "files") or (enable_eval and name == "eval"))
    }
    plugins: dict[str, object] = {**disabled, "tally-counter": {"path": str(plugin)}}
    if enable_eval:
        plugins["eval"] = {"enabled": True}
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": "endpoint/test-model"},
                "policy": {"approval_mode": approval_mode},
                "providers": {"endpoint": {"api_key": "loopback-test-key", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                "plugins": plugins,
            }
        ),
        encoding="utf-8",
    )


@contextmanager
def _client(arm: str, workspace: Path, state: Path) -> Generator[SessionTransport]:
    if arm == "local":
        with open_core(workspace, state_dir=state) as core:
            yield CoreLocalClient(core, workspace=workspace)
        return
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    app = create_core_app(workspace=workspace, state_dir=state, bearer_token="conformance-token")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    worker = threading.Thread(target=server.run, daemon=True)
    worker.start()
    deadline = time.monotonic() + 20
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    client = CoreRpcClient(f"http://127.0.0.1:{port}", token="conformance-token")
    try:
        yield client
    finally:
        client.close()
        server.should_exit = True
        worker.join(timeout=10)


@pytest.fixture(params=["local", "remote"])
def arm_client(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[tuple[str, SessionTransport, Path, Path]]:
    plugin = tmp_path / "tally-counter"
    shutil.copytree(_EXAMPLE, plugin, ignore=shutil.ignore_patterns("__pycache__"))
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    with _provider() as server:
        _configure(workspace, server, plugin)
        with _client(request.param, workspace, state) as client:
            yield request.param, client, workspace, state


@pytest.fixture(params=["local", "remote"])
def write_approval_client(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[SessionTransport]:
    plugin = tmp_path / "tally-counter"
    shutil.copytree(_EXAMPLE, plugin, ignore=shutil.ignore_patterns("__pycache__"))
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    with _provider(_write_replies()) as server:
        _configure(workspace, server, plugin, approval_mode="ask", enable_files=True)
        with _client(request.param, workspace, state) as client:
            yield client


def test_session_references_are_safe_on_both_client_arms(arm_client: tuple[str, SessionTransport, Path, Path]) -> None:
    _, client, workspace, state = arm_client
    first = client.create_session("common-aaaaaaaa")
    second = client.create_session("common-bbbbbbbb")
    wildcard = client.create_session("literal%value")
    client.create_session("literalXvalue")
    assert client.resolve_session("common-a").session_id == first.session_id
    assert client.resolve_session("literal%").session_id == wildcard.session_id
    with pytest.raises(
        ClientError,
        match=r"ambiguous session prefix.*common-aaaaaaaa.*common-bbbbbbbb|ambiguous session prefix.*common-bbbbbbbb.*common-aaaaaaaa",
    ):
        client.resolve_session("common-")
    assert client.resolve_session("latest").session_id == "literalXvalue"
    client.set_session_archived("literalXvalue", archived=True)
    assert client.resolve_session("latest", include_archived=False).session_id == wildcard.session_id
    assert client.resolve_session("literalXvalue", include_archived=False).archived_at is not None
    client.set_session_archived(second.session_id, archived=True)
    assert client.resolve_session("common-", include_archived=False).session_id == first.session_id
    with pytest.raises(ClientError, match="ambiguous session prefix"):
        client.resolve_session("common-", include_archived=True)
    assert client.resolve_session("common-b", include_archived=True).session_id == second.session_id
    with pytest.raises(ClientError, match="unknown session"):
        client.resolve_session("unavailable")
    with SqliteStore(state / "voidcode.db") as store:
        revision = store.workspace_current(str(workspace))
        assert revision is not None
        foreign = str(workspace.parent / "foreign")
        store.record_workspace_revision(foreign, revision)
        store.create_session("common-foreign", foreign, revision)
    with pytest.raises(ClientError, match="belongs to another workspace"):
        client.resolve_session("common-foreign")
    with pytest.raises(ClientError, match="unknown session"):
        client.resolve_session("common-f")
    local_longer = client.create_session("common-foreign-extra")
    with pytest.raises(ClientError, match="belongs to another workspace"):
        client.resolve_session("common-foreign")
    assert client.resolve_session("common-foreign-e").session_id == local_longer.session_id


def test_delegated_child_parent_roundtrips_both_client_arms(arm_client: tuple[str, SessionTransport, Path, Path]) -> None:
    _, client, workspace, state = arm_client
    root = client.create_session("lineage-root")
    with SqliteStore(state / "voidcode.db") as store:
        revision = store.workspace_current(str(workspace))
        assert revision is not None
        store.create_child_session(
            "lineage-child",
            str(workspace),
            revision,
            parent_session_id=root.session_id,
            root_session_id=root.session_id,
            depth=1,
            birth={"root_id": "captured-action", "root_action_budget": None},
        )
    rows = {row.session_id: row for row in client.list_sessions()}
    child = rows["lineage-child"]
    assert child.parent_session_id == root.session_id
    assert child.forked_from_session_id is None
    assert client.get_session(child.session_id) == child
    assert client.resolve_session("lineage-c") == child
    assert rows[root.session_id].parent_session_id is None
    assert "parent_session_id" not in rows[root.session_id].as_payload()
    assert type(child).from_payload(child.as_payload()) == child


def test_reversible_archive_on_both_client_arms(arm_client: tuple[str, SessionTransport, Path, Path]) -> None:
    _, client, _, _ = arm_client
    session = client.create_session("branch")
    archived = client.set_session_archived(session.session_id, archived=True)
    assert archived.archived_at is not None
    assert client.list_sessions() == []
    assert client.list_sessions(include_archived=True) == [archived]
    assert client.get_session(session.session_id) == archived
    assert client.show(session.session_id)["archived_at"] == archived.archived_at
    plan = client.session_prune_plan(session.session_id)
    assert plan.archived_at == archived.archived_at
    assert plan.session_count == plan.event_count == 1
    assert plan.known_blockers == ()
    gc_plan = client.state_gc_plan(spool_age_days=7)
    assert gc_plan.artifacts == ()
    assert gc_plan.applied is False
    assert gc_plan.process_spool == ()
    assert gc_plan.local_scratch == ()
    with pytest.raises(ClientError) as refused:
        client.run(session.session_id, RunSpec(prompt="Run after restoring the branch"))
    assert refused.value.code == "session_archived"

    restored = client.set_session_archived(session.session_id, archived=False)
    assert restored.archived_at is None
    assert client.list_sessions() == [restored]
    assert client.run(session.session_id, RunSpec(prompt="Run after restoring the branch")).status == "completed"


def test_run_and_resume_forward_interaction(write_approval_client: SessionTransport) -> None:
    from voidcode.sdk.tools import ToolFailure, ToolSuccess
    from voidcode.sdk.transcript import TranscriptTool

    client = write_approval_client
    session = client.create_session("unattended-run")
    result = client.run(session.session_id, RunSpec(prompt="write one", interaction="unattended"))
    assert result.status == "completed", result.error
    assert result.pending_approval is None
    tools = [entry.content for entry in client.transcript(session.session_id).entries if isinstance(entry.content, TranscriptTool)]
    assert len(tools) == 1
    assert isinstance(tools[0].result, ToolFailure)
    assert "approval is unsupported while unattended" in tools[0].result.error

    parked_session = client.create_session("resume-override")
    parked = client.run(parked_session.session_id, RunSpec(prompt="write twice"))
    assert parked.status == "waiting"
    assert parked.pending_approval is not None
    assert parked.pending_approval.call.tool_name == "write"
    resumed = client.resume(
        parked_session.session_id,
        ResumeSpec(
            approval_request_id=parked.pending_approval.request_id,
            decision="allow",
            interaction="unattended",
        ),
    )
    assert resumed.status == "completed", resumed.error
    tools = [entry.content for entry in client.transcript(parked_session.session_id).entries if isinstance(entry.content, TranscriptTool)]
    assert len(tools) == 2
    assert isinstance(tools[0].result, ToolSuccess)
    assert isinstance(tools[1].result, ToolFailure)
    assert "approval is unsupported while unattended" in tools[1].result.error


def _stored_total(state: Path, session_id: str) -> int | None:
    from collections.abc import Mapping

    store = SqliteStore(state / "voidcode.db")
    try:
        payload, _ = store.plugin_state("tally-counter", "session", session_id)
    finally:
        store.close()
    if payload is None:
        return None
    assert isinstance(payload, Mapping)
    total = payload["total"]
    assert type(total) is int
    return total


def _stored_events(state: Path, session_id: str) -> tuple[StoredEvent, ...]:
    store = SqliteStore(state / "voidcode.db")
    try:
        return store.events(session_id)
    finally:
        store.close()


def test_command_mutates_durable_state_and_stale_revision_has_no_effect(
    arm_client: tuple[str, SessionTransport, Path, Path],
) -> None:
    _, client, workspace, state = arm_client
    session = client.create_session("tally-session")
    catalog = client.command_catalog()
    first = client.invoke_command(session.session_id, "tally", {"delta": 3}, expected_revision=catalog.revision_id)
    assert first.status == "ok"
    assert _stored_total(state, session.session_id) == 3
    with pytest.raises(ClientError) as stale:
        client.invoke_command(session.session_id, "tally", {"delta": 100}, expected_revision="not-the-displayed-revision")
    assert stale.value.status_code == 409 and stale.value.code == "stale_revision"
    assert _stored_total(state, session.session_id) == 3


def test_run_drives_tool_and_history_pages_advance(arm_client: tuple[str, SessionTransport, Path, Path]) -> None:
    from voidcode.sdk.provider import ProviderMessage
    from voidcode.sdk.transcript import TranscriptEntry, TranscriptTool

    _, client, _, state = arm_client
    session = client.create_session("tally-session")
    catalog = client.command_catalog()
    client.invoke_command(session.session_id, "tally", {"delta": 3}, expected_revision=catalog.revision_id)
    result = client.run(session.session_id, RunSpec(prompt="add five to the tally"))
    assert result.status == "completed"
    assert result.output == "tally updated"
    assert _stored_total(state, session.session_id) == 8
    # limit=1 forces single-source steps including bookkeeping-only pages:
    # the paged union must equal one full page: no missing, dup, or reorder.
    from voidcode.sdk.tools import TextOutput

    seen: list[TranscriptEntry] = []
    cursor = 0
    saw_empty = False
    for _ in range(40):
        page = client.transcript(session.session_id, after_sequence=cursor, limit=1)
        assert page.next_sequence > cursor
        assert page.source_events >= 1
        if not page.entries:
            saw_empty = True
        seen.extend(page.entries)
        cursor = page.next_sequence
        if not page.has_more:
            break
    else:
        raise AssertionError("transcript walk never terminated")
    assert saw_empty
    full = client.transcript(session.session_id, after_sequence=0)
    assert [entry.sequence for entry in seen] == [entry.sequence for entry in full.entries]
    assert [type(entry.content).__name__ for entry in seen] == [type(entry.content).__name__ for entry in full.entries]
    user_message = next(entry.content for entry in seen if isinstance(entry.content, ProviderMessage))
    assert isinstance(user_message, ProviderMessage)
    assert user_message.content == "add five to the tally"
    tool = next(entry for entry in seen if isinstance(entry.content, TranscriptTool))
    assert isinstance(tool.content, TranscriptTool)
    assert tool.content.call.tool_name == "tally_add"
    assert isinstance(tool.content.result.output, TextOutput)
    assert "tally is now 8" in tool.content.result.output.text
    history = client.context_history(session.session_id)
    assert history.reached_end
    assert history.records[0].sequence == 1


def test_root_budget_grant_and_resume_cross_local_and_rpc_clients(
    arm_client: tuple[str, SessionTransport, Path, Path],
) -> None:
    _, client, _, state = arm_client
    session = client.create_session("budget-session")
    limited = client.run(
        session.session_id,
        RunSpec(prompt="add five to the tally", max_steps=2, root_action_budget=1),
    )
    assert limited.status == "interrupted"
    assert limited.budget_exhaustion is not None
    assert limited.budget_exhaustion.dimension == "root_actions"
    assert limited.budget_exhaustion.consumed == 1
    assert _stored_total(state, session.session_id) == 5

    resumed = client.resume(
        session.session_id,
        ResumeSpec(extend_root_actions=1, root_action_grant_id="client-grant"),
    )
    assert resumed.status == "completed", resumed.error
    assert _stored_total(state, session.session_id) == 5


@pytest.mark.parametrize("arm", ["local", "remote"])
def test_eval_composition_crosses_client_boundaries_and_persists_namespace(arm: str, tmp_path: Path) -> None:
    from voidcode.core.events import EventType
    from voidcode.sdk._client_run_models import RunResult
    from voidcode.sdk.codec import decode_tool_result
    from voidcode.sdk.tools import TextOutput, ToolSuccess

    plugin = tmp_path / "tally-counter"
    shutil.copytree(_EXAMPLE, plugin, ignore=shutil.ignore_patterns("__pycache__"))
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    with _provider(_eval_replies()) as server:
        _configure(workspace, server, plugin, approval_mode="ask", enable_files=True, enable_eval=True)
        (workspace / "value.txt").write_text("governed read\n", encoding="utf-8")
        with _client(arm, workspace, state) as client:
            session = client.create_session("eval-session")

            def run_approved_cell(prompt: str) -> tuple[str, RunResult]:
                parked = client.run(session.session_id, RunSpec(prompt=prompt))
                assert parked.status == "waiting" and parked.pending_approval is not None
                approved = client.resume(
                    session.session_id,
                    ResumeSpec(approval_request_id=parked.pending_approval.request_id, decision="allow"),
                )
                assert approved.status == "waiting" and approved.pending_composition is not None
                decoded = RunResult.from_payload(approved.as_payload())
                assert decoded.pending_composition == approved.pending_composition
                composition_id = approved.pending_composition.composition_id
                assert isinstance(composition_id, str) and composition_id
                return composition_id, approved

            def completed_eval_events() -> list[StoredEvent]:
                return [
                    event
                    for event in _stored_events(state, session.session_id)
                    if event.event_type == EventType.TOOL_COMPLETED
                    and isinstance(event.payload.get("call"), Mapping)
                    and as_mapping(event.payload["call"], what="call").get("tool_name") == "eval"
                ]

            def wait_for_eval_count(count: int) -> list[StoredEvent]:
                wait_for(
                    lambda: (
                        len(completed_eval_events()) >= count
                        and len([event for event in _stored_events(state, session.session_id) if event.event_type == EventType.COMPOSITION_SETTLED])
                        >= count
                    ),
                    what=f"{count} settled eval cells",
                )
                return completed_eval_events()

            def finish_parent_turn() -> None:
                if client.get_session(session.session_id).status == "waiting":
                    continued = client.resume(session.session_id, ResumeSpec())
                    assert continued.status == "completed", continued.error
                wait_for(
                    lambda: client.get_session(session.session_id).status == "completed",
                    what="eval parent turn completion",
                )

            first_id, first_result = run_approved_cell("run the first Python cell")
            first_events = wait_for_eval_count(1)
            assert first_result.pending_composition is not None
            first_request = next(
                event
                for event in _stored_events(state, session.session_id)
                if event.event_type == EventType.COMPOSITION_REQUESTED and event.payload.get("composition_id") == first_id
            )
            assert first_request.payload["tool_name"] == "eval"
            first_tool = decode_tool_result(as_mapping(first_events[0].payload["result"], what="result"))
            assert isinstance(first_tool, ToolSuccess) and isinstance(first_tool.output, TextOutput)
            assert "counter 1" in first_tool.output.text
            nested_reads = [
                event
                for event in _stored_events(state, session.session_id)
                if event.event_type == EventType.TOOL_COMPLETED
                and isinstance(event.payload.get("call"), Mapping)
                and as_mapping(event.payload["call"], what="call").get("tool_name") == "read"
            ]
            assert len(nested_reads) == 1

            finish_parent_turn()
            second_id, second_result = run_approved_cell("inspect the persistent namespace")
            second_events = wait_for_eval_count(2)
            assert second_result.pending_composition is not None
            second_request = next(
                event
                for event in _stored_events(state, session.session_id)
                if event.event_type == EventType.COMPOSITION_REQUESTED and event.payload.get("composition_id") == second_id
            )
            assert second_request.payload["tool_name"] == "eval"
            second_tool = decode_tool_result(as_mapping(second_events[1].payload["result"], what="result"))
            assert isinstance(second_tool, ToolSuccess) and isinstance(second_tool.output, TextOutput)
            assert "counter 1" in second_tool.output.text
            assert len(nested_reads) == 1
            finish_parent_turn()


@pytest.mark.parametrize("arm", ["local", "remote"])
def test_typed_ask_receipt_answers_real_model_question(arm: str, tmp_path: Path) -> None:
    from voidcode.sdk import AskMultiSelect, PendingAsk, RunResult

    plugin = tmp_path / "tally-counter"
    shutil.copytree(_EXAMPLE, plugin, ignore=shutil.ignore_patterns("__pycache__"))
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    questions = [
        {"kind": "field", "name": "focus", "label": "Focus", "field_type": "text"},
        {"kind": "multi", "name": "tags", "label": "Tags", "options": [{"id": "a", "label": "A", "recommended": True}]},
    ]
    replies = [
        openai_response(
            message={
                "role": "assistant",
                "content": None,
                "tool_calls": [_call("ask-1", "ask", title="Preferences", questions=questions)],
            },
            finish="tool_calls",
        ),
        openai_response(message={"role": "assistant", "content": "ASK-OK"}, finish="stop"),
    ]
    with _provider(replies) as server:
        _configure(workspace, server, plugin)
        with _client(arm, workspace, state) as client:
            session = client.create_session("typed-ask")
            result = client.run(session.session_id, RunSpec("Get my preferences"))
            assert result.status == "waiting", result.error
            gate = result.pending_ask
            assert isinstance(gate, PendingAsk)
            assert gate.request.title == "Preferences"
            assert isinstance(gate.request.questions[1], AskMultiSelect)
            assert gate.request.questions[1].options[0].recommended
            assert RunResult.from_payload(result.as_payload()) == result
            resolved = client.answer_ask(
                session.session_id,
                gate.request.request_id,
                {"focus": "synthetic", "tags": ["a"]},
                expected_revision=gate.request.revision_id,
            )
            assert resolved.status == "completed" and resolved.output == "ASK-OK"
        assert len(server.requests) == 2


def test_stream_frames_carry_typed_transcript(arm_client: tuple[str, SessionTransport, Path, Path]) -> None:
    from voidcode.sdk._client_frames import (
        EventFrame,
        HeadFrame,
    )
    from voidcode.sdk.provider import ProviderMessage, ProviderTurnResult

    _, client, _, _ = arm_client
    session = client.create_session("tally-session")
    client.run(session.session_id, RunSpec(prompt="add five to the tally"))

    async def collect_events() -> list[tuple[int, str, object]]:
        out: list[tuple[int, str, object]] = []
        async for frame in client.events_stream(session.session_id, follow=False):
            events = frame.events if isinstance(frame, HeadFrame) else (frame.event,) if isinstance(frame, EventFrame) else ()
            for event in events:
                out.append((event.sequence, event.type, None if event.transcript is None else event.transcript.content))
        return out

    rows = asyncio.run(collect_events())
    assert [sequence for sequence, _, _ in rows] == sorted(sequence for sequence, _, _ in rows)
    by_type = {event_type: content for _, event_type, content in rows}
    user = by_type["core.user_message"]
    assert isinstance(user, ProviderMessage)
    assert user.content == "add five to the tally"
    turn = by_type["core.model_turn"]
    assert isinstance(turn, ProviderTurnResult)
    assert turn.output == "tally updated"


def test_invalid_inputs_refused_identically(arm_client: tuple[str, SessionTransport, Path, Path]) -> None:
    _, client, _, _ = arm_client
    session = client.create_session()
    catalog = client.command_catalog()
    with pytest.raises(ClientError) as bad_id:
        client.get_session("has/slash")
    assert bad_id.value.status_code == 400 and bad_id.value.code == "invalid_params"
    with pytest.raises(ClientError) as empty_id:
        client.create_session("")
    assert empty_id.value.status_code == 400 and empty_id.value.code == "invalid_params"
    with pytest.raises(ValueError, match="max_steps"):
        client.run(session.session_id, RunSpec(prompt="hi", max_steps=0))
    with pytest.raises(ValueError, match="max_steps"):
        client.run(session.session_id, RunSpec(prompt="hi", max_steps=True))  # type: ignore[arg-type]
    with pytest.raises(ClientError) as bad_decision:
        client.confirm(session.session_id, "req-1", "maybe", expected_revision=catalog.revision_id)  # ty: ignore[invalid-argument-type]  # deliberate invalid decision for runtime refusal
    assert bad_decision.value.status_code == 400 and bad_decision.value.code == "invalid_params"
    with pytest.raises(ValueError, match="prompt"):
        client.run(session.session_id, RunSpec(prompt="   "))

    followups = client.list_followups(session.session_id)
    assert followups.session_id == session.session_id and followups.followups == ()
    with pytest.raises(ClientError) as empty_rev:
        client.withdraw_followup(session.session_id, "cid-1", expected_revision="")
    assert empty_rev.value.status_code == 400 and empty_rev.value.code == "invalid_params"
    with pytest.raises(ClientError) as empty_cid:
        client.withdraw_followup(session.session_id, "", expected_revision=catalog.revision_id)
    assert empty_cid.value.status_code == 400 and empty_cid.value.code == "invalid_params"
    with pytest.raises(ClientError) as stale_withdraw:
        client.withdraw_followup(session.session_id, "cid-1", expected_revision="not-the-displayed-revision")
    assert stale_withdraw.value.status_code == 409 and stale_withdraw.value.code == "stale_revision"
    with pytest.raises(ClientError) as missing_withdraw:
        client.withdraw_followup(session.session_id, "cid-1", expected_revision=catalog.revision_id)
    assert missing_withdraw.value.status_code == 404


def test_sse_preserves_business_tool_body() -> None:
    """Consumer regression: an opaque tool body survives the RPC wire unwrapped."""
    from voidcode.core.storage.store import StoredEvent
    from voidcode.sdk._client_common import StreamEvent
    from voidcode.sdk.codec import encode_tool_call, encode_tool_result
    from voidcode.sdk.tools import OpaqueToolBody, TextOutput, ToolCall, ToolSuccess
    from voidcode.sdk.transcript import TranscriptTool
    from voidcode.transport.projection import event_payload

    body = OpaqueToolBody({"marker": 1})
    call = ToolCall("read", {"path": "x"}, "c1")
    completed = StoredEvent(
        "s",
        9,
        "r",
        "core.tool_completed",
        "core",
        "agent",
        "v",
        {"batch_sequence": 4, "call": encode_tool_call(call), "result": encode_tool_result(ToolSuccess("read", TextOutput("hi"), body))},
    )
    stream_entry = StreamEvent.from_payload(event_payload("s", completed)).transcript
    assert stream_entry is not None and isinstance(stream_entry.content, TranscriptTool)
    assert stream_entry.content.result.body is not None
    assert dict(stream_entry.content.result.body.structured_content) == {"marker": 1}
    bookkeeping = StoredEvent("s", 10, "r", "plugin.probe.tick", "core", "agent", "v", {})
    assert StreamEvent.from_payload(event_payload("s", bookkeeping)).transcript is None


@pytest.mark.parametrize("stopped_args", [{"confirmed": True}, {"confirmed": False}])
@pytest.mark.parametrize("event_type", ["core.tool_completed", "core.tool_interrupted"])
def test_cancelled_tool_records_decode_through_sse_and_keep_execution_flags(event_type: str, stopped_args: dict[str, bool]) -> None:
    """Cancelled tools keep their confirmed/unconfirmed stop across the RPC wire."""
    from voidcode.core.storage.store import StoredEvent
    from voidcode.sdk._client_common import StreamEvent
    from voidcode.sdk.codec import encode_tool_call, encode_tool_result
    from voidcode.sdk.tools import ConfirmedStop, TextOutput, ToolCall, ToolFailure, UnconfirmedStop
    from voidcode.sdk.transcript import TranscriptTool
    from voidcode.transport.projection import event_payload

    stopped = ConfirmedStop(True) if stopped_args["confirmed"] else UnconfirmedStop(True)
    failure = ToolFailure("read", "cancelled", TextOutput("no"), None, None, stopped, None, ())
    event = StoredEvent(
        "s",
        11,
        "r",
        event_type,
        "core",
        "agent",
        "v",
        {"batch_sequence": 4, "call": encode_tool_call(ToolCall("read", {}, "c1")), "result": encode_tool_result(failure)},
    )
    content = StreamEvent.from_payload(event_payload("s", event)).transcript
    assert content is not None and isinstance(content.content, TranscriptTool)
    result = content.content.result
    assert isinstance(result, ToolFailure) and result.execution is not None
    assert result.execution.execution_stopped == stopped.execution_stopped
    assert result.execution.cancellation_signalled is True
    assert result.execution.side_effect_state == ("settled" if stopped.execution_stopped else "unknown")


def test_latest_selects_root_and_explicit_child_references_still_resolve(arm_client: tuple[str, SessionTransport, Path, Path]) -> None:
    _, client, workspace, state = arm_client
    older = client.create_session("older-root")
    recent = client.create_session("recent-root")
    with SqliteStore(state / "voidcode.db") as store:
        revision = store.workspace_current(str(workspace))
        assert revision is not None
        store.create_child_session(
            "delegated-child",
            str(workspace),
            revision,
            parent_session_id=recent.session_id,
            root_session_id=recent.session_id,
            depth=1,
            birth={"root_id": "synthetic-root", "root_action_budget": None},
        )
    assert client.list_sessions()[0].session_id == "delegated-child"
    assert client.resolve_session("latest", include_archived=False).session_id == recent.session_id
    assert client.resolve_session("delegated-child").session_id == "delegated-child"
    assert client.resolve_session("delegated-").session_id == "delegated-child"
    client.set_session_archived(recent.session_id, archived=True)
    assert client.resolve_session("latest", include_archived=False).session_id == older.session_id
    assert client.resolve_session("latest", include_archived=True).session_id == recent.session_id


def _append_replay_events(state: Path, session_id: str, count: int) -> None:
    from voidcode.core.storage.store import EventDraft, SessionStatus

    with SqliteStore(state / "voidcode.db") as store:
        row = store.session(session_id)
        store.commit_staged(
            session_id,
            run_id="replay-test",
            revision_id=row.active_revision_id,
            events=tuple(EventDraft("probe.bookkeeping", "probe", "probe", {"value": "x" * 4096}) for _ in range(count)),
            status=SessionStatus.COMPLETED,
        )


@pytest.mark.parametrize("after,tail_limit,start", [(0, None, 1), (100, 20, 101), (0, 200, 313)])
def test_stream_replay_head_is_bounded(arm_client: tuple[str, SessionTransport, Path, Path], after: int, tail_limit: int | None, start: int) -> None:
    from voidcode.sdk._client_frames import EventFrame, HeadFrame

    _, client, _, state = arm_client
    sid = client.create_session().session_id
    _append_replay_events(state, sid, 512)

    async def collect() -> None:
        frames = [frame async for frame in client.events_stream(sid, after, follow=False, tail_limit=tail_limit)]
        head = frames[0]
        assert isinstance(head, HeadFrame)
        assert 0 < len(head.events) <= 100
        assert head.session.last_event_sequence == 512
        if start > 1:
            assert head.hydration is not None
            assert head.hydration.through_sequence == start - 1
            assert head.hydration.skipped_events == (start - 1 if after == 0 else 0)
        else:
            assert head.hydration is None
        sequences = [event.sequence for event in head.events]
        for frame in frames[1:]:
            assert isinstance(frame, EventFrame)
            sequences.append(frame.event.sequence)
        assert sequences == list(range(start, 513))

    asyncio.run(collect())


@pytest.mark.parametrize("tail_limit", [None, 20])
def test_stream_finite_replay_stops_at_captured_tip(
    arm_client: tuple[str, SessionTransport, Path, Path], monkeypatch: pytest.MonkeyPatch, tail_limit: int | None
) -> None:
    from voidcode.core.engine import Core
    from voidcode.sdk._client_frames import EventFrame, HeadFrame
    from voidcode.sdk._session_row import SessionRow

    _, client, _, state = arm_client
    sid = client.create_session().session_id
    _append_replay_events(state, sid, 130)
    original = Core.session_row
    appended = False

    def capture_then_append(core: Core, session_id: str) -> SessionRow:
        nonlocal appended
        row = original(core, session_id)
        if session_id == sid and not appended:
            appended = True
            _append_replay_events(state, sid, 1)
        return row

    monkeypatch.setattr(Core, "session_row", capture_then_append)

    async def collect() -> None:
        frames = [frame async for frame in client.events_stream(sid, follow=False, tail_limit=tail_limit)]
        head = frames[0]
        assert isinstance(head, HeadFrame)
        assert appended and head.session.last_event_sequence == 130
        sequences = [event.sequence for event in head.events]
        for frame in frames[1:]:
            assert isinstance(frame, EventFrame)
            sequences.append(frame.event.sequence)
        start = 111 if tail_limit else 1
        assert sequences == list(range(start, 131))
        if tail_limit:
            assert head.hydration is not None
            assert head.hydration.through_sequence == 110
        later = [frame async for frame in client.events_stream(sid, 130, follow=False)]
        assert len(later) == 1 and isinstance(later[0], HeadFrame)
        assert [event.sequence for event in later[0].events] == [131]

    asyncio.run(collect())


def test_stream_follow_replays_backlog_and_concurrent_append(arm_client: tuple[str, SessionTransport, Path, Path]) -> None:
    from contextlib import aclosing

    from voidcode.sdk._client_frames import EventFrame, HeadFrame

    _, client, _, state = arm_client
    sid = client.create_session().session_id
    _append_replay_events(state, sid, 130)

    async def collect() -> None:
        async with asyncio.timeout(10), aclosing(client.events_stream(sid)) as stream:
            head = await anext(stream)
            assert isinstance(head, HeadFrame)
            assert len(head.events) <= 100
            assert head.session.last_event_sequence == 130
            sequences = [event.sequence for event in head.events]
            _append_replay_events(state, sid, 1)
            async for frame in stream:
                assert isinstance(frame, EventFrame)
                sequences.append(frame.event.sequence)
                if frame.event.sequence == 131:
                    break
            assert sequences == list(range(1, 132))

    asyncio.run(collect())


def test_async_session_handle_never_recreates_missing_session(arm_client: tuple[str, SessionTransport, Path, Path]) -> None:
    from contextlib import nullcontext

    from voidcode.client import Client, Session

    _, transport, _, _ = arm_client

    async def exercise() -> None:
        async with Client(nullcontext(transport)) as client:
            with pytest.raises(ClientError) as absent:
                await client.session("absent")
            assert absent.value.status_code == 404
            assert absent.value.code == "unknown_session"
            # A handle obtained before external deletion must not recreate a session.
            # The synthetic missing identity tests the same transport admission guard.
            stale = Session(client, "absent")
            with pytest.raises(ClientError) as missing_run:
                await stale.run("Do not recreate")
            assert missing_run.value.status_code == 404
            assert missing_run.value.code == "unknown_session"
            assert await client.list_sessions() == []
            session = await client.create_session("known")
            assert session.id == "known"
            with pytest.raises(ClientError) as duplicate:
                await client.create_session("known")
            assert duplicate.value.status_code == 409
            assert duplicate.value.code == "session_exists"
            assert (await client.session("kno")).id == session.id
            assert (await session.info()).turn == 0
            outcome = await session.run("add five")
            assert outcome.status == "completed"
            assert outcome.output == "tally updated"
            assert (await session.info()).turn == 1
            competing = await asyncio.gather(client.create_session("race"), client.create_session("race"), return_exceptions=True)
            created = [entry for entry in competing if isinstance(entry, Session)]
            refused = [entry for entry in competing if isinstance(entry, ClientError)]
            assert len(created) == len(refused) == 1
            assert created[0].id == "race"
            assert (refused[0].status_code, refused[0].code) == (409, "session_exists")
            assert {row.session_id for row in await client.list_sessions()} == {"known", "race"}
        with pytest.raises(ClientError) as closed:
            await session.info()
        assert closed.value.code == "client_closed"

    asyncio.run(exercise())
