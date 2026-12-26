"""Real public local/RPC prompt commands use the durable continuation queue."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.polling import wait_for
from tests.provider_loopback import openai_response
from voidcode.client import Client
from voidcode.config import dumps_toml
from voidcode.sdk import ClientError
from voidcode.transport.server import read_server_handoff


@pytest.mark.parametrize("remote", [False, True])
def test_template_command_idle_and_busy_public_client(tmp_path: Path, remote: bool) -> None:
    workspace = tmp_path / "workspace"
    state = tmp_path / "state"
    root = workspace / ".voidcode" / "commands"
    root.mkdir(parents=True)
    (root / "check.md").write_text("Check $ARGUMENTS.", encoding="utf-8")
    arrived = threading.Event()
    release = threading.Event()
    response = openai_response(message={"role": "assistant", "content": "ok"}, finish="stop")

    def reply(_payload: Mapping[str, object], index: int) -> dict[str, object]:
        if index == 2:
            arrived.set()
            assert release.wait(timeout=20)
        return response

    with loopback_server([]) as server:
        server.before_reply = reply
        plugins = bundled_plugin_config("providers", "files", "skills")
        plugins["skills"] = {"enabled": True, "config": {"enabled": True}}
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "policy": {"approval_mode": "ask"},
                    "model": {"model": "endpoint/test-model"},
                    "providers": {"endpoint": {"api_key": "loopback-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": plugins,
                }
            ),
            encoding="utf-8",
        )
        token = "local-test-token"
        process = None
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
                wait_for(lambda: read_server_handoff(state) is not None, what="template SDK server handoff")
                handoff = read_server_handoff(state)
                assert handoff is not None and isinstance(handoff["endpoint"], str)
                url = handoff["endpoint"]

                # Handoff advertises the bound address before the HTTP listener
                # starts. Await authenticated readiness, not just the file.
                async def healthy() -> bool:
                    try:
                        async with Client.remote(url, token=token) as client:
                            return (await client.health()).status == "ok"
                    except ClientError:
                        return False

                wait_for(lambda: asyncio.run(healthy()), what="template SDK server health")

            def target() -> Client:
                return Client.remote(url, token=token) if remote else Client.local(workspace, state_dir=state)

            async def exercise() -> str:
                async with target() as client:
                    session = await client.create_session()
                    revision = (await client.command_catalog()).revision_id
                    prepared = await session.command_input("skills.prompt", revision)
                    assert prepared.presentation.view_type == "form" and not server.requests
                    idle = await session.invoke_command("skills.prompt", {"selection": "check idle"}, expected_revision=revision)
                    assert idle.status == "ok", idle.error
                    assert len(server.requests) == 1
                    active = asyncio.create_task(session.run("starter"))
                    try:
                        async with asyncio.timeout(10):
                            while not arrived.is_set():
                                await asyncio.sleep(0.01)
                            queued = await session.invoke_command(
                                "skills.prompt", {"selection": "check", "arguments": "busy"}, expected_revision=revision
                            )
                            assert queued.status == "ok", queued.error
                            assert len(server.requests) == 2
                    finally:
                        release.set()
                    await active
                    async with asyncio.timeout(10):
                        while len(server.requests) < 3:
                            await asyncio.sleep(0.01)
                    assert len(server.requests) == 3
                    return session.id

            sid = asyncio.run(exercise())

            async def reopen() -> None:
                async with target() as client:
                    session = await client.session(sid)
                    await session.show(events=True)
                    assert len(server.requests) == 3

            asyncio.run(reopen())
            for index, expected in enumerate(("Check idle.", "starter", "Check busy.")):
                request = server.requests[index]
                messages = request.get("messages")
                assert isinstance(messages, list)
                users = [message.get("content") for message in messages if isinstance(message, dict) and message.get("role") == "user"]
                assert users[-1] == expected
        finally:
            release.set()
            if process is not None:
                process.terminate()
                process.wait(timeout=15)


def test_prompt_template_tui_bare_picker_and_direct_invocation(tmp_path: Path) -> None:
    from tests.fixtures.tui_pty import TuiPty

    workspace = tmp_path / "workspace"
    root = workspace / ".voidcode" / "commands"
    root.mkdir(parents=True)
    (root / "check.md").write_text("Check $ARGUMENTS.", encoding="utf-8")
    replies = [openai_response(message={"role": "assistant", "content": "TEMPLATE-ANSWER"}, finish="stop")]
    with loopback_server(replies) as server:
        plugins = bundled_plugin_config("providers", "files", "skills")
        plugins["skills"] = {"enabled": True, "config": {"enabled": True}}
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "model": {"model": "endpoint/test-model"},
                    "providers": {"endpoint": {"api_key": "loopback-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": plugins,
                }
            ),
            encoding="utf-8",
        )
        with TuiPty(workspace, tmp_path / "state", width=100, height=28) as term:
            term.until("test-model")
            term.send(b"/prompt\r")
            term.until("Choose a prompt template")
            assert not server.requests
            term.send(b"\x1b")
            term.until_gone("Choose a prompt template")
            term.send(b"/prompt check src/\r")
            term.until("TEMPLATE-ANSWER")
            assert len(server.requests) == 1
            term.quit()


def test_max_inventory_unicode_descriptions_keep_all_picker_ids(tmp_path: Path) -> None:
    from voidcode.sdk.views import FormViewData

    workspace = tmp_path / "workspace"
    root = workspace / ".voidcode" / "commands"
    root.mkdir(parents=True)
    names = [f"prompt-{index:02}" for index in range(64)]
    for name in names:
        (root / (name + ".md")).write_text("---\ndescription: " + "中文" * 100 + "\n---\nbody", encoding="utf-8")
    plugins = bundled_plugin_config("skills")
    plugins["skills"] = {"enabled": True, "config": {"enabled": True}}
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": plugins}), encoding="utf-8")

    async def exercise() -> None:
        async with Client.local(workspace, state_dir=tmp_path / "state") as client:
            session = await client.create_session()
            revision = (await client.command_catalog()).revision_id
            prepared = await session.command_input("skills.prompt", revision)
            assert "descriptions shortened" in prepared.presentation.title
            form = FormViewData.from_payload(prepared.presentation.data)
            assert [option.id for option in form.fields[0].options or ()] == names
            # A second inventory with only malformed entries must also fit the wire cap.
            for name in names:
                (root / (name + ".md")).write_text("---\n" + "中文" * 200 + ": [\n---\nbody", encoding="utf-8")
            broken = await session.command_input("skills.prompt", revision)
            assert broken.presentation.view_type == "notice"
            assert "prompt-00.md" in str(broken.presentation.data)

    asyncio.run(exercise())
