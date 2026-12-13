"""End-to-end integration tests for the redesigned zero-compat /plan workflow."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import tomllib
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, discard_core, loopback_server, register_core
from tests.fixtures.tui_stubs import StubClient
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.engine import Core
from voidcode.core.storage.store import SequenceConflict, StateVersionConflict
from voidcode.plugins.plan.plan_plugin import PLAN_MODE_INSTRUCTION
from voidcode.sdk._client_protocol import (
    ClientCapabilities,
    ClientCapability,
)
from voidcode.tui.chrome import resolve_chrome
from voidcode.tui.statusline import StatuslineSnapshot, render_statusline_row
from voidcode.tui.styles import Styles

_PLAN_PLUGIN_ROOT = Path(__file__).resolve().parents[2] / "src" / "voidcode" / "plugins" / "plan"
_WRITE_TOOL_PLUGIN_SOURCE = '''"""Test-only plugin exposing one write-tier tool and one static system prefix."""

from __future__ import annotations

from voidcode.sdk.hooks import ContextContribution
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import TextOutput, ToolDefinition, ToolEffect, ToolSuccess


class NotesWriteTool:
    definition = ToolDefinition(
        name="notes_write",
        description="Write a note (test write-tier tool).",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        effects=frozenset({ToolEffect.WRITE}),
        replay_policy="never",
    )

    def invoke(self, call, *, context, services):
        _ = (call, context, services)
        return ToolSuccess(tool_name=self.definition.name, output=TextOutput(text="notes written"))


def _static_context(_context, _services):
    return ContextContribution(content="STATIC_WORKSPACE_PREFIX", role="system", cache_scope="static")


def create_plugin(config):
    _ = config
    return Plugin(tools=(NotesWriteTool(),), context=_static_context)
'''


def _write_tool_plugin(workspace: Path) -> Path:
    root = workspace / ".test-plugins" / "notes"
    root.mkdir(parents=True, exist_ok=True)
    (root / "__init__.py").write_text(_WRITE_TOOL_PLUGIN_SOURCE, encoding="utf-8")
    return root


def _core(
    tmp_path: Path,
    server: OpenAILoopbackServer,
    *,
    read_only: bool = False,
    state_dir: Path | None = None,
    plan_enabled: bool = True,
    roles: dict[str, str] | None = None,
    providers_enabled: bool = True,
) -> Core:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    resolved_state = state_dir if state_dir is not None else tmp_path / "state"
    resolved_state.mkdir(parents=True, exist_ok=True)
    notes_root = _write_tool_plugin(workspace)
    model_cfg: dict[str, object] = {"model": "openai/gpt-4o"}
    if roles:
        model_cfg["roles"] = dict(roles)
    plugins_cfg: dict[str, object] = {
        **bundled_plugin_config("files"),
        "providers": {"enabled": providers_enabled},
        "plan": {"path": str(_PLAN_PLUGIN_ROOT), "enabled": plan_enabled},
        "notes": {"path": str(notes_root)},
    }
    config = {
        "schema_version": 1,
        "model": model_cfg,
        "policy": {"approval_mode": "ask", "read_only": read_only},
        "providers": {
            "openai": {
                "api_key": "loopback-test-key",
                "base_url": f"http://127.0.0.1:{server.server_port}/v1",
            }
        },
        "plugins": plugins_cfg,
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
    core = register_core(open_core(workspace, state_dir=resolved_state))
    return core


def _invoke(core: Core, session_id: str, name: str, arguments: dict[str, object]):
    return core.invoke_command(session_id, name, arguments, expected_revision=core.command_catalog().revision_id)


def _tool_names(request: dict[str, object]) -> list[str]:
    tools = request.get("tools")
    if not isinstance(tools, list):
        return []
    names: list[str] = []
    for entry in tools:
        if isinstance(entry, dict) and isinstance(entry.get("function"), dict):
            names.append(str(entry["function"]["name"]))  # type: ignore[index]
    return names


def _text(request: dict[str, object]) -> str:
    messages = request.get("messages")
    if not isinstance(messages, list):
        return ""
    return "\n".join(str(msg.get("content", "")) for msg in messages if isinstance(msg, dict))


def test_plan_role_switching_local_file_edit_approve_handoff_and_rewind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for env_key in ("OPENAI_API_KEY", "ENDPOINT_API_KEY", "ENDPOINT_BASE_URL"):
        monkeypatch.delenv(env_key, raising=False)
    initial_plan = "# Plan\n\n- Wire role model overlay\n- Draft step\n"
    initial_hash = hashlib.sha256(initial_plan.encode("utf-8")).hexdigest()
    plan_uri_1 = "local://plans/01-clean-plan-ux.md"
    replies: list[dict[str, object]] = [
        # Turn 1: baseline default model
        openai_response(message={"role": "assistant", "content": "baseline"}, finish="stop"),
        # Turn 2a: inside /plan (uses plan role model) -> writes local://plans/01-clean-plan-ux.md (no approval needed!)
        openai_response(
            message={
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-write-plan",
                        "type": "function",
                        "function": {
                            "name": "write",
                            "arguments": json.dumps({"path": plan_uri_1, "content": initial_plan}),
                        },
                    }
                ],
            },
            finish="tool_calls",
        ),
        # Turn 2b: edits local://plans/01-clean-plan-ux.md and tries writing a workspace file (must be denied!)
        openai_response(
            message={
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-edit-plan",
                        "type": "function",
                        "function": {
                            "name": "edit",
                            "arguments": json.dumps(
                                {
                                    "path": plan_uri_1,
                                    "expectedHash": initial_hash,
                                    "oldString": "- Draft step",
                                    "newString": "- Hand off approved steps",
                                }
                            ),
                        },
                    },
                    {
                        "id": "call-deny-ws",
                        "type": "function",
                        "function": {
                            "name": "write",
                            "arguments": json.dumps({"path": "forbidden.txt", "content": "nope"}),
                        },
                    },
                ],
            },
            finish="tool_calls",
        ),
        # Turn 2c: assistant summarizes plan after edits succeed and workspace write was denied
        openai_response(message={"role": "assistant", "content": "Drafted plan for your approval."}, finish="stop"),
        # Turn 3: after /plan approve -> restored to default implementation model, sees notes_write -> completes
        openai_response(message={"role": "assistant", "content": "Implemented plan cleanly."}, finish="stop"),
        # Turn 4: after execution run completed -> approved handoff consumed cleanly!
        openai_response(message={"role": "assistant", "content": "Follow-up turn."}, finish="stop"),
    ]
    with loopback_server(replies) as server:
        core = _core(tmp_path, server, roles={"plan": "openai/gpt-5.4", "slow": "openai/gpt-5"})
        session_id = core.create_session().session_id

        # Baseline turn uses default model, sees notes_write, static prefix only.
        assert core.run("hi", session_id=session_id).status == "completed"
        req0 = server.requests[0]
        assert req0["model"] == "gpt-4o"
        assert "notes_write" in _tool_names(req0)
        static_system_msgs = [m for m in req0["messages"] if isinstance(m, dict) and m.get("role") == "system"]  # type: ignore[union-attr]
        assert any("STATIC_WORKSPACE_PREFIX" in str(m.get("content", "")) for m in static_system_msgs)
        assert PLAN_MODE_INSTRUCTION not in _text(req0)

        # Enter /plan with focus: routes to [model.roles].plan & sets PLAN statusline view.
        entered = _invoke(core, session_id, "plan", {"focus": "Clean plan UX"})
        assert entered.status == "ok" and entered.data is not None
        assert entered.data["model"] == "openai/gpt-5.4"
        assert core.overlay_active(session_id, "plan") is True
        assert core.session_read_only(session_id) is True

        views = core.plugin_views(session_id).views
        status_view = next(v for v in views if v.owner == "plan" and v.name == "status")
        assert status_view.live is True and status_view.placement == "statusline"
        assert status_view.data["label"] == "PLAN" and status_view.data["value"] == "openai/gpt-5.4"

        # Statusline renders "PLAN: openai/gpt-5.4" even on classic style without hardcoding plan plugin.
        class _StubClient(StubClient):
            capabilities = ClientCapabilities(frozenset({ClientCapability.EMBEDDED}))

        row = render_statusline_row(
            StatuslineSnapshot(
                chrome=resolve_chrome(),
                upgrade=None,
                client=_StubClient(),
                session_id=session_id,
                show_session=False,
                catalog_revision="rev-1",
                latest_input_tokens=None,
                cumulative_input_tokens=0,
                cumulative_output_tokens=0,
                run_active=False,
                gate_open=False,
                shell_input=False,
                live_views=views,
            ),
            width=120,
            styles=Styles(),
        )
        assert "PLAN: openai/gpt-5.4" in row

        # Run turn in plan mode: uses gpt-5.4, hides notes_write, exposes write/edit for local:// only, preserves static prefix!
        plan_run = core.run("plan it", session_id=session_id)
        assert plan_run.status == "completed"
        req1 = server.requests[1]
        assert req1["model"] == "gpt-5.4"
        assert "notes_write" not in _tool_names(req1)
        assert {"write", "edit", "read"}.issubset(set(_tool_names(req1)))
        assert [m for m in req1["messages"] if isinstance(m, dict) and m.get("role") == "system"][: len(static_system_msgs)] == static_system_msgs  # type: ignore[union-attr]
        assert PLAN_MODE_INSTRUCTION in _text(req1)
        assert "Clean plan UX" in _text(req1)
        assert not (tmp_path / "workspace" / "forbidden.txt").exists()

        # Verify workspace write failed cleanly while local://plan.md was updated.
        events = core.store.events(session_id)
        assert any("call-deny-ws" in str(ev.payload) and "local://" in str(ev.payload) for ev in events)
        assert "read-only overlay allows local:// targets only" in _text(server.requests[3])

        # Fork/rewind isolation: fork copies local://plans/01-clean-plan-ux.md and edits in fork leave original intact.
        tip_seq = events[-1].sequence
        forked_id = core.rewind_session(session_id, through_sequence=tip_seq).session.session_id
        local_root = tmp_path / "state" / "local"
        forked_plan = local_root / forked_id / "plans" / "01-clean-plan-ux.md"
        assert "Hand off approved steps" in forked_plan.read_text(encoding="utf-8")
        forked_plan.write_text("# Forked Only\n", encoding="utf-8")
        assert "Hand off approved steps" in (local_root / session_id / "plans" / "01-clean-plan-ux.md").read_text(encoding="utf-8")

        # Restart Core cleanly: overlay + local://plans/01-clean-plan-ux.md draft survive restart!
        core.close()
        discard_core(core)
        reopened = _core(
            tmp_path,
            server,
            state_dir=tmp_path / "state",
            roles={"plan": "openai/gpt-5.4", "slow": "openai/gpt-5"},
        )
        review = _invoke(reopened, session_id, "plan", {})
        assert review.status == "ok" and review.presentation is not None
        assert "Hand off approved steps" in str(review.output)

        # Approve plan: clears overlay (restores default model gpt-4o) and injects [Approved Implementation Plan].
        approved = _invoke(reopened, session_id, "plan.approve", {"note": "Ship it"})
        assert approved.status == "ok" and approved.data is not None
        assert approved.data["approved"] is True
        assert reopened.overlay_active(session_id, "plan") is False
        assert reopened.session_read_only(session_id) is False

        assert reopened.run("execute plan", session_id=session_id).status == "completed"
        req_exec = server.requests[-1]
        assert req_exec["model"] == "gpt-4o"
        assert "notes_write" in _tool_names(req_exec)
        assert [m for m in req_exec["messages"] if isinstance(m, dict) and m.get("role") == "system"][: len(static_system_msgs)] == static_system_msgs  # type: ignore[union-attr]
        assert f"[Approved Implementation Plan ({plan_uri_1})" in _text(req_exec)
        assert "Wire role model overlay" in _text(req_exec)
        assert "Ship it" in _text(req_exec)

        # Next run after completed execution no longer injects the consumed handoff.
        assert reopened.run("next task", session_id=session_id).status == "completed"
        req_next = server.requests[-1]
        assert "[Approved Implementation Plan" not in _text(req_next)

        # Starting a second /plan in the same session allocates 02-*.md while preserving 01-clean-plan-ux.md!
        entered_2 = _invoke(reopened, session_id, "plan", {"focus": "Second task"})
        assert entered_2.status == "ok" and entered_2.data is not None
        assert entered_2.data["plan_uri"] == "local://plans/02-second-task.md"
        assert (local_root / session_id / "plans" / "01-clean-plan-ux.md").is_file()
        listed = _invoke(reopened, session_id, "plan.list", {})
        assert listed.status == "ok" and listed.data is not None
        assert [item["uri"] for item in listed.data["plans"]] == [plan_uri_1]
        switched = _invoke(reopened, session_id, "plan.use", {"target": "01"})
        assert switched.status == "ok" and switched.data is not None
        assert switched.data["plan_uri"] == plan_uri_1


def test_plan_off_never_lifts_frozen_read_only_and_clears_handoff(tmp_path: Path) -> None:
    replies = [
        openai_response(message={"role": "assistant", "content": "read-only turn"}, finish="stop"),
    ]
    with loopback_server(replies) as server:
        core = _core(tmp_path, server, read_only=True)
        session_id = core.create_session().session_id
        assert _invoke(core, session_id, "plan", {"focus": "investigate"}).status == "ok"
        off = _invoke(core, session_id, "plan.off", {})
        assert off.status == "ok"
        assert off.data == {"active": False, "changed": True, "read_only": True}
        assert "still read-only for another reason" in str(off.output)
        assert core.overlay_active(session_id, "plan") is False
        assert core.session_read_only(session_id) is True
        assert core.run("still frozen", session_id=session_id).status == "completed"
        assert "notes_write" not in _tool_names(server.requests[0])


def test_plan_malformed_persisted_state_is_refused_on_open_or_reload(tmp_path: Path) -> None:
    with loopback_server([]) as server:
        core = _core(tmp_path, server)
        session_id = core.create_session().session_id
        revision_id = core.revision_id
        core.close()
        discard_core(core)

        with sqlite3.connect(tmp_path / "state" / "voidcode.db") as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO plugin_state
                    (scope, scope_key, owner, version, schema_version, revision_id, payload_json, updated_at)
                VALUES ('session', ?, 'plan', 1, 1, ?, ?, 0)
                """,
                (session_id, revision_id, json.dumps({"schema_version": 99, "active": "not-a-boolean"})),
            )

        with pytest.raises(ValueError, match="declared state schema"):
            _core(tmp_path, server, state_dir=tmp_path / "state")


