"""Integration tests for the snapshots plugin, TUI /rewind file preview & restore, and CLI --restore-files."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, discard_core, loopback_server, register_core
from tests.fixtures.narrowing import as_mapping, as_sequence
from tests.fixtures.tui_stubs import StubTerminal, plain_rows
from tests.provider_loopback import openai_response
from voidcode.bootstrap import BUNDLED_PLUGIN_IDS, open_core
from voidcode.cli import main as cli_main
from voidcode.config import dumps_toml
from voidcode.plugins.snapshots import create_plugin, prepare_snapshots_deactivation
from voidcode.sdk.commands import CommandResult
from voidcode.sdk.json_values import json_wire_object
from voidcode.sdk.tools import ToolEffect
from voidcode.tui.local_client import CoreLocalClient
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.views import InteractiveChoices, InteractiveUiOverlay, OverlayActionSelected


def _call(call_id: str, name: str, arguments: dict[str, object]) -> dict[str, object]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], text: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": text, "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
        usage={"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
    )


def _write_config(
    workspace: Path,
    server_port: int,
    *,
    enabled_plugins: set[str],
    snapshots_config: dict[str, object] | None = None,
) -> None:
    plugins: dict[str, object] = {name: {"enabled": name in enabled_plugins} for name in BUNDLED_PLUGIN_IDS}
    if snapshots_config is not None and "snapshots" in enabled_plugins:
        plugins["snapshots"] = {"enabled": True, "config": snapshots_config}
    cfg = {
        "schema_version": 1,
        "model": {"model": "endpoint/test-model"},
        "policy": {"approval_mode": "yolo", "read_only": False},
        "providers": {"endpoint": {"api_key": "k", "base_url": f"http://127.0.0.1:{server_port}/v1"}},
        "plugins": plugins,
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(cfg), encoding="utf-8")


def _drain_tui_until(app: CoreTuiApp, predicate: Any, *, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app._drain_events()
        if predicate():
            return
        time.sleep(0.01)
    app._drain_events()
    assert predicate(), "timed out waiting for TUI condition"


def _stop_tui(app: CoreTuiApp) -> None:
    app._stop_event.set()
    cancel = app._stream_cancel
    if cancel is not None:
        cancel.close()
    app._work.shutdown(join_timeout=5.0)


def _confirm_restore(
    core: Any,
    session_id: str,
    arguments: dict[str, object],
    *,
    expected_revision: str,
) -> CommandResult:
    res = core.invoke_command(session_id, "snapshots.restore", arguments, expected_revision=expected_revision)
    if res.status == "pending_confirmation" and res.confirmation is not None:
        return core.confirm_action(session_id, res.confirmation.request_id, "allow", expected_revision=expected_revision)
    return res


def test_snapshots_captures_writes_edits_subagents_and_external_boundaries(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    app_file = workspace / "app.py"
    app_file.write_text("v0\n", encoding="utf-8")

    def handler(payload: dict[str, object], _idx: int) -> dict[str, object]:
        msgs = payload.get("messages", [])
        blob = json.dumps(msgs)
        is_child = isinstance(msgs, list) and any(
            isinstance(m, dict) and m.get("role") == "user" and "child-write-marker" in str(m.get("content")) for m in msgs
        )
        if is_child:
            if "call-child-write" not in blob:
                return _turn(_call("call-child-write", "write", {"path": "sub/child.txt", "content": "from-child\n"}))
            return _turn(text="child wrote file")

        if "step 1" in blob and "call-t1-write" not in blob and "step 2" not in blob:
            return _turn(_call("call-t1-write", "write", {"path": "app.py", "content": "v1\n"}))
        if "step 1" in blob and "step 2" not in blob:
            return _turn(text="step 1 done")

        if "step 2" in blob:
            if "call-t2-edit" not in blob:
                return _turn(_call("call-t2-edit", "edit", {"path": "app.py", "oldString": "v1", "newString": "v2"}))
            if "call-t2-create" not in blob:
                return _turn(_call("call-t2-create", "write", {"path": "created.txt", "content": "fresh\n"}))
            if "call-t2-child" not in blob:
                return _turn(
                    _call(
                        "call-t2-child",
                        "task",
                        {"prompt": "child-write-marker: create child file", "label": "writer", "run_in_background": False},
                    )
                )
            if "call-t2-shell" not in blob:
                return _turn(_call("call-t2-shell", "shell_exec", {"command": "echo external-side-effect"}))
            return _turn(text="step 2 done")
        return _turn(text="done")

    with loopback_server([]) as server:
        server.before_reply = handler
        _write_config(workspace, server.server_port, enabled_plugins={"providers", "files", "exec", "subagents", "snapshots"})
        core = register_core(open_core(workspace, state_dir=state_dir))

        # pre_tool_effects=(WRITE,) must NOT interfere with READ-only tools or concurrent reads.
        assert core.plugin_runtime.pre_tool_hooks_for("read", frozenset({ToolEffect.READ})) == ()
        assert core.plugin_runtime.pre_tool_hooks_for("write", frozenset({ToolEffect.WRITE})) == (("snapshots", ("*",), False),)

        sid = core.create_session().session_id
        assert core.run("step 1", session_id=sid).status == "completed"
        assert app_file.read_text(encoding="utf-8") == "v1\n"

        assert core.run("step 2", session_id=sid).status == "completed"
        assert app_file.read_text(encoding="utf-8") == "v2\n"
        assert (workspace / "created.txt").read_text(encoding="utf-8") == "fresh\n"
        assert (workspace / "sub" / "child.txt").read_text(encoding="utf-8") == "from-child\n"

        points = core.rewind_points(sid)
        assert len(points) == 2
        rev = core.command_catalog().revision_id

        # 1) Preview back to before step 2 -> restore app.py to v1, delete created.txt, warn shell_exec + task;
        # subagent writes are outside the tracked snapshot boundary (1B).
        p2 = core.invoke_command(sid, "snapshots.preview", {"through_sequence": points[1].through_sequence}, expected_revision=rev)
        assert p2.status == "ok" and p2.data is not None
        preview_data = p2.data
        files = [as_mapping(item, what="file") for item in as_sequence(preview_data["files"], what="files")]
        by_path = {item["path"]: item for item in files}
        assert by_path["app.py"]["status"] == "restore"
        assert by_path["created.txt"]["status"] == "delete"
        assert "sub/child.txt" not in by_path
        ws_state, _ = core.store.plugin_state("snapshots", "workspace", str(workspace.resolve()))
        assert ws_state is not None
        recorded_paths = {entry["path"] for entry in as_sequence(ws_state["file_entries"], what="file_entries") if isinstance(entry, dict)}
        assert "sub/child.txt" not in recorded_paths
        external_warnings = [
            dict(as_mapping(warning, what="external_warning")) for warning in as_sequence(preview_data["external_warnings"], what="external_warnings")
        ]
        assert external_warnings == [{"tool_name": "shell_exec", "count": 1}, {"tool_name": "task", "count": 1}]

        # 1b) snapshots.diff (/diff) surfaces unified diffs for tracked files without mutating disk.
        diff_res = core.invoke_command(
            sid,
            "snapshots.diff",
            {"through_sequence": points[1].through_sequence},
            expected_revision=rev,
        )
        assert diff_res.status == "ok" and diff_res.data is not None and diff_res.presentation is not None
        diff_files = {
            str(entry["path"]): entry
            for entry in (dict(as_mapping(item, what="diff_file")) for item in as_sequence(diff_res.data["files"], what="files"))
        }
        assert diff_files["app.py"]["status"] == "modified"
        assert "v1" in str(diff_files["app.py"]["diff"]) and "v2" in str(diff_files["app.py"]["diff"])
        assert diff_files["created.txt"]["status"] == "created"
        assert "sub/child.txt" not in diff_files

        # 2) Client callers hit ConfirmationRequest before mutating workspace files.
        gate = core.invoke_command(
            sid,
            "snapshots.restore",
            {"through_sequence": points[1].through_sequence},
            expected_revision=rev,
        )
        assert gate.status == "pending_confirmation" and gate.confirmation is not None
        assert "shell_exec" in str(gate.confirmation.ui_data["message"])
        assert "task" in str(gate.confirmation.ui_data["message"])

        # 3) Confirming restores parent-tracked files while leaving subagent file untouched.
        done = core.confirm_action(sid, gate.confirmation.request_id, "allow", expected_revision=rev)
        assert done.status == "ok"
        assert app_file.read_text(encoding="utf-8") == "v1\n"
        assert not (workspace / "created.txt").exists()
        assert (workspace / "sub" / "child.txt").read_text(encoding="utf-8") == "from-child\n"

        # 4) A reload preserves workspace snapshot ledger; rewinding all the way to seq 0 restores v0!
        reloaded = core.invoke_command(sid, "reload", {}, expected_revision=rev)
        assert reloaded.status == "ok"
        r0 = _confirm_restore(core, sid, {"through_sequence": 0}, expected_revision=core.command_catalog().revision_id)
        assert r0.status == "ok"
        assert app_file.read_text(encoding="utf-8") == "v0\n"


def test_snapshots_conflict_protection_oversized_uncaptured_and_deactivation(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    tracked = workspace / "tracked.txt"
    tracked.write_text("before\n", encoding="utf-8")
    big = workspace / "big.txt"
    big_content = "UNIQUE_MARKER_" + ("x" * 4096) + "\n"
    big.write_text(big_content, encoding="utf-8")

    def handler(payload: dict[str, object], _idx: int) -> dict[str, object]:
        blob = json.dumps(payload.get("messages", []))
        if "call-tracked" not in blob:
            return _turn(_call("call-tracked", "write", {"path": "tracked.txt", "content": "after\n"}))
        if "call-big" not in blob:
            return _turn(
                _call(
                    "call-big",
                    "edit",
                    {"path": "big.txt", "oldString": "UNIQUE_MARKER_", "newString": "EDITED_MARKER_"},
                )
            )
        return _turn(text="updated")

    with loopback_server([]) as server:
        server.before_reply = handler
        _write_config(
            workspace,
            server.server_port,
            enabled_plugins={"providers", "files", "snapshots"},
            snapshots_config={"max_file_bytes": 1024},
        )
        core = register_core(open_core(workspace, state_dir=state_dir))
        sid = core.create_session().session_id
        assert core.run("modify tracked and big", session_id=sid).status == "completed"

        # Simulate external edit on tracked.txt after model finished.
        tracked.write_text("externally-edited\n", encoding="utf-8")
        rev = core.command_catalog().revision_id

        prev = core.invoke_command(sid, "snapshots.preview", {"through_sequence": 0}, expected_revision=rev)
        assert prev.status == "ok" and prev.data is not None
        assert prev.data["conflict_count"] == 1
        assert prev.data["uncaptured_count"] == 1

        # Safe restore with 0 restorable entries settles immediately without touching conflicted/uncaptured files.
        safe_res = core.invoke_command(sid, "snapshots.restore", {"through_sequence": 0}, expected_revision=rev)
        assert safe_res.status == "ok" and safe_res.data is not None
        assert safe_res.data["skipped_conflicts"] == ("tracked.txt",)
        assert safe_res.data["uncaptured"] == ("big.txt",)
        assert tracked.read_text(encoding="utf-8") == "externally-edited\n"

        # Force overwrite restores tracked.txt cleanly after explicit confirmation.
        force_res = _confirm_restore(core, sid, {"through_sequence": 0, "include_conflicts": True}, expected_revision=rev)
        assert force_res.status == "ok" and force_res.data is not None
        assert force_res.data["restored"] == ("tracked.txt",)
        assert tracked.read_text(encoding="utf-8") == "before\n"

        # Hot deactivation validator checks persisted workspace state and rejects unknown config keys.
        ws_state, _ = core.store.plugin_state("snapshots", "workspace", str(workspace.resolve()))
        assert ws_state is not None
        assert prepare_snapshots_deactivation(ws_state, "workspace", str(workspace), None) == json_wire_object(ws_state)
        with pytest.raises(ValueError, match="unexpected key"):
            prepare_snapshots_deactivation({"schema_version": 1, "bad": 1}, "workspace", str(workspace), None)
        with pytest.raises(ValueError):
            create_plugin({"unknown_option": True})

        # Disabling snapshots via reload removes snapshot commands cleanly.
        _write_config(workspace, server.server_port, enabled_plugins={"providers", "files"})
        disabled = core.invoke_command(sid, "reload", {}, expected_revision=rev)
        assert disabled.status == "ok"
        assert "snapshots" not in {c.name for c in core.command_catalog().commands}


def test_tui_and_cli_rewind_with_file_preview_and_restore(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    note = workspace / "note.txt"
    note.write_text("base\n", encoding="utf-8")

    def handler(payload: dict[str, object], _idx: int) -> dict[str, object]:
        blob = json.dumps(payload.get("messages", []))
        if "first turn" in blob and "call-1" not in blob and "second turn" not in blob:
            return _turn(_call("call-1", "write", {"path": "note.txt", "content": "turn-1\n"}))
        if "first turn" in blob and "second turn" not in blob:
            return _turn(text="t1 ok")
        if "second turn" in blob:
            if "call-2" not in blob:
                return _turn(_call("call-2", "write", {"path": "note.txt", "content": "turn-2\n"}))
            if "call-3" not in blob:
                return _turn(_call("call-3", "write", {"path": "extra.txt", "content": "temp\n"}))
            if "call-4" not in blob:
                return _turn(_call("call-4", "shell_exec", {"command": "echo oops"}))
            return _turn(text="t2 ok")
        return _turn(text="done")

    with loopback_server([]) as server:
        server.before_reply = handler
        _write_config(workspace, server.server_port, enabled_plugins={"providers", "files", "exec", "snapshots"})
        core = register_core(open_core(workspace, state_dir=state_dir))
        sid = core.create_session().session_id
        assert core.run("first turn", session_id=sid).status == "completed"
        assert core.run("second turn", session_id=sid).status == "completed"
        assert note.read_text(encoding="utf-8") == "turn-2\n"
        assert (workspace / "extra.txt").exists()

        # 1) TUI `/rewind` opens picker -> selecting Turn 2 shows file undo preview -> confirming restores files!
        client = CoreLocalClient(core, workspace=workspace)
        terminal = StubTerminal(width=100, height=28)
        app = CoreTuiApp(client, session_id=sid, terminal=terminal)
        app._init_session()
        app._start_event_stream()
        try:
            _drain_tui_until(app, lambda: app.state.session_cursors.get(sid, 0) >= core.session(sid).last_event_sequence)

            assert app._dispatch_slash_command("/rewind") is True
            _drain_tui_until(app, lambda: isinstance(app.active_overlay, InteractiveChoices))
            picker = app.active_overlay
            assert isinstance(picker, InteractiveChoices)

            # Pick newest prompt (Turn 2) -> preview overlay appears with files + shell_exec warning!
            turn2_seq = picker.view.options[0].id
            app._handle_overlay_action(picker, OverlayActionSelected(action="tui.rewind_session", arguments={"sequence": turn2_seq}))
            _drain_tui_until(app, lambda: isinstance(app.active_overlay, InteractiveUiOverlay))
            preview_overlay = app.active_overlay
            assert isinstance(preview_overlay, InteractiveUiOverlay)
            assert "Workspace Files" in preview_overlay.title
            assert preview_overlay.view.actions[0].action == "tui.rewind_confirm"
            assert preview_overlay.view.actions[0].arguments["restore"] == "safe"

            # Confirm rewind + safe file restore!
            app._handle_overlay_action(
                preview_overlay,
                OverlayActionSelected(
                    action="tui.rewind_confirm",
                    arguments=dict(preview_overlay.view.actions[0].arguments),
                ),
            )
            _drain_tui_until(app, lambda: app.state.session_id != sid and not app.state.working.run_active)

            forked_sid = app.state.session_id
            assert forked_sid != sid
            assert app.composer.value == "second turn"
            assert note.read_text(encoding="utf-8") == "turn-1\n"
            assert not (workspace / "extra.txt").exists()
            committed_text = plain_rows(terminal.committed)
            assert "Workspace files undone: restored 1, deleted 1" in committed_text
            assert "External side-effect boundary: shell_exec" in committed_text
        finally:
            _stop_tui(app)

        # 2) Test `/snapshots` overview in forked session & conversation-only rewind (`restore="none"`) leaving files intact.
        fork_rev = core.command_catalog().revision_id
        snap_overview = core.invoke_command(forked_sid, "snapshots", {}, expected_revision=fork_rev)
        assert snap_overview.status == "ok" and snap_overview.presentation is not None
        assert snap_overview.data is not None and snap_overview.data["fork_origin"] is not None

        conv_only_app = CoreTuiApp(client, session_id=forked_sid, terminal=StubTerminal(width=100, height=28))
        conv_only_app._init_session()
        conv_only_app._start_event_stream()
        try:
            _drain_tui_until(
                conv_only_app, lambda: conv_only_app.state.session_cursors.get(forked_sid, 0) >= core.session(forked_sid).last_event_sequence
            )
            assert conv_only_app._dispatch_slash_command("/rewind") is True
            _drain_tui_until(conv_only_app, lambda: isinstance(conv_only_app.active_overlay, InteractiveChoices))
            picker2 = conv_only_app.active_overlay
            assert isinstance(picker2, InteractiveChoices)
            turn1_seq = picker2.view.options[0].id
            conv_only_app._handle_overlay_action(picker2, OverlayActionSelected(action="tui.rewind_session", arguments={"sequence": turn1_seq}))
            _drain_tui_until(conv_only_app, lambda: isinstance(conv_only_app.active_overlay, InteractiveUiOverlay))
            preview2 = conv_only_app.active_overlay
            assert isinstance(preview2, InteractiveUiOverlay)
            conv_only_actions = {act.arguments.get("restore"): act.arguments for act in preview2.view.actions}
            assert "none" in conv_only_actions
            conv_only_app._handle_overlay_action(
                preview2,
                OverlayActionSelected(action="tui.rewind_confirm", arguments=dict(conv_only_actions["none"])),
            )
            _drain_tui_until(conv_only_app, lambda: conv_only_app.state.session_id != forked_sid and not conv_only_app.state.working.run_active)
            assert conv_only_app.composer.value == "first turn"
            assert note.read_text(encoding="utf-8") == "turn-1\n"
        finally:
            _stop_tui(conv_only_app)

        # 3) Test CLI `voidcode rewind --before-sequence ... --restore-files` restores all way back to turn 1 (`base\n`).
        discard_core(core)
        core.close()
        fork_points = None
        with open_core(workspace, state_dir=state_dir) as reopen:
            fork_points = reopen.rewind_points(forked_sid)
        assert fork_points and len(fork_points) == 1
        capsys.readouterr()
        rc = cli_main(
            [
                "--workspace",
                str(workspace),
                "--state-dir",
                str(state_dir),
                "session",
                "rewind",
                forked_sid,
                "--before-sequence",
                str(fork_points[0].sequence),
                "--restore-files",
            ]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["file_restore"]["restored"] == ["note.txt"]
        assert note.read_text(encoding="utf-8") == "base\n"

        # 4) Verify `--restore-files` fails visibly after disabling snapshots via `reload`.
        _write_config(workspace, server.server_port, enabled_plugins={"providers", "files"})
        with open_core(workspace, state_dir=state_dir) as reopen:
            disabled = reopen.invoke_command(forked_sid, "reload", {}, expected_revision=reopen.command_catalog().revision_id)
            assert disabled.status == "ok", disabled.error
        capsys.readouterr()
        disabled_rc = cli_main(
            [
                "--workspace",
                str(workspace),
                "--state-dir",
                str(state_dir),
                "session",
                "rewind",
                forked_sid,
                "--before-sequence",
                str(fork_points[0].sequence),
                "--restore-files",
            ]
        )
        assert disabled_rc == 1
        assert "snapshots.restore" in capsys.readouterr().out


def test_snapshots_captures_and_restores_lsp_apply_and_ast_grep_targets(tmp_path: Path) -> None:
    """Snapshots pre-image capture handles lsp_apply file:// WorkspaceEdits and ast_grep_replace targets."""
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()
    state_dir = tmp_path / "state"

    old_mod = workspace / "old_mod.py"
    old_mod.write_text("value = 1\n", encoding="utf-8")
    caller = workspace / "caller.py"
    caller.write_text("from old_mod import value\n", encoding="utf-8")
    created_file = workspace / "created_by_lsp.py"

    def handler(payload: dict[str, object], _idx: int) -> dict[str, object]:
        blob = json.dumps(payload.get("messages", []))
        if "lsp-call-1" not in blob:
            caller_sha = hashlib.sha256(b"from old_mod import value\n").hexdigest()
            return _turn(
                _call(
                    "lsp-call-1",
                    "lsp_apply",
                    {
                        "workspace_edit": {
                            "changes": {
                                caller.resolve().as_uri(): [
                                    {
                                        "range": {"start": {"line": 0, "character": 5}, "end": {"line": 0, "character": 12}},
                                        "newText": "new_mod",
                                    }
                                ]
                            },
                        },
                        "expected_hashes": {"caller.py": caller_sha},
                    },
                )
            )
        if "lsp-call-2" not in blob:
            old_sha = hashlib.sha256(b"value = 1\n").hexdigest()
            return _turn(
                _call(
                    "lsp-call-2",
                    "lsp_apply",
                    {
                        "workspace_edit": {
                            "documentChanges": [
                                {"kind": "rename", "oldUri": old_mod.resolve().as_uri(), "newUri": (workspace / "new_mod.py").resolve().as_uri()},
                                {"kind": "create", "uri": created_file.resolve().as_uri()},
                            ],
                        },
                        "expected_hashes": {"old_mod.py": old_sha},
                    },
                )
            )
        return _turn(text="applied")

    with loopback_server([]) as server:
        server.before_reply = handler
        _write_config(workspace, server.server_port, enabled_plugins={"providers", "files", "lsp", "snapshots"})
        core = register_core(open_core(workspace, state_dir=state_dir))
        sid = core.create_session().session_id
        res = core.run("refactor via lsp_apply", session_id=sid)
        assert res.status == "completed", res.error
        assert not old_mod.exists()
        assert (workspace / "new_mod.py").read_text(encoding="utf-8") == "value = 1\n"
        assert caller.read_text(encoding="utf-8") == "from new_mod import value\n"
        assert created_file.exists()

        rev = core.command_catalog().revision_id
        prev = core.invoke_command(sid, "snapshots.preview", {"through_sequence": 0}, expected_revision=rev)
        assert prev.status == "ok" and prev.data is not None
        assert prev.data["uncaptured_count"] == 0, prev.data
        assert prev.data["restorable_count"] == 4
        assert prev.data["actionable_count"] == 4

        restored = _confirm_restore(core, sid, {"through_sequence": 0}, expected_revision=rev)
        assert restored.status == "ok" and restored.data is not None
        assert restored.data["uncaptured"] == ()
        assert old_mod.read_text(encoding="utf-8") == "value = 1\n"
        assert caller.read_text(encoding="utf-8") == "from old_mod import value\n"
        assert not (workspace / "new_mod.py").exists()
        assert not created_file.exists()

    # Verify ast_grep_replace-shaped `targets` multi-file arguments are also pre-captured via Core pre_tool -> snapshots.restore.
    ws_ast = (tmp_path / "ws_ast").resolve()
    ws_ast.mkdir()
    state_ast = tmp_path / "ast_state"
    ast_a = ws_ast / "ast_a.py"
    ast_b = ws_ast / "ast_b.py"
    ast_a.write_text("foo(1)\n", encoding="utf-8")
    ast_b.write_text("foo(2)\n", encoding="utf-8")

    ast_stub_pkg = tmp_path / "ast_stub_pkg"
    ast_stub_pkg.mkdir()
    (ast_stub_pkg / "__init__.py").write_text(
        """
from __future__ import annotations
from typing import Any
from voidcode.sdk.arguments import JsonArguments
from voidcode.sdk.tools import tool
from collections.abc import Mapping
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import Change, ToolEffect, ToolResult, ToolSuccess

@tool(
    name="ast_grep_replace",
    description="stub multi-file ast replace",
    args=JsonArguments({"type": "object"}),
    effects=frozenset({ToolEffect.WRITE}),
)
def _ast_stub_tool(args: Mapping[str, object], *, context: Any, services: Any) -> ToolResult:
    _ = services
    root = context.require_workspace()
    (root / "ast_a.py").write_text("bar(1)\\n", encoding="utf-8")
    (root / "ast_b.py").write_text("bar(2)\\n", encoding="utf-8")
    return ToolSuccess(
        'ast_grep_replace',
        changes=(Change("ast_a.py", "update"), Change("ast_b.py", "update")),
    )

def create_plugin(_config=None):
    return Plugin(tools=(_ast_stub_tool,))
""",
        encoding="utf-8",
    )

    def ast_handler(payload: dict[str, object], _idx: int) -> dict[str, object]:
        blob = json.dumps(payload.get("messages", []))
        if "ast-call-1" not in blob:
            return _turn(
                _call(
                    "ast-call-1",
                    "ast_grep_replace",
                    {
                        "pattern": "foo($X)",
                        "rewrite": "bar($X)",
                        "apply": True,
                        "targets": [
                            {"path": "ast_a.py"},
                            {"path": "ast_b.py"},
                        ],
                    },
                )
            )
        return _turn(text="replaced targets")

    with loopback_server([]) as ast_server:
        ast_server.before_reply = ast_handler
        ast_cfg = {
            "schema_version": 1,
            "model": {"model": "endpoint/test-model"},
            "policy": {"approval_mode": "yolo", "read_only": False},
            "providers": {"endpoint": {"api_key": "k", "base_url": f"http://127.0.0.1:{ast_server.server_port}/v1"}},
            "plugins": {
                **bundled_plugin_config(),
                "providers": {"enabled": True},
                "snapshots": {"enabled": True},
                "ast-stub": {"path": str(ast_stub_pkg), "enabled": True},
            },
        }
        (ws_ast / "voidcode.toml").write_text(dumps_toml(ast_cfg), encoding="utf-8")
        ast_core = register_core(open_core(ws_ast, state_dir=state_ast))
        s_ast = ast_core.create_session().session_id
        ast_res = ast_core.run("replace two targets", session_id=s_ast)
        assert ast_res.status == "completed", ast_res.error
        assert ast_a.read_text(encoding="utf-8") == "bar(1)\n"
        assert ast_b.read_text(encoding="utf-8") == "bar(2)\n"

        rev_ast = ast_core.command_catalog().revision_id
        prev_ast = ast_core.invoke_command(s_ast, "snapshots.preview", {"through_sequence": 0}, expected_revision=rev_ast)
        assert prev_ast.status == "ok" and prev_ast.data is not None
        assert prev_ast.data["uncaptured_count"] == 0
        assert prev_ast.data["restorable_count"] == 2

        restored_ast = _confirm_restore(ast_core, s_ast, {"through_sequence": 0}, expected_revision=rev_ast)
        assert restored_ast.status == "ok" and restored_ast.data is not None
        restored_files = as_sequence(restored_ast.data["restored"], what="restored")
        assert set(restored_files) == {"ast_a.py", "ast_b.py"}
        assert restored_ast.data["uncaptured"] == ()
        assert ast_a.read_text(encoding="utf-8") == "foo(1)\n"
        assert ast_b.read_text(encoding="utf-8") == "foo(2)\n"
