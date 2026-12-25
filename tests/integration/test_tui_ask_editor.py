"""A real model-driven clarification remains editable in a small terminal."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import openai_response
from voidcode.config import dumps_toml
from voidcode.core.storage.store import SqliteStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY support")


@pytest.mark.parametrize(("width", "height"), [(40, 18), (100, 28)])
def test_model_ask_keeps_focused_choice_and_editable_answer_visible(tmp_path: Path, width: int, height: int) -> None:
    questions = [
        {
            "kind": "multi",
            "name": "features",
            "label": "Choose test groups",
            "min_selections": 1,
            "options": [{"id": str(i), "label": f"OPT-{i:02} Test group options with descriptive settings"} for i in range(1, 11)],
        },
        {"kind": "field", "name": "why", "label": "Explain changes", "field_type": "multiline"},
    ]
    args = {"title": "Choose implementation", "questions": questions}
    call = {"id": "ask-1", "type": "function", "function": {"name": "ask", "arguments": json.dumps(args)}}
    replies = [
        openai_response(message={"role": "assistant", "content": None, "tool_calls": [call]}, finish="tool_calls"),
        openai_response(message={"role": "assistant", "content": "ASK-DONE"}, finish="stop"),
    ]
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    with loopback_server(replies) as server:
        config = {
            "model": {"model": "endpoint/exact-model"},
            "providers": {"endpoint": {"api_key": "local-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
            "plugins": bundled_plugin_config("ask", "providers"),
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
        with TuiPty(workspace, state, width=width, height=height) as terminal:
            terminal.until("exact-mode")
            terminal.send(b"Which implementation?\r")
            terminal.until("Interactive Ask")
            assert "Ctrl+S submit" in terminal.screen.visible()
            assert "Time limit:" not in terminal.screen.visible()
            terminal.send(b"\x1b[C" * 8)
            terminal.until(" > [ ] OPT-09")
            terminal.send(b" ")
            terminal.until(" > [x] OPT-09")
            terminal.send(b"\t")
            terminal.until("Explain changes")
            long_answer = "HEAD-MARK " + "word " * 150 + "END-MARK"
            terminal.send(long_answer.encode())
            terminal.until("END-MARK▏")
            terminal.send(b"\x1b[D" * 4 + b"X")
            terminal.until("X▏MARK")
            terminal.send(b"\x1b[H")
            terminal.until("▏HEAD-MARK")
            terminal.send(b"\x1b[F")
            terminal.until("XMARK▏")
            terminal.resize(50, 20)
            terminal.until("XMARK▏")
            terminal.send(b"\x1b[Z")
            terminal.until(" > [x] OPT-09")
            terminal.send(b"\t")
            terminal.until("XMARK▏")
            terminal.send(b"\x13")
            terminal.until("ASK-DONE")
            terminal.quit()

    expected = long_answer[:-4] + "X" + long_answer[-4:]
    store = SqliteStore(state / "voidcode.db")
    try:
        sessions = store.sessions(workspace=str(workspace))
        assert len(sessions) == 1
        events = store.events(sessions[0].session_id)
        answers = [dict(event.payload) for event in events if event.event_type == "core.ask_answered"]
        assert len(answers) == 1
        assert answers[0]["status"] == "answered" and answers[0]["values"] == {"features": ("9",), "why": expected}
    finally:
        store.close()
    requests: list[dict[str, Any]] = [item for item in server.requests if item.get("method") != "GET"]
    assert len(requests) == 2
    answer = next(message for message in requests[-1]["messages"] if message.get("tool_call_id") == "ask-1")
    answer_text = json.loads(answer["content"])["text"]
    assert 'Choose test groups: ["9"]' in answer_text
    assert f"Explain changes: {expected}" in answer_text


@pytest.mark.parametrize("restore", [False, True], ids=["expires-unanswered", "restored-budget"])
def test_model_ask_shows_request_relative_time_limit_without_sending_unsent_draft(tmp_path: Path, restore: bool) -> None:
    args = {
        "title": "Await migration choice",
        "questions": [{"kind": "field", "name": "why", "label": "Explain migration constraints", "field_type": "multiline"}],
        "timeout_ms": 15000 if restore else 5175,
    }
    limit = "Time limit: 15s from request" if restore else "Time limit: 5.175s from request"
    call = {"id": "ask-time", "type": "function", "function": {"name": "ask", "arguments": json.dumps(args)}}
    replies = [
        openai_response(message={"role": "assistant", "content": None, "tool_calls": [call]}, finish="tool_calls"),
        openai_response(message={"role": "assistant", "content": "ASK-SETTLED"}, finish="stop"),
    ]
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"

    def answer_event() -> tuple[str, list[dict[str, object]]]:
        with SqliteStore(state / "voidcode.db") as store:
            session = store.sessions(workspace=str(workspace))[0]
            return session.session_id, [dict(event.payload) for event in store.events(session.session_id) if event.event_type == "core.ask_answered"]

    with loopback_server(replies) as server:
        config = {
            "model": {"model": "endpoint/exact-model"},
            "providers": {"endpoint": {"api_key": "local-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
            "plugins": bundled_plugin_config("ask", "providers"),
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
        with TuiPty(workspace, state, width=40, height=18) as terminal:
            terminal.until("exact-mode")
            terminal.send(b"Clarify migration\r")
            terminal.until(limit)
            terminal.send(b"UNSENT-DRAFT")
            terminal.until("UNSENT-DRAFT▏")
            assert limit in terminal.screen.visible()
            if restore:
                terminal.process.kill()  # An abandoned TUI must not settle an unsubmitted request.
                terminal.process.wait(timeout=5)
            else:
                terminal.until("ASK-SETTLED", timeout=15)
                terminal.quit()
        session_id, answers = answer_event()
        if restore:
            assert not answers and len(server.requests) == 1
            with TuiPty(workspace, state, width=40, height=18, session_id=session_id) as terminal:
                terminal.until(limit)
                assert "UNSENT-DRAFT" not in terminal.screen.visible()
                terminal.send(b"Fresh answer\x13")
                terminal.until("ASK-SETTLED")
                terminal.quit()
            _, answers = answer_event()
            assert len(answers) == 1 and answers[0]["status"] == "answered" and answers[0]["values"] == {"why": "Fresh answer"}
        else:
            assert len(answers) == 1 and answers[0]["status"] == "expired" and answers[0]["values"] == {}

    requests = [request for request in server.requests if request.get("method") != "GET"]
    assert len(requests) == 2
    content = next(message["content"] for message in requests[-1]["messages"] if message.get("tool_call_id") == "ask-time")
    assert "UNSENT-DRAFT" not in content
    assert ("Fresh answer" if restore else "expired without an answer") in content


def test_invalid_model_answer_refocuses_question_and_preserves_other_answers(tmp_path: Path) -> None:
    args = {
        "title": "Clarify test coverage",
        "questions": [
            {"kind": "field", "name": "count", "label": "How many tests?", "field_type": "integer"},
            {"kind": "field", "name": "reason", "label": "Describe concern", "field_type": "multiline"},
        ],
    }
    call = {"id": "ask-invalid", "type": "function", "function": {"name": "ask", "arguments": json.dumps(args)}}
    replies = [
        openai_response(message={"role": "assistant", "content": None, "tool_calls": [call]}, finish="tool_calls"),
        openai_response(message={"role": "assistant", "content": "ANSWER-CORRECTED"}, finish="stop"),
    ]
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    with loopback_server(replies) as server:
        config = {
            "model": {"model": "endpoint/exact-model"},
            "providers": {"endpoint": {"api_key": "local-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
            "plugins": bundled_plugin_config("ask", "providers"),
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
        with TuiPty(workspace, state, width=40, height=18) as terminal:
            terminal.until("exact-mode")
            terminal.send(b"Clarify tests\r")
            terminal.until("Interactive Ask")
            terminal.send(b"NOT-NUMBER\tKeep existing behavior")
            terminal.until("behavior▏")
            terminal.send(b"\x13")
            terminal.until("NOT-NUMBER▏")
            terminal.until("integer.")
            assert "How many tests?" in terminal.screen.visible()
            assert "Submitting answers..." not in terminal.screen.visible()
            assert "Ask answer failed" not in terminal.screen.document
            assert len(server.requests) == 1
            terminal.send(b"\x1b[H" + b"\x1b[3~" * len("NOT-NUMBER") + b"42\x13")
            terminal.until("ANSWER-CORRECTED")
            terminal.quit()
    with SqliteStore(state / "voidcode.db") as store:
        session = store.sessions(workspace=str(workspace))[0]
        answers = [event.payload for event in store.events(session.session_id) if event.event_type == "core.ask_answered"]
        assert len(answers) == 1 and answers[0]["values"] == {"count": 42, "reason": "Keep existing behavior"}
    assert len(server.requests) == 2
    answer = next(message for message in server.requests[-1]["messages"] if message.get("tool_call_id") == "ask-invalid")
    assert json.loads(answer["content"])["text"].endswith("How many tests?: 42\nDescribe concern: Keep existing behavior")
