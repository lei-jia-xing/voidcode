"""Structured agent terminal results through the public Local/RPC client."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from threading import Event

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.polling import wait_for
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.client import Client, QueuedSubmission, RunHandle
from voidcode.config import dumps_toml
from voidcode.sdk import ApprovalDecision, ClientError, RunAdmission, RunSpec
from voidcode.transport.server import read_server_handoff

_SCHEMA = {"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]}
_SCHEMA_NOTE = "When giving your final answer"
_TOKEN = "terminal-output-loopback"


def _answer(text: str) -> dict[str, object]:
    return openai_response(message={"role": "assistant", "content": text}, finish="stop")


def _tool(tool: str, arguments: dict[str, object]) -> dict[str, object]:
    return openai_response(
        message={
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call-1", "type": "function", "function": {"name": tool, "arguments": json.dumps(arguments)}}],
        },
        finish="tool_calls",
    )


@contextmanager
def _client(tmp_path: Path, server: OpenAILoopbackServer, remote: bool) -> Generator[Client]:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    (workspace / "input.txt").write_text("fixture", encoding="utf-8")
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "model": {"model": "endpoint/test-model"},
                "providers": {"endpoint": {"api_key": "loopback", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                "plugins": bundled_plugin_config("providers", "files"),
                "policy": {"approval_mode": "ask"},
            }
        ),
        encoding="utf-8",
    )
    if not remote:
        yield Client.local(workspace, state_dir=state)
        return
    process = subprocess.Popen(
        [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), "serve", "--port", "0", "--bearer-token", _TOKEN],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for(lambda: read_server_handoff(state) is not None, what="terminal output server")
        handoff = read_server_handoff(state)
        assert handoff is not None and isinstance(endpoint := handoff["endpoint"], str)

        async def healthy() -> bool:
            try:
                async with Client.remote(endpoint, token=_TOKEN) as client:
                    return (await client.health()).status == "ok"
            except ClientError:
                return False

        wait_for(lambda: asyncio.run(healthy()), what="terminal output server health")
        yield Client.remote(endpoint, token=_TOKEN)
    finally:
        process.terminate()
        process.wait(timeout=15)


@pytest.mark.parametrize("remote", [False, True])
def test_run_structured_terminal_and_approval_resume(tmp_path: Path, remote: bool) -> None:
    valid = '{"value":7}'
    duplicate = '{"value":1,"value":2}'
    malformed = '```json\n{"value":7}\n```'
    invalid = '{"value":"unexpected"}'
    replies = [
        _answer(valid),
        _answer(duplicate),
        _answer(malformed),
        _answer("ordinary text"),
        _tool("write", {"path": "proof.txt", "content": "committed"}),
        _answer(invalid),
    ]
    with loopback_server(replies) as server, _client(tmp_path, server, remote) as client:

        async def exercise() -> None:
            async with client:
                session = await client.create_session("demo")
                initial = await session.info()
                for bad in ({"$ref": "#/$defs/missing"}, {"examples": ["x" * (64 * 1024)]}):
                    with pytest.raises(ValueError):
                        await session.run(RunSpec("invalid schema", output_schema=bad))
                assert (await session.info()).last_event_sequence == initial.last_event_sequence
                assert server.requests == []
                handle = await session.start(RunSpec("structured", output_schema=_SCHEMA))
                assert isinstance(handle, RunHandle)
                first = await handle.wait()
                assert first.status == "completed" and first.output == valid
                assert first.output_data == {"value": 7} and first.output_parse_error is None
                recovered = await session.attach_run(handle.admission)
                assert (await recovered.wait()).output_data == {"value": 7}
                for raw in (duplicate, malformed):
                    failed = await session.run(RunSpec("reject output", output_schema=_SCHEMA))
                    assert failed.status == "failed" and failed.output == raw and failed.output_data is None
                    assert failed.output_parse_error is not None and failed.output_parse_error.kind == "invalid_json"
                    assert isinstance(failed.admission, RunAdmission)
                    restored = await (await session.attach_run(failed.admission)).wait()
                    assert restored.output == raw and restored.output_parse_error == failed.output_parse_error
                ordinary = await session.run("ordinary")
                assert ordinary.status == "completed" and ordinary.output == "ordinary text"
                assert ordinary.output_data is None and ordinary.output_parse_error is None
                parked = await session.run(RunSpec("write and report", output_schema=_SCHEMA))
                assert parked.status == "waiting" and parked.pending_approval is not None
                assert not (tmp_path / "workspace" / "proof.txt").exists()
                resumed = await session.resume(approval=ApprovalDecision(parked.pending_approval.request_id, "allow"))
                assert resumed.status == "failed" and resumed.output == invalid
                assert resumed.output_parse_error is not None and resumed.output_parse_error.kind == "schema_violation"
                assert resumed.output_parse_error.path == "$.value"
                assert (tmp_path / "workspace" / "proof.txt").read_text(encoding="utf-8") == "committed"

        asyncio.run(exercise())
        assert len(server.requests) == 6
        assert [_SCHEMA_NOTE in json.dumps(request) for request in server.requests] == [True, True, True, False, True, True]
        assert any(entry.get("role") == "user" and entry.get("content") == "structured" for entry in server.requests[0]["messages"])


@pytest.mark.parametrize("remote", [False, True])
def test_schema_bearing_queue_remains_separate(tmp_path: Path, remote: bool) -> None:
    arrived, release = Event(), Event()
    replies = [_tool("read", {"path": "input.txt"}), _answer("ordinary completed"), _answer('{"value":9}')]

    def hold(_payload: Mapping[str, object], index: int) -> dict[str, object] | None:
        if index == 1:
            arrived.set()
            assert release.wait(20)
        return None

    with loopback_server(replies) as server, _client(tmp_path, server, remote) as client:
        server.before_reply = hold

        async def exercise() -> None:
            async with client:
                session = await client.create_session("queue")
                first = await session.start("active")
                assert isinstance(first, RunHandle)
                try:
                    async with asyncio.timeout(8):
                        while not arrived.is_set():
                            await asyncio.sleep(0.01)
                    queued = await session.start(RunSpec("separate schema turn", output_schema=_SCHEMA))
                    assert isinstance(queued, QueuedSubmission)
                    ordinary = await session.start("ordinary steering")
                    assert isinstance(ordinary, QueuedSubmission)
                finally:
                    release.set()
                initial = await first.wait()
                assert initial.output == "ordinary completed" and initial.output_data is None
                async with asyncio.timeout(15):
                    while True:
                        current = await session.info()
                        if current.status == "completed" and current.run_id != first.id:
                            break
                        await asyncio.sleep(0.01)
                from voidcode.sdk import EventFrame, HeadFrame

                events = []
                async with session.events(follow=False) as frames:
                    async for frame in frames:
                        if isinstance(frame, HeadFrame):
                            events.extend(frame.events)
                        elif isinstance(frame, EventFrame):
                            events.append(frame.event)
                schema_event = next(
                    ev for ev in events if ev.type == "core.user_message" and ev.payload.get("continuation_id") == queued.admission.continuation_id
                )
                steered_event = next(
                    ev for ev in events if ev.type == "core.user_message" and ev.payload.get("continuation_id") == ordinary.admission.continuation_id
                )
                assert schema_event.run_id != first.id == steered_event.run_id
                terminal = next(ev for ev in events if ev.type == "core.run_completed" and ev.run_id == schema_event.run_id)
                assert terminal.payload["output_data"] == {"value": 9}

        asyncio.run(exercise())
        assert len(server.requests) == 3
        assert [_SCHEMA_NOTE in json.dumps(request) for request in server.requests] == [False, False, True]
        assert "ordinary steering" in json.dumps(server.requests[1])
        assert "separate schema turn" not in json.dumps(server.requests[1])
        assert "separate schema turn" in json.dumps(server.requests[2])


def test_schema_survives_local_restart_and_budget_resume(tmp_path: Path) -> None:
    with loopback_server([_tool("read", {"path": "input.txt"}), _answer('{"value":11}'), _answer("ordinary")]) as server:
        with _client(tmp_path, server, False) as client:

            async def first_process() -> None:
                async with client:
                    session = await client.create_session("restart")
                    result = await session.run(RunSpec("read then report", max_steps=1, output_schema=_SCHEMA))
                    assert result.status == "interrupted" and result.budget_exhaustion is not None
                    assert result.output_data is None and result.output_parse_error is None

            asyncio.run(first_process())

        async def next_process() -> None:
            async with Client.local(tmp_path / "workspace", state_dir=tmp_path / "state") as reopened:
                session = await reopened.session("restart")
                result = await session.resume(max_steps=2)
                assert result.status == "completed"
                assert result.output_data == {"value": 11}
                ordinary = await session.run("new ordinary")
                assert ordinary.status == "completed" and ordinary.output_data is None

        asyncio.run(next_process())
        assert [_SCHEMA_NOTE in json.dumps(request) for request in server.requests] == [True, True, False]


def test_schema_ingress_owns_and_bounds_the_declared_contract() -> None:
    mutable: dict[str, object] = {"type": "object", "properties": {"a": {"type": "integer"}}}
    spec = RunSpec("owned", output_schema=mutable)
    mutable["type"] = "array"
    assert spec.output_schema is not None and spec.output_schema["type"] == "object"
    nested: dict[str, object] = {}
    for _ in range(65):
        nested = {"properties": {"x": nested}}
    with pytest.raises(ValueError, match="nesting limit"):
        RunSpec("too deep", output_schema=nested)
    cyclic: dict[str, object] = {}
    cyclic["x"] = cyclic
    with pytest.raises(ValueError, match="nesting limit"):
        RunSpec("cyclic", output_schema=cyclic)


@pytest.mark.parametrize("remote", [False, True])
def test_structured_output_wire_envelope_refuses_without_losing_raw(tmp_path: Path, remote: bool) -> None:
    # Non-ASCII expansion in the actual JSON-RPC encoder is larger than its UTF-8 representation.
    raw = json.dumps({"value": "🧪" * 100_000}, ensure_ascii=False)
    with loopback_server([_answer(raw)]) as server, _client(tmp_path, server, remote) as client:

        async def exercise() -> None:
            async with client:
                session = await client.create_session("bounded")
                result = await session.run(RunSpec("bounded", output_schema={"type": "object"}))
                assert result.status == "failed" and result.output == raw
                assert result.output_data is None and result.output_parse_error is not None
                assert "1 MiB result envelope" in result.output_parse_error.message
                assert isinstance(result.admission, RunAdmission)
                if not remote:
                    restored = await (await session.attach_run(result.admission)).wait()
                    assert restored.output == raw and restored.output_parse_error == result.output_parse_error

        asyncio.run(exercise())

    # Verify the oversized raw value and typed failure remain durably committed
    # even when the existing RPC event projection exceeds its bounded frame.
    with sqlite3.connect(tmp_path / "state" / "voidcode.db") as store:
        model_turn = store.execute("SELECT payload_json FROM session_events WHERE event_type = 'core.model_turn'").fetchone()
        failed = store.execute("SELECT payload_json FROM session_events WHERE event_type = 'core.run_failed'").fetchone()
        assert model_turn is not None and json.loads(model_turn[0])["result"]["output"] == raw
        assert failed is not None and json.loads(failed[0])["output_parse_error"]["kind"] == "schema_violation"


@pytest.mark.parametrize("remote", [False, True])
def test_escaped_invalid_unicode_is_a_durable_parse_failure(tmp_path: Path, remote: bool) -> None:
    invalids = [r'{"value":"\ud800"}', r'{"\udc00":1}']
    valids = [r'{"value":"\ud83e\uddea"}', '{"value":"🧪"}']
    with loopback_server([_answer(raw) for raw in (*invalids, *valids, invalids[0])]) as server, _client(tmp_path, server, remote) as client:

        async def exercise() -> None:
            async with client:
                session = await client.create_session("unicode")
                for index, raw in enumerate(invalids, 1):
                    result = await session.run(RunSpec("invalid Unicode", output_schema={"type": "object"}))
                    assert result.status == "failed" and result.output == raw
                    assert result.output_parse_error is not None and result.output_parse_error.kind == "invalid_json"
                    assert result.output_data is None and isinstance(result.admission, RunAdmission)
                    assert (await session.info()).status == "failed"
                    assert len(server.requests) == index
                    historical = await (await session.attach_run(result.admission)).wait()
                    assert historical.output == raw and historical.output_parse_error == result.output_parse_error
                for raw in valids:
                    result = await session.run(RunSpec("valid Unicode", output_schema={"type": "object"}))
                    assert result.status == "completed" and result.output == raw
                    assert result.output_data == {"value": "🧪"}
                ordinary = await session.run("ordinary")
                assert ordinary.status == "completed" and ordinary.output == invalids[0]

        asyncio.run(exercise())
        assert len(server.requests) == 5


@pytest.mark.parametrize("remote", [False, True])
def test_deep_decoded_result_is_refused_before_commit(tmp_path: Path, remote: bool) -> None:
    def nested(depth: int) -> str:
        return '{"next":' * depth + "{}" + "}" * depth

    invalids = [nested(300), nested(700), nested(64)]
    valid = nested(63)
    with loopback_server([_answer(raw) for raw in (*invalids, valid, invalids[0])]) as server, _client(tmp_path, server, remote) as client:

        async def exercise() -> None:
            async with client:
                session = await client.create_session("depth")
                for index, raw in enumerate(invalids, 1):
                    result = await session.run(RunSpec("too deep", output_schema={"type": "object"}))
                    assert result.status == "failed" and result.output == raw
                    assert result.output_parse_error is not None and result.output_parse_error.kind == "invalid_json"
                    assert "nesting limit" in result.output_parse_error.message
                    assert result.output_data is None and isinstance(result.admission, RunAdmission)
                    assert (await session.info()).status == "failed"
                    assert len(server.requests) == index
                    restored = await (await session.attach_run(result.admission)).wait()
                    assert restored.output == raw and restored.output_parse_error == result.output_parse_error
                accepted = await session.run(RunSpec("within bounds", output_schema={"type": "object"}))
                assert accepted.status == "completed" and accepted.output == valid and accepted.output_parse_error is None
                expected = json.loads(valid)
                assert accepted.output_data == expected
                assert isinstance(accepted.admission, RunAdmission)
                restored = await (await session.attach_run(accepted.admission)).wait()
                assert restored.output_data == expected
                ordinary = await session.run("ordinary")
                assert ordinary.status == "completed" and ordinary.output == invalids[0]

        asyncio.run(exercise())
        assert len(server.requests) == 5


@pytest.mark.parametrize("cancelled", [False, True])
def test_remote_tui_refuses_recall_of_schema_bearing_sdk_followup(tmp_path: Path, cancelled: bool) -> None:
    import os

    if os.name != "posix":
        pytest.skip("requires POSIX PTY support")
    from tests.fixtures.tui_pty import TuiPty
    from voidcode.sdk import EventFrame, HeadFrame
    from voidcode.sdk.json_values import json_wire_value

    arrived, release = Event(), Event()

    def hold(_payload: Mapping[str, object], index: int) -> dict[str, object] | None:
        if index == 1:
            arrived.set()
            assert release.wait(25)
        return None

    replies = [_answer("FIRST-COMPLETE"), _answer('{"value":9}')]
    with loopback_server(replies) as server, _client(tmp_path, server, True) as client:
        server.before_reply = hold

        async def exercise() -> None:
            async with client:
                session = await client.create_session("recall")
                active = await session.start("first")
                assert isinstance(active, RunHandle)
                try:
                    async with asyncio.timeout(8):
                        while not arrived.is_set():
                            await asyncio.sleep(0.01)
                    queued = await session.start(RunSpec("SDK-SCHEMA-QUEUED", output_schema=_SCHEMA))
                    assert isinstance(queued, QueuedSubmission)
                    handoff = read_server_handoff(tmp_path / "state")
                    assert handoff is not None and isinstance(endpoint := handoff["endpoint"], str)

                    def terminal_client() -> TuiPty:
                        return TuiPty(
                            tmp_path / "workspace", tmp_path / "state", width=120, height=30, session_id="recall", server=endpoint, token=_TOKEN
                        )

                    with terminal_client() as terminal:
                        terminal.until("Queued: SDK-SCHEMA-QUEUED", timeout=10)
                        terminal.until("output schema; left queued", timeout=10)
                        assert "Alt+Up edit" not in terminal.screen.visible()
                        terminal.send(b"\x1b[1;3A")
                        terminal.until("Cannot recall this follow-up without losing its output schema", timeout=10)
                        pending = (await session.list_followups()).followups
                        assert len(pending) == 1 and pending[0].continuation_id == queued.admission.continuation_id
                        assert pending[0].has_output_schema
                        if cancelled:
                            terminal.send(b"\x1b")
                            terminal.until("original output schema; resend with SDK", timeout=10)
                            release.set()
                            terminal.until("Operation aborted", timeout=10)
                            terminal.send(b"\x1b[1;3A")
                            terminal.until("Cancelled follow-up used an output schema; resend with SDK", timeout=10)
                            assert len(server.requests) == 1
                        else:
                            plain = await session.start("PLAIN-RECALL")
                            assert isinstance(plain, QueuedSubmission)
                            terminal.until("Queued #2: PLAIN-RECALL", timeout=10)
                            terminal.send(b"\x1b[1;3A")
                            terminal.until("Queued follow-up recalled to composer", timeout=10)
                            pending = (await session.list_followups()).followups
                            assert len(pending) == 1 and pending[0].continuation_id == queued.admission.continuation_id
                            terminal.send(b"!\r")
                            terminal.until("Queued #2: PLAIN-RECALL!", timeout=10)
                            release.set()
                            await active.wait()
                            terminal.until('{"value":9}', timeout=15)
                            terminal.until_gone("Esc to interrupt")
                        terminal.quit()

                    if cancelled:
                        with terminal_client() as terminal:
                            terminal.until("original output schema; resend with SDK", timeout=10)
                            terminal.send(b"\x1b[1;3A")
                            terminal.until("Cancelled follow-up used an output schema; resend with SDK", timeout=10)
                            terminal.quit()
                        assert len(server.requests) == 1
                    events = []
                    async with session.events(follow=False) as frames:
                        async for frame in frames:
                            if isinstance(frame, HeadFrame):
                                events.extend(frame.events)
                            elif isinstance(frame, EventFrame):
                                events.append(frame.event)
                    cid = queued.admission.continuation_id
                    original = next(event for event in events if event.type == "core.followup_queued" and event.payload.get("continuation_id") == cid)
                    assert json_wire_value(original.payload["output_schema"]) == _SCHEMA
                    assert not any(event.type == "core.followup_withdrawn" and event.payload.get("continuation_id") == cid for event in events)
                    if cancelled:
                        fact = next(
                            event for event in events if event.type == "core.followup_cancelled" and event.payload.get("continuation_id") == cid
                        )
                        assert fact.payload["has_output_schema"] is True
                        assert not any(event.type == "core.user_message" and event.payload.get("continuation_id") == cid for event in events)
                    else:
                        submitted = next(
                            event for event in events if event.type == "core.user_message" and event.payload.get("continuation_id") == cid
                        )
                        assert json_wire_value(submitted.payload["output_schema"]) == _SCHEMA
                        terminal_fact = next(event for event in events if event.type == "core.run_completed" and event.run_id == submitted.run_id)
                        assert terminal_fact.payload["output_data"] == {"value": 9}
                finally:
                    release.set()

        asyncio.run(exercise())
        assert len(server.requests) == (1 if cancelled else 2)
        if not cancelled:
            assert [_SCHEMA_NOTE in json.dumps(request) for request in server.requests] == [False, True]
            # The ordinary eligible followup may steer this structured run,
            # but cannot replace its retained schema.
            assert "PLAIN-RECALL!" in json.dumps(server.requests[1])
