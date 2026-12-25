"""Typed clarification evidence stays visible and strictly non-interactive."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.narrowing import as_mapping, as_sequence
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import openai_response
from voidcode.config import dumps_toml
from voidcode.core.storage.store import SqliteStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")


@pytest.mark.parametrize(("long", "multi"), [(False, False), (True, False), (True, True)], ids=["inline-evidence", "long-single", "long-multi"])
def test_model_ask_context_can_be_read_without_submitting_an_answer(tmp_path: Path, long: bool, multi: bool) -> None:
    explanation = "IMPORTANT-SQL: read-only checks."
    if long:
        explanation += "\n\n" + "\n\n".join(f"Paragraph-{i}: rationale and assumptions" for i in range(40))
    context = [
        {
            "view_type": "markdown",
            "data": {"content": explanation, "actions": [{"label": "NEVER-RUN", "action": "never.execute"}]},
        },
        {"view_type": "diff", "data": {"before": "SELECT 1;", "after": "SELECT 2;", "path": "migration.sql"}},
        {"view_type": "table", "data": {"columns": ["Strategy", "Risk"], "rows": [["A", "NO-EFFECT"], ["B", "LOSE-ROWS"]]}},
    ]
    label = "BEGIN " + "details " * 180 + "CRITICAL-END" if long else "Safe implementation"
    args = {
        "title": "Choose implementation",
        "context": context,
        "questions": [
            {"kind": "multi" if multi else "field", "name": "strategy", "label": "Which strategy?", "options": [{"id": "a", "label": label}]}
        ],
    }
    call = {"id": "ask-evidence", "type": "function", "function": {"name": "ask", "arguments": json.dumps(args)}}
    replies = [
        openai_response(message={"role": "assistant", "content": None, "tool_calls": [call]}, finish="tool_calls"),
        openai_response(message={"role": "assistant", "content": "EVIDENCE-ANSWERED"}, finish="stop"),
    ]
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    width, height = (40, 18) if long else (100, 30)
    with loopback_server(replies) as server:
        config = {
            "model": {"model": "endpoint/exact-model"},
            "providers": {"endpoint": {"api_key": "local-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
            "plugins": bundled_plugin_config("ask", "providers"),
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
        with TuiPty(workspace, state, width=width, height=height) as terminal:
            terminal.until("exact-mode")
            terminal.send(b"Clarify implementation\r")
            terminal.until("Ctrl+O details")
            if not long:
                for marker in ("IMPORTANT-SQL", "SELECT 1", "SELECT 2", "NO-EFFECT", "LOSE-ROWS"):
                    assert marker in terminal.screen.visible(), terminal.screen.visible()
            terminal.send(b" " if multi else b"\x1b[C")
            terminal.until("> [x]")
            terminal.send(b"\x0f")
            terminal.until("Question details")
            terminal.until("IMPORTANT-SQL")
            assert "NEVER-RUN" not in terminal.screen.visible()
            if long:
                terminal.send(b"\x1b[6~")
                terminal.until_gone("IMPORTANT-SQL")
                terminal.send(b"\x1b[F")
                terminal.until("CRITICAL-END")
                terminal.resize(60, 23)
                terminal.send(b"\x1b[F")
                terminal.until("CRITICAL-END")
            else:
                for marker in ("SELECT 1", "SELECT 2", "NO-EFFECT", "LOSE-ROWS"):
                    assert marker in terminal.screen.visible()
            terminal.send(b"\r\x13")
            terminal.settle(0.2)
            assert "Question details" in terminal.screen.visible() and len(server.requests) == 1
            terminal.send(b"\x1b")
            terminal.until("Interactive Ask")
            terminal.until("> [x]")
            assert len(server.requests) == 1
            terminal.send(b"\x13")
            terminal.until("EVIDENCE-ANSWERED")
            terminal.quit()
    with SqliteStore(state / "voidcode.db") as store:
        session = store.sessions(workspace=str(workspace))[0]
        events = store.events(session.session_id)
        answers = [event.payload for event in events if event.event_type == "core.ask_answered"]
        assert len(answers) == 1 and answers[0]["values"] == {"strategy": ("a",) if multi else "a"}
        assert not any(event.event_type.startswith("core.command_") for event in events)
    assert len(server.requests) == 2
    messages = [as_mapping(message) for message in as_sequence(server.requests[-1]["messages"])]
    result = next(message for message in messages if message.get("tool_call_id") == "ask-evidence")
    assert ('Which strategy?: ["a"]' if multi else "Which strategy?: a") in json.loads(str(result["content"]))["text"]
