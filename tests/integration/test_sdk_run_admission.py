"""Actual SDK start returns only a committed receipt, before provider completion."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.polling import wait_for
from tests.provider_loopback import openai_response
from voidcode.client import Client, QueuedSubmission, RunHandle
from voidcode.config import dumps_toml
from voidcode.sdk import ClientError, EventFrame, HeadFrame, QueuedAdmission, RunAdmission, RunResult, RunSpec
from voidcode.transport.server import read_server_handoff


@pytest.mark.parametrize("remote", [False, True])
def test_run_start_exact_receipt_live_stream_and_historical_result(tmp_path: Path, remote: bool) -> None:
    workspace, state = tmp_path / "ws", tmp_path / "state"
    workspace.mkdir()
    arrived, release = threading.Event(), threading.Event()
    later_arrived, later_release = threading.Event(), threading.Event()
    queued_arrived, queued_release = threading.Event(), threading.Event()
    token = "loopback-only-token"

    def hold(_payload: Mapping[str, object], index: int) -> dict[str, object]:
        if index == 1:
            arrived.set()
            assert release.wait(20)
        elif index == 3:
            later_arrived.set()
            assert later_release.wait(20)
        elif index == 4:
            queued_arrived.set()
            assert queued_release.wait(20)
        if index == 5:
            return openai_response(
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "write-probe",
                            "type": "function",
                            "function": {"name": "write", "arguments": json.dumps({"path": "proof.txt", "content": "not authorized"})},
                        }
                    ],
                },
                finish="tool_calls",
            )
        return openai_response(message={"role": "assistant", "content": f"reply-{index}"}, finish="stop")

    with loopback_server([]) as server:
        server.before_reply = hold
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
        process: subprocess.Popen[bytes] | None = None
        url = ""
        try:
            if remote:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "voidcode",
                        "-C",
                        str(workspace),
                        "--state-dir",
                        str(state),
                        "serve",
                        "--port",
                        "0",
                        "--bearer-token",
                        token,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                wait_for(lambda: read_server_handoff(state) is not None, what="SDK admission server")
                handoff = read_server_handoff(state)
                assert handoff is not None and isinstance(handoff["endpoint"], str)
                url = handoff["endpoint"]

                async def healthy() -> bool:
                    try:
                        async with Client.remote(url, token=token) as client:
                            return (await client.health()).status == "ok"
                    except ClientError:
                        return False

                wait_for(lambda: asyncio.run(healthy()), what="SDK admission server health")

            async def exercise() -> None:
                client = Client.remote(url, token=token) if remote else Client.local(workspace, state_dir=state)
                async with client:
                    session = await client.create_session("demo")
                    try:
                        async with asyncio.timeout(8):
                            handle = await session.start("First")
                        assert isinstance(handle, RunHandle)
                        async with asyncio.timeout(8):
                            while not arrived.is_set():
                                await asyncio.sleep(0.001)
                        attached_pending = await session.attach_run(handle.admission)
                        with pytest.raises(ClientError) as pending:
                            await attached_pending.wait()
                        assert pending.value.code == "run_pending"
                        for invalid in (
                            replace(handle.admission, run_id="forged"),
                            replace(handle.admission, revision_id="forged"),
                            replace(handle.admission, sequence=handle.admission.sequence + 1),
                        ):
                            with pytest.raises(ClientError) as unknown:
                                await session.attach_run(invalid)
                            assert unknown.value.code == "unknown_run"
                        assert not release.is_set()
                        assert (await session.info()).run_id == handle.id
                        assert (await session.info()).status == "running"
                        async with handle.events() as events:
                            initial = await anext(events)
                            assert initial.run_id == handle.id
                            assert initial.sequence == handle.admission.sequence
                            assert initial.type == "core.user_message"
                            assert initial.payload["content"] == "First"
                        queued = await session.start(RunSpec("Second queued", max_steps=2))
                        assert isinstance(queued, QueuedSubmission)
                        for invalid_queue in (
                            replace(queued.admission, continuation_id="forged"),
                            replace(queued.admission, revision_id="forged"),
                            replace(queued.admission, sequence=queued.admission.sequence + 1),
                        ):
                            with pytest.raises(ClientError) as unknown:
                                await session.attach_queued(invalid_queue)
                            assert unknown.value.code == "unknown_submission"
                        other = await client.create_session("other")
                        with pytest.raises(ClientError, match="another session"):
                            RunHandle(other, handle.admission, None)
                        with pytest.raises(ClientError, match="another session"):
                            QueuedSubmission(other, queued.admission)
                        with pytest.raises(ClientError, match="another session"):
                            await other.attach_run(handle.admission)
                        with pytest.raises(ClientError, match="another session"):
                            await other.attach_queued(queued.admission)
                        assert queued.admission.continuation_id != handle.id
                        async with session.events(after_sequence=queued.admission.sequence - 1, follow=False) as frames:
                            head = await anext(frames)
                            assert isinstance(head, HeadFrame)
                            queue_event = head.events[0]
                            assert queue_event.sequence == queued.admission.sequence
                            assert queue_event.type == "core.followup_queued"
                            assert queue_event.payload["continuation_id"] == queued.admission.continuation_id
                        assert (await queued.withdraw()).withdrawn
                        with pytest.raises(ClientError):
                            await queued.withdraw()
                        ordinary_queued = await session.run("Ordinary queued")
                        assert ordinary_queued.status == "queued" and ordinary_queued.run_id is None
                        assert isinstance(ordinary_queued.admission, QueuedAdmission)
                        assert (await (await session.attach_queued(ordinary_queued.admission)).withdraw()).withdrawn
                        assert len(server.requests) == 1
                        release.set()
                        async with asyncio.timeout(10):
                            async with handle.events() as events:
                                replay = [event async for event in events]
                        first = await handle.wait()
                        assert first.status == "completed" and first.output == "reply-1"
                        assert first.admission == handle.admission
                        assert first.run_id == handle.id
                        assert all(event.run_id == handle.id for event in replay)
                        assert any(event.type == "core.run_completed" for event in replay)

                        newer = await session.start("Later")
                        assert isinstance(newer, RunHandle) and newer.id != handle.id
                        assert (await newer.wait()).output == "reply-2"
                        assert (await session.info()).run_id == newer.id
                        saved = RunAdmission.from_payload(handle.admission.as_payload())
                        recovered = await session.attach_run(saved)
                        assert (await recovered.wait()).output == "reply-1"
                        assert (await recovered.wait()).run_id == handle.id
                        async with recovered.events(follow=False) as events:
                            old = [event async for event in events]
                        assert old and all(event.run_id == handle.id for event in old)
                        assert len(server.requests) == 2
                        third = await session.start("Third running")
                        assert isinstance(third, RunHandle)
                        async with asyncio.timeout(8):
                            while not later_arrived.is_set():
                                await asyncio.sleep(0.001)
                        fourth = await session.start(RunSpec("Fourth survives", max_steps=2))
                        assert isinstance(fourth, QueuedSubmission)
                        assert not (await recovered.cancel()).cancellation_requested
                        assert (await session.info()).run_id == third.id
                        assert (await third.cancel()).cancellation_requested
                        later_release.set()
                        async with asyncio.timeout(8):
                            interrupted = await third.wait()
                            assert interrupted.status == "interrupted"
                            while not queued_arrived.is_set():
                                await asyncio.sleep(0.001)
                            assert not queued_release.is_set()
                            async with third.events() as events:
                                assert all([event.run_id == third.id async for event in events])
                        queued_release.set()
                        async with asyncio.timeout(8):
                            while (await session.info()).status != "completed":
                                await asyncio.sleep(0.01)
                        async with session.events(follow=False) as frames:
                            all_events = []
                            async for frame in frames:
                                if isinstance(frame, HeadFrame):
                                    all_events.extend(frame.events)
                                elif isinstance(frame, EventFrame):
                                    all_events.append(frame.event)
                        assert any(
                            event.type == "core.user_message" and event.payload.get("continuation_id") == fourth.admission.continuation_id
                            for event in all_events
                        )
                        assert not any(
                            event.type == "core.followup_cancelled" and event.payload.get("continuation_id") == fourth.admission.continuation_id
                            for event in all_events
                        )
                        assert len(server.requests) == 4
                        assert (await session.info()).run_id != third.id
                        fifth = await session.start("Request write")
                        assert isinstance(fifth, RunHandle)
                        parked = await fifth.wait()
                        assert parked.status == "waiting" and parked.pending_approval is not None
                        async with asyncio.timeout(8):
                            async with fifth.events() as events:
                                parked_events = [event async for event in events]
                        assert parked_events and all(event.run_id == fifth.id for event in parked_events)
                        assert not (workspace / "proof.txt").exists()
                        sixth = await session.start(RunSpec("Do not touch queued input", max_steps=1))
                        assert isinstance(sixth, QueuedSubmission)
                        assert (await fifth.cancel()).cancellation_requested
                        reopened = await session.attach_queued(QueuedAdmission.from_payload(sixth.admission.as_payload()))
                        assert (await reopened.withdraw()).withdrawn
                        assert (await session.info()).status == "interrupted"
                        assert (await (await session.attach_run(fifth.admission)).wait()).status == "interrupted"
                        assert len(server.requests) == 5
                        assert not (workspace / "proof.txt").exists()
                    finally:
                        release.set()
                        later_release.set()
                        queued_release.set()

            asyncio.run(exercise())
        finally:
            release.set()
            later_release.set()
            queued_release.set()
            if process is not None:
                process.terminate()
                process.wait(timeout=15)


def test_public_run_result_rejects_mismatched_queue_ownership() -> None:
    queued = QueuedAdmission("s1", "cid", "rev", 2)
    payload = RunResult("s1", None, "rev", "queued", admission=queued).as_payload()
    assert RunResult.from_payload(payload).admission == queued
    with pytest.raises(ValueError):
        RunResult.from_payload({**payload, "run_id": "active"})
    with pytest.raises(ValueError):
        RunResult.from_payload({**payload, "admission": None})
    with pytest.raises(ValueError):
        RunResult.from_payload({**payload, "session_id": "other"})
    with pytest.raises(ValueError):
        RunResult.from_payload({**payload, "status": "completed", "run_id": "active"})
    direct = RunAdmission("s1", "run", "rev", 1)
    completed = RunResult("s1", "run", "rev", "completed", admission=direct)
    assert RunResult.from_payload(completed.as_payload()) == completed
    with pytest.raises(ValueError):
        RunResult.from_payload({**completed.as_payload(), "run_id": "different"})
