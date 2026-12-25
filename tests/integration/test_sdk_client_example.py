"""The documented client SDK example runs with the same public local/RPC API."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.polling import wait_for
from tests.provider_loopback import openai_response
from voidcode.client import Client
from voidcode.config import dumps_toml
from voidcode.sdk import ApprovalDecision, ClientError, EventFrame, HeadFrame
from voidcode.sdk.provider import ProviderTurnResult
from voidcode.transport.server import read_server_handoff

_EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "sdk-client" / "run.py"


def _example(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(_EXAMPLE), *args], input="", capture_output=True, encoding="utf-8", timeout=30)


def test_documented_sdk_client_example_local_and_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    token = "loopback-only-token"
    monkeypatch.setenv("VOIDCODE_SDK_TOKEN", token)
    request = {
        "id": "write-probe",
        "type": "function",
        "function": {"name": "write", "arguments": json.dumps({"path": "proof.txt", "content": "must not be written"})},
    }
    replies = [
        openai_response(message={"role": "assistant", "content": "SDK-FIRST"}, finish="stop"),
        openai_response(message={"role": "assistant", "content": "SDK-FOLLOW"}, finish="stop"),
        openai_response(message={"role": "assistant", "content": None, "tool_calls": [request]}, finish="tool_calls"),
        openai_response(message={"role": "assistant", "content": "SDK-DENIED"}, finish="stop"),
    ]
    with loopback_server(replies) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "model": {"model": "endpoint/test-model"},
                    "policy": {"approval_mode": "ask"},
                    "providers": {"endpoint": {"api_key": "loopback-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": bundled_plugin_config("providers", "files"),
                }
            ),
            encoding="utf-8",
        )
        invalid = _example("--workspace", str(workspace), "--state-dir", str(state), "--max-steps", "0", "invalid option")
        assert invalid.returncode == 2 and "max_steps" in invalid.stderr and "Traceback" not in invalid.stderr
        assert not state.exists() and not server.requests
        local = _example("--workspace", str(workspace), "--state-dir", str(state), "first prompt")
        assert local.returncode == 0, (local.stdout, local.stderr)
        first = json.loads(local.stdout)
        assert first["status"] == "completed" and first["output"] == "SDK-FIRST"
        session_id = first["session_id"]
        assert len(server.requests) == 1

        process = subprocess.Popen(
            [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), "serve", "--port", "0", "--bearer-token", token],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            wait_for(lambda: read_server_handoff(state) is not None, what="isolated SDK server handoff")
            handoff = read_server_handoff(state)
            assert handoff is not None and isinstance(handoff["endpoint"], str)
            url = handoff["endpoint"]

            async def health() -> bool:
                try:
                    async with Client.remote(url, token=token) as client:
                        return (await client.health()).status == "ok"
                except ClientError:
                    return False

            def healthy() -> bool:
                return asyncio.run(health())

            wait_for(healthy, what="isolated SDK server health")
            remote = _example("--server", url, "--session", session_id, "continue remotely")
            assert remote.returncode == 0, (remote.stdout, remote.stderr)
            second = json.loads(remote.stdout)
            assert second["session_id"] == session_id and second["status"] == "completed" and second["output"] == "SDK-FOLLOW"
            assert len(server.requests) == 2
            assert [message["content"] for message in server.requests[1]["messages"] if message["role"] == "user"] == [
                "first prompt",
                "continue remotely",
            ]
            waiting = _example("--server", url, "--session", session_id, "request write")
            assert waiting.returncode == 2, (waiting.stdout, waiting.stderr)
            parked = json.loads(waiting.stdout)
            assert parked["status"] == "waiting" and parked["pending_approval"] is not None
            assert len(server.requests) == 3 and not (workspace / "proof.txt").exists()

            async def inspect_and_resume() -> None:
                async with Client.remote(url, token=token) as client:
                    bound = await client.session(session_id)
                    assert bound.id == session_id
                    denied = await bound.resume(approval=ApprovalDecision(parked["pending_approval"]["request_id"], "deny"))
                    assert denied.status == "completed" and denied.output == "SDK-DENIED"
                    assert len(server.requests) == 4 and not (workspace / "proof.txt").exists()
                    cursor = 0
                    entries = []
                    pages = 0
                    while True:
                        page = await bound.transcript(after_sequence=cursor, limit=2)
                        pages += 1
                        entries.extend(page.entries)
                        if not page.has_more:
                            break
                        assert page.next_sequence > cursor
                        cursor = page.next_sequence
                    assert pages > 1 and len(entries) > 2

                    async with bound.events(follow=False) as events:
                        head = await anext(events)
                        assert isinstance(head, HeadFrame)
                        sequences = [event.sequence for event in head.events]
                        async for frame in events:
                            assert isinstance(frame, EventFrame)
                            sequences.append(frame.event.sequence)
                    assert sequences == list(range(1, (await bound.info()).last_event_sequence + 1))

                    with pytest.raises(ClientError) as missing:
                        await client.session("missing-session")
                    assert missing.value.status_code == 404 and missing.value.code == "unknown_session"

            asyncio.run(inspect_and_resume())
        finally:
            process.terminate()
            process.wait(timeout=15)


@pytest.mark.parametrize("remote", [False, True])
def test_public_async_client_owns_mutation_and_observation_separately(tmp_path: Path, remote: bool) -> None:
    """An integrator uses only public async API, never a private worker or run ID."""
    import threading
    from collections.abc import Mapping

    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    token = "loopback-only-token"
    arrived = [threading.Event(), threading.Event()]
    releases = [threading.Event(), threading.Event()]
    reply = openai_response(message={"role": "assistant", "content": "SDK-COMPLETED"}, finish="stop")
    tool = {
        "id": "typed-approval",
        "type": "function",
        "function": {"name": "write", "arguments": json.dumps({"path": "proof.txt", "content": "denied"})},
    }
    approval_reply = openai_response(message={"role": "assistant", "content": None, "tool_calls": [tool]}, finish="tool_calls")
    denied_reply = openai_response(message={"role": "assistant", "content": "SDK-DENIED"}, finish="stop")

    replies = [reply, reply, approval_reply, denied_reply]

    def hold(_payload: Mapping[str, object], index: int) -> dict[str, object]:
        if index <= len(arrived):
            arrived[index - 1].set()
            assert releases[index - 1].wait(timeout=30)
        # Explicit cancellation can finish before a held HTTP reply is delivered.
        # Bind the reply to its recorded request, never scheduling order.
        return replies[index - 1]

    with loopback_server([]) as server:
        server.before_reply = hold
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "model": {"model": "endpoint/test-model"},
                    "policy": {"approval_mode": "ask"},
                    "providers": {"endpoint": {"api_key": "loopback-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": bundled_plugin_config("providers", "files"),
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
                wait_for(lambda: read_server_handoff(state) is not None, what="isolated async SDK server handoff")
                handoff = read_server_handoff(state)
                assert handoff is not None and isinstance(handoff["endpoint"], str)
                url = handoff["endpoint"]

            def target() -> Client:
                return Client.remote(url, token=token) if remote else Client.local(workspace, state_dir=state)

            if remote:

                async def health() -> bool:
                    try:
                        async with target() as client:
                            return (await client.health()).status == "ok"
                    except ClientError:
                        return False

                wait_for(lambda: asyncio.run(health()), what="isolated async SDK server health")

            async def admitted(index: int) -> None:
                async with asyncio.timeout(15):
                    while not arrived[index].is_set():
                        await asyncio.sleep(0.01)

            async def exercise() -> None:
                closing = asyncio.Event()

                async def first_context() -> str:
                    async with target() as client:
                        session = await client.create_session()
                        sid = session.id
                        async with session.events() as stream:
                            assert isinstance(await anext(stream), HeadFrame)
                            pending = asyncio.create_task(session.run("first async mutation"))
                            await admitted(0)
                            # A live observer gets a real durable event while the provider is blocked.
                            async with asyncio.timeout(5):
                                assert isinstance(await anext(stream), EventFrame)
                        # Closing the observer neither canceled nor completed the mutation.
                        assert not pending.done()
                        assert (await session.info()).status == "running"
                        # The caller's timeout cannot claim the already-admitted work was stopped.
                        with pytest.raises(TimeoutError):
                            async with asyncio.timeout(0.05):
                                await pending
                        assert (await session.info()).status == "running"
                        assert len(server.requests) == 1
                        closing.set()
                    return sid

                owner = asyncio.create_task(first_context())
                try:
                    async with asyncio.timeout(15):
                        await closing.wait()
                    done, _ = await asyncio.wait({owner}, timeout=0.15)
                    assert not done, "context exit must drain the admitted mutation"
                finally:
                    releases[0].set()
                    sid = await owner
                # Context exit drains the owned mutation, even though its await was canceled.

                async with target() as client:
                    session = await client.session(sid)
                    assert (await session.info()).status == "completed"
                    page = await session.transcript()
                    assert any(isinstance(entry.content, ProviderTurnResult) and entry.content.output == "SDK-COMPLETED" for entry in page.entries)
                    assert len(server.requests) == 1
                    try:
                        pending = asyncio.create_task(session.run("explicit cancellation control"))
                        await admitted(1)
                        receipt = await session.cancel()
                        assert receipt.cancellation_requested
                        async with asyncio.timeout(5):
                            cancelled = await pending
                        assert cancelled.status == "interrupted"
                        assert len(server.requests) == 2
                    finally:
                        releases[1].set()

                    # A typed decision uses the real parked receipt and explicit operator choice.
                    parked = await session.run("typed approval control")
                    assert parked.status == "waiting" and parked.pending_approval is not None
                    approval = parked.pending_approval
                    assert approval.call.tool_name == "write"
                    assert approval.call.arguments["path"] == "proof.txt"
                    assert len(server.requests) == 3 and not (workspace / "proof.txt").exists()
                    denied = await session.resume(approval=ApprovalDecision(approval.request_id, "deny"))
                    assert denied.status == "completed" and denied.output == "SDK-DENIED"
                    assert len(server.requests) == 4 and not (workspace / "proof.txt").exists()
                    with pytest.raises(ClientError) as missing:
                        await client.session("missing-session")
                    assert missing.value.status_code == 404 and missing.value.code == "unknown_session"
                    with pytest.raises(ClientError) as invalid:
                        await client.session("invalid/session")
                    assert invalid.value.status_code == 400 and invalid.value.code == "invalid_params"

                # A handle from a closed client cannot run or create a new session.
                with pytest.raises(ClientError) as closed:
                    await session.run("must not run")
                assert closed.value.code == "client_closed"
                assert len(server.requests) == 4

            asyncio.run(exercise())
        finally:
            for release in releases:
                release.set()
            if process is not None:
                process.terminate()
                process.wait(timeout=15)
