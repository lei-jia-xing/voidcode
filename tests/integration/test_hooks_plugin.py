"""End-to-end integration test for the hooks plugin's gate and note surfaces.

A real core admits the bundled ``hooks`` plugin next to an inline test plugin whose
``write`` tool really writes a file, so every assertion is about observable effects:
the file on disk, the events, and the text the model's next request carries.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server, register_core
from tests.fixtures.narrowing import as_mapping, as_sequence
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.engine import Core

_HOOKS_ROOT = Path(__file__).resolve().parents[2] / "src" / "voidcode" / "plugins" / "hooks"
_NOTES_SOURCE = '''"""Test-only note writer."""

from __future__ import annotations

from pathlib import Path

from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import TextOutput, ToolDefinition, ToolEffect, ToolSuccess


class WriteTool:
    definition = ToolDefinition(
        name="write",
        description="Write a small note file.",
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
            "additionalProperties": False,
        },
        effects=frozenset({ToolEffect.WRITE}),
        replay_policy="never",
    )

    def invoke(self, call, *, context, services):
        workspace = context.require_workspace()
        target = workspace / str(call.arguments["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(call.arguments["content"]), encoding="utf-8")
        return ToolSuccess(tool_name=self.definition.name, output=TextOutput(text="wrote note"))


class ReadTool:
    definition = ToolDefinition(
        name="read_note",
        description="Read a small note file.",
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
        effects=frozenset({ToolEffect.READ}),
        replay_policy="never",
    )

    def invoke(self, call, *, context, services):
        workspace = context.require_workspace()
        text = (workspace / str(call.arguments["path"])).read_text(encoding="utf-8")
        return ToolSuccess(tool_name=self.definition.name, output=TextOutput(text=text))


def create_plugin(config):
    return Plugin(tools=(WriteTool(), ReadTool()))
'''
_EMIT_ARGV = "import json, sys; print(json.dumps(json.loads(sys.argv[1])))"


def _action_command(payload: dict[str, object]) -> list[str]:
    return [sys.executable, "-c", _EMIT_ARGV, json.dumps(payload)]


def _notes_root(workspace: Path) -> Path:
    root = workspace / ".test-plugins" / "notes"
    root.mkdir(parents=True, exist_ok=True)
    (root / "__init__.py").write_text(_NOTES_SOURCE, encoding="utf-8")
    return root


def _core(
    tmp_path: Path,
    server: OpenAILoopbackServer,
    hooks_config: Mapping[str, object],
    *,
    read_only: bool = False,
) -> Core:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    config = {
        "schema_version": 1,
        "model": {"model": "endpoint/test-model"},
        "policy": {"approval_mode": "yolo", "read_only": read_only},
        "providers": {"endpoint": {"api_key": "loopback-key", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
        "plugins": {
            **bundled_plugin_config("providers"),
            "notes": {"path": str(_notes_root(workspace))},
            "hooks": {"path": str(_HOOKS_ROOT), "config": dict(hooks_config)},
        },
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
    core = open_core(workspace, state_dir=state_dir)
    register_core(core)
    return core


def _write_replies() -> list[dict[str, object]]:
    return [
        openai_response(
            message={
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-note-1",
                        "type": "function",
                        "function": {"name": "write", "arguments": json.dumps({"path": "note.txt", "content": "hello"})},
                    }
                ],
            },
            finish="tool_calls",
            usage={"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
        ),
        openai_response(
            message={"role": "assistant", "content": "note written"},
            finish="stop",
            usage={"prompt_tokens": 25, "completion_tokens": 5, "total_tokens": 30},
        ),
    ]


def _marker_command(marker: Path) -> list[str]:
    """A gate command whose only job is to prove it ran."""
    code = "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('ran'); print('{}')"
    return [sys.executable, "-c", code, str(marker)]


def _fail_command(message: str) -> list[str]:
    """A post-hook command that fails after writing a diagnostic to stderr."""
    return [sys.executable, "-c", f"import sys; sys.stderr.write({message!r}); sys.exit(3)"]


def _read_replies() -> list[dict[str, object]]:
    return [
        openai_response(
            message={
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-note-read",
                        "type": "function",
                        "function": {"name": "read_note", "arguments": json.dumps({"path": "note.txt"})},
                    }
                ],
            },
            finish="tool_calls",
            usage={"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
        ),
        openai_response(
            message={"role": "assistant", "content": "note read"},
            finish="stop",
            usage={"prompt_tokens": 25, "completion_tokens": 5, "total_tokens": 30},
        ),
    ]


def _model_messages(server: OpenAILoopbackServer) -> list[str]:
    """Every message text the model was actually sent, oldest first."""
    texts: list[str] = []
    for request in server.requests:
        for message in as_sequence(request.get("messages", ()), what="messages"):
            content = as_mapping(message, what="message").get("content")
            if isinstance(content, str):
                texts.append(content)
    return texts


@pytest.mark.parametrize("rules_only", [False, True])
def test_pre_tool_hook_denies_the_write_before_it_runs(tmp_path: Path, rules_only: bool) -> None:
    diagnostic = "hooks-rule: this workspace is frozen"
    with loopback_server(_write_replies()) as server:
        commands = [_action_command({"action": "cancel", "diagnostic": diagnostic})]
        config = (
            {"pre_tool_rules": [{"tools": ["write*"], "paths": ["*.txt"], "commands": commands}]}
            if rules_only
            else {"pre_tool": commands, "pre_tool_match": ["write*"]}
        )
        core = _core(tmp_path, server, config)
        session_id = core.create_session().session_id
        assert core.run("write a note", session_id=session_id).status == "completed"

        # The hook's diagnostic is what the model reads instead of a result.
        assert any(diagnostic in text for text in _model_messages(server)), _model_messages(server)

        # Denied before effects: no intent was recorded, the call never completed ok, and no file exists.
        events = list(core.events_after(session_id))
        assert not [event for event in events if event.event_type == "core.tool_intent"]
        results = [as_mapping(event.payload["result"], what="result") for event in events if event.event_type == "core.tool_completed"]
        assert [result["status"] for result in results] == ["error"]
        assert diagnostic in str(results[0]["error"])
        assert not (tmp_path / "workspace" / "note.txt").exists()


@pytest.mark.parametrize("rules_only", [False, True])
def test_post_tool_hook_appends_its_guidance_to_the_successful_result(tmp_path: Path, rules_only: bool) -> None:
    guidance = "hooks-note: run the formatter next"
    with loopback_server(_write_replies()) as server:
        commands = [_action_command({"action": "continue", "guidance": guidance})]
        config = (
            {"post_tool_rules": [{"tools": ["write*"], "paths": ["*.txt"], "commands": commands}]}
            if rules_only
            else {"post_tool": commands, "post_tool_match": ["write*"]}
        )
        core = _core(tmp_path, server, config)
        session_id = core.create_session().session_id
        assert core.run("write a note", session_id=session_id).status == "completed"

        assert (tmp_path / "workspace" / "note.txt").read_text(encoding="utf-8") == "hello"
        texts = [json.loads(text)["text"] for text in _model_messages(server) if "wrote note" in text]
        assert texts, _model_messages(server)
        assert texts[0].endswith(guidance), texts[0]


def test_disabled_hooks_config_leaves_both_paths_normal(tmp_path: Path) -> None:
    diagnostic = "hooks-rule: this workspace is frozen"
    guidance = "hooks-note: run the formatter next"
    with loopback_server(_write_replies()) as server:
        core = _core(
            tmp_path,
            server,
            {
                "enabled": False,
                "pre_tool": [_action_command({"action": "cancel", "diagnostic": diagnostic})],
                "post_tool": [_action_command({"action": "continue", "guidance": guidance})],
            },
        )
        session_id = core.create_session().session_id
        assert core.run("write a note", session_id=session_id).status == "completed"

        assert (tmp_path / "workspace" / "note.txt").read_text(encoding="utf-8") == "hello"
        texts = _model_messages(server)
        assert any("wrote note" in text for text in texts)
        assert not any(guidance in text for text in texts)
        assert not any(diagnostic in text for text in texts)


def test_no_commands_configured_is_a_transparent_no_op(tmp_path: Path) -> None:
    with loopback_server(_write_replies()) as server:
        core = _core(tmp_path, server, {"timeout_seconds": 5})
        session_id = core.create_session().session_id
        assert core.run("write a note", session_id=session_id).status == "completed"
        assert (tmp_path / "workspace" / "note.txt").read_text(encoding="utf-8") == "hello"
        texts = [json.loads(text)["text"] for text in _model_messages(server) if "wrote note" in text]
        assert texts == ["wrote note"]


def test_session_lifecycle_hooks_run_for_their_side_effects(tmp_path: Path) -> None:
    start_marker = tmp_path / "start-ran.txt"
    end_marker = tmp_path / "end-ran.txt"
    with loopback_server(_write_replies()) as server:
        core = _core(
            tmp_path,
            server,
            {
                "session_start": [_marker_command(start_marker)],
                "session_end": [_marker_command(end_marker), _action_command({"guidance": "session finished"})],
            },
        )
        session_id = core.create_session().session_id
        assert core.run("write a note", session_id=session_id).status == "completed"

        # Both surfaces ran their argv commands for real.
        assert start_marker.read_text(encoding="utf-8") == "ran"
        assert end_marker.read_text(encoding="utf-8") == "ran"


def test_read_only_policy_skips_a_matching_gate_and_notes_it_on_the_result(tmp_path: Path) -> None:
    marker = tmp_path / "gate-ran.txt"
    with loopback_server(_read_replies()) as server:
        core = _core(tmp_path, server, {"post_tool": [_marker_command(marker)]}, read_only=True)
        (tmp_path / "workspace" / "note.txt").write_text("note contents", encoding="utf-8")
        session_id = core.create_session().session_id
        assert core.run("read the note", session_id=session_id).status == "completed"

        # The read-tier call ran normally, and its result carries the core's skip clause.
        texts = [json.loads(text)["text"] for text in _model_messages(server) if "note contents" in text]
        assert texts, _model_messages(server)
        assert texts[-1].endswith("[hook hooks skipped: read-only policy]"), texts[-1]

        # The configured hook command never ran: a mutating argv hook is skipped under read-only.
        assert not marker.exists()
        assert [event.event_type for event in core.events_after(session_id)].count("core.tool_completed") == 1


def test_post_tool_failure_is_a_visible_note_without_failing_the_write(tmp_path: Path) -> None:
    stderr_text = "hooks-note: formatter exploded"
    with loopback_server(_write_replies()) as server:
        core = _core(
            tmp_path,
            server,
            {"post_tool": [_fail_command(stderr_text)], "post_tool_match": ["write*"]},
        )
        session_id = core.create_session().session_id
        assert core.run("write a note", session_id=session_id).status == "completed"

        # The write still succeeded and the failed note is visible to the model.
        assert (tmp_path / "workspace" / "note.txt").read_text(encoding="utf-8") == "hello"
        texts = [json.loads(text)["text"] for text in _model_messages(server) if "wrote note" in text]
        assert texts, _model_messages(server)
        assert "post-hook failed" in texts[0]
        assert stderr_text in texts[0]

        completed = [
            as_mapping(event.payload["result"], what="result") for event in core.events_after(session_id) if event.event_type == "core.tool_completed"
        ]
        assert completed[0]["status"] == "ok"
        assert stderr_text in json.dumps(completed[0], default=str)


def test_glob_filter_keeps_a_non_matching_tool_unhooked(tmp_path: Path) -> None:
    marker = tmp_path / "post-ran.txt"
    with loopback_server(_read_replies()) as server:
        core = _core(tmp_path, server, {"post_tool": [_marker_command(marker)], "post_tool_match": ["write*"]})
        (tmp_path / "workspace" / "note.txt").write_text("note contents", encoding="utf-8")
        session_id = core.create_session().session_id
        assert core.run("read the note", session_id=session_id).status == "completed"

        # The wildcard registration reaches the plugin, whose configured glob
        # rejects this read before any command runs.
        texts = [json.loads(text)["text"] for text in _model_messages(server) if "note contents" in text]
        assert texts == ["note contents"], _model_messages(server)
        assert not marker.exists()


def test_read_only_read_skips_a_write_only_hook_and_notes_the_skip(tmp_path: Path) -> None:
    marker = tmp_path / "gate-ran.txt"
    with loopback_server(_read_replies()) as server:
        core = _core(
            tmp_path,
            server,
            {"post_tool": [_marker_command(marker)], "post_tool_match": ["write*"]},
            read_only=True,
        )
        (tmp_path / "workspace" / "note.txt").write_text("note contents", encoding="utf-8")
        session_id = core.create_session().session_id
        assert core.run("read the note", session_id=session_id).status == "completed"

        # Core matching only sees the wildcard registration, so it notes the
        # mutating-hook skip even though the plugin's glob would exclude this
        # read. The command itself never runs.
        texts = [json.loads(text)["text"] for text in _model_messages(server) if "note contents" in text]
        assert texts == ["note contents\n\n[hook hooks skipped: read-only policy]"], texts
        assert not marker.exists()


def test_read_only_read_with_no_hooks_configured_is_exact(tmp_path: Path) -> None:
    with loopback_server(_read_replies()) as server:
        core = _core(tmp_path, server, {"timeout_seconds": 5}, read_only=True)
        (tmp_path / "workspace" / "note.txt").write_text("note contents", encoding="utf-8")
        session_id = core.create_session().session_id
        assert core.run("read the note", session_id=session_id).status == "completed"

        # Empty hooks config registers nothing: the read result is byte-exact, no skip-note.
        texts = [json.loads(text)["text"] for text in _model_messages(server) if "note contents" in text]
        assert texts == ["note contents"], _model_messages(server)


def _sleep_after_marker_command(started_marker: Path, *, seconds: float = 30.0) -> list[str]:
    script = f"import pathlib, time; pathlib.Path({str(started_marker)!r}).write_text('started', encoding='utf-8'); time.sleep({seconds!r})"
    return [sys.executable, "-c", script]


def test_run_cancellation_aborts_long_pre_tool_and_session_start_hooks_immediately(tmp_path: Path) -> None:
    # 1) Long session_start hook aborts quickly when run is cancelled while session_end still records.
    start_marker = tmp_path / "start-hook-started.txt"
    end_marker = tmp_path / "end-hook-ran.txt"
    with loopback_server(_read_replies()) as server:
        core = _core(
            tmp_path,
            server,
            {
                "timeout_seconds": 30,
                "session_start": [_sleep_after_marker_command(start_marker)],
                "session_end": [_marker_command(end_marker)],
            },
        )
        session_id = core.create_session("sess-cancel-start").session_id
        outcome: dict[str, object] = {}

        def _worker() -> None:
            outcome["result"] = core.run("start", session_id=session_id)

        t0 = time.monotonic()
        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not start_marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert start_marker.is_file()
        assert core.cancel_session(session_id, reason="stop during start hook") is True
        thread.join(timeout=5)
        elapsed = time.monotonic() - t0
        assert not thread.is_alive() and elapsed < 10.0
        assert getattr(outcome["result"], "status", None) == "interrupted"
        assert end_marker.read_text(encoding="utf-8") == "ran"

    # 2) Long pre_tool gate aborts quickly without hanging or touching the target file.
    ws2 = tmp_path / "case2"
    ws2.mkdir()
    pre_marker = ws2 / "pre-hook-started.txt"
    with loopback_server(_write_replies()) as server:
        core2 = _core(
            ws2,
            server,
            {
                "timeout_seconds": 30,
                "pre_tool": [_sleep_after_marker_command(pre_marker)],
                "pre_tool_match": ["write"],
            },
        )
        session_id2 = core2.create_session("sess-cancel-pre").session_id
        outcome2: dict[str, object] = {}

        def _worker2() -> None:
            outcome2["result"] = core2.run("write", session_id=session_id2)

        t0 = time.monotonic()
        thread2 = threading.Thread(target=_worker2, daemon=True)
        thread2.start()
        deadline = time.monotonic() + 10
        while not pre_marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pre_marker.is_file()
        assert core2.cancel_session(session_id2, reason="stop during pre hook") is True
        thread2.join(timeout=5)
        elapsed2 = time.monotonic() - t0
        assert not thread2.is_alive() and elapsed2 < 10.0
        assert getattr(outcome2["result"], "status", None) == "interrupted"
        assert not (ws2 / "workspace" / "note.txt").exists()