def test_concurrent_plan_enter_and_off_keep_overlay_status_and_enforcement_in_sync(tmp_path: Path) -> None:
    with loopback_server([]) as server:
        core = _core(tmp_path, server)
        session_id = core.create_session().session_id
        barrier = threading.Barrier(2)
        failures: list[str] = []

        def worker(name: str) -> None:
            try:
                barrier.wait(timeout=5)
                for _ in range(20):
                    try:
                        result = _invoke(core, session_id, name, {})
                    except SequenceConflict, StateVersionConflict:
                        continue
                    err = str(result.error or "")
                    if result.status != "ok" and not any(tok in err for tok in ("SequenceConflict", "StateVersionConflict", "state CAS conflict")):
                        failures.append(f"{name}: {result.error}")
            except Exception as exc:  # pragma: no cover
                failures.append(f"{name}: {type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=worker, args=(name,)) for name in ("plan", "plan.off")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert not any(thread.is_alive() for thread in threads)
        assert failures == []

        active = core.overlay_active(session_id, "plan")
        assert core.session_read_only(session_id) is active
        assert (core.store.session_overlays(session_id) == ("read-only",)) is active
        status_view = next(v for v in core.plugin_views(session_id).views if v.owner == "plan" and v.name == "status")
        assert status_view.live is active
        contributions = core.plugin_runtime.contribute_context(session_id)
        assert (any(PLAN_MODE_INSTRUCTION in str(item.get("content", "")) for item in contributions)) is active


def test_disabling_plan_revokes_only_its_overlay_and_runs_prepare_deactivate(tmp_path: Path) -> None:
    with loopback_server([]) as server:
        core = _core(tmp_path, server)
        session_id = core.create_session().session_id
        assert _invoke(core, session_id, "plan", {"focus": "clean me"}).status == "ok"
        assert core.overlay_active(session_id, "plan") is True
        core.store.set_session_overlay(session_id, "other-owner")

        config_path = tmp_path / "workspace" / "voidcode.toml"
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
        config["plugins"]["plan"]["enabled"] = False
        config_path.write_text(dumps_toml(config), encoding="utf-8")

        switched = _invoke(core, session_id, "reload", {})
        assert switched.status == "ok", switched.error
        assert core.overlay_active(session_id, "plan") is False
        assert core.overlay_active(session_id, "other-owner") is True
        assert core.session_read_only(session_id) is True
        assert "plan" not in {command.name.split(".")[0] for command in core.command_catalog().commands}
        state_row = core.store.plugin_state("plan", "session", session_id)
        assert state_row is None or state_row[0] in (None, {})
        core.store.clear_session_overlay(session_id, "other-owner")
        assert core.session_read_only(session_id) is False
