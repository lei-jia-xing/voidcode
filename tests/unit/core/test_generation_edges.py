"""Restart edges of an opaque generation: frozen fact owners and state compatibility."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import adopt_generation, bundled_sources, open_core
from voidcode.config import dumps_toml
from voidcode.core.execution import _Cursor, _Execution
from voidcode.core.fact_delivery import FactDeliveryContractError
from voidcode.core.storage.store import CheckpointKind, EventDraft, SessionStatus, StagedStateUpdate, StoreConflict
from voidcode.private_snapshots import FilePrivateSnapshotStore

OBSERVER = """
from __future__ import annotations

from collections.abc import Mapping
from voidcode.sdk.plugin import Plugin


def create_plugin(config: Mapping[str, object]) -> Plugin:
    return Plugin(observer=lambda fact, context, services: None, observed_facts={facts!r})
"""

STATER = """
from __future__ import annotations

import json
from collections.abc import Mapping

from voidcode.sdk.commands import CommandDefinition, CommandInvocation, CommandResult
from voidcode.sdk.plugin import Plugin, StateSchema
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import ToolEffect


class Touch:
    definition = CommandDefinition(
        name="statep.touch",
        description="Store one state version",
        argument_schema={{"type": "object", "properties": {{}}, "additionalProperties": False}},
        effects=(ToolEffect.SESSION,),
    )

    def invoke(self, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        state, version = services.get_state("session")
        payload = dict(state or {{}})
        payload["count"] = int(payload.get("count", 0)) + 1
        services.replace_state(payload, expected_version=version, scope="session")
        return CommandResult(status="ok", output=json.dumps(payload))


def create_plugin(config: Mapping[str, object]) -> Plugin:
    return Plugin(commands=(Touch(),), state=StateSchema(version={version}))
"""


def _write(root: Path, body: str) -> Path:
    import importlib
    import shutil

    root.mkdir(parents=True, exist_ok=True)
    pycache = root / "__pycache__"
    if pycache.exists():
        shutil.rmtree(pycache)
    (root / "__init__.py").write_text(body, encoding="utf-8")
    importlib.invalidate_caches()
    return root


def _config(workspace: Path, plugins: dict[str, object]) -> None:
    disabled = {plugin_id: {"enabled": False} for plugin_id in bundled_sources()}
    (workspace / "voidcode.toml").write_text(dumps_toml({"schema_version": 1, "plugins": {**disabled, **plugins}}), encoding="utf-8")


def test_fact_owners_are_frozen_on_the_event_across_restart_with_changed_source(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _write(workspace / "observer_plugin", OBSERVER.format(facts=("run_finished",)))
    replies = [
        openai_response(message={"role": "assistant", "content": "one"}, finish="stop"),
        openai_response(message={"role": "assistant", "content": "two"}, finish="stop"),
    ]
    server = OpenAILoopbackServer(replies)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "endpoint/exact-model"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"endpoint": {"api_key": "k", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": {
                        **{plugin_id: {"enabled": False} for plugin_id in bundled_sources()},
                        "providers": {"enabled": True},
                        "observer": {"path": "observer_plugin"},
                    },
                }
            ),
            encoding="utf-8",
        )
        core = open_core(workspace, state_dir=tmp_path / "state")
        core.create_session("s")
        assert core.run("one", session_id="s").status == "completed"
        old = next(event for event in core.events_after("s") if event.event_type == "core.run_completed")
        assert old.payload["eligible_owners"] == ("observer",)
        revision = core.revision_id
        core.close()

        # The source now subscribes to a different fact, under the same restored generation.
        _write(source, OBSERVER.format(facts=("usage",)))
        core = open_core(workspace, state_dir=tmp_path / "state")
        assert core.revision_id == revision
        assert core.fact_delivery.eligible_observers(old) == ("observer",)
        assert core.run("two", session_id="s").status == "completed"
        events = core.events_after("s")
        new_run = [event for event in events if event.event_type == "core.run_completed"][-1]
        new_usage = [event for event in events if event.event_type == "core.model_turn"][-1]
        assert new_run.payload["eligible_owners"] == ()
        assert new_usage.payload["eligible_owners"] == ("observer",)
        core.close()

        # A second restart still reads the frozen owners, never the current source.
        core = open_core(workspace, state_dir=tmp_path / "state")
        assert core.fact_delivery.eligible_observers(old) == ("observer",)
        assert core.fact_delivery.eligible_observers(new_usage) == ("observer",)
        core.close()
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


@pytest.mark.parametrize("owners", [None, ["observer", "observer"], [""], [1]])
def test_observer_settlement_rejects_invalid_frozen_owners(tmp_path: Path, owners: object) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _config(workspace, {})
    with open_core(workspace, state_dir=tmp_path / "state") as core:
        core.create_session("s")
        core.store.commit_staged(
            "s",
            run_id="run",
            revision_id=core.revision_id,
            events=(EventDraft("core.run_completed", "core", "core", {"eligible_owners": owners}),),
            status=SessionStatus.COMPLETED,
        )
        with pytest.raises(ValueError, match="eligible_owners"):
            core.fact_delivery.settlement_candidates("s")
        assert not core.store.observer_receipts_for_session("s")


def test_observer_delivery_requires_captured_root_authorization(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _config(workspace, {})
    with open_core(workspace, state_dir=tmp_path / "state") as core:
        parent = core.create_session("parent")
        core.store.create_child_session(
            "child",
            str(core.workspace),
            core.revision_id,
            parent_session_id=parent.session_id,
            root_session_id=parent.session_id,
            depth=1,
            birth={"root_id": "root-without-budget"},
        )
        child = core.session("child")
        child_execution = _Execution(child, _Cursor(), list(core.store.events("child")), "child-run")
        with pytest.raises(FactDeliveryContractError, match="has no captured root authorization") as missing_birth:
            core.fact_delivery._observer_root_authorization(child_execution)
        assert missing_birth.value.session_id == "child"

        root = core.create_session("root")
        root_execution = _Execution(root, _Cursor(), [], "root-run")
        with pytest.raises(FactDeliveryContractError, match="has no captured root action identity") as missing_root:
            core.fact_delivery._observer_root_authorization(root_execution)
        assert missing_root.value.session_id == "root"


def test_plain_restart_and_adoption_refuse_schema_mismatch(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = tmp_path / "state"
    source = _write(workspace / "statep", STATER.format(version=1))
    _config(workspace, {"statep": {"path": "statep"}})

    core = open_core(workspace, state_dir=state)
    core.create_session("s")
    assert core.invoke_command("s", "statep.touch", {}, expected_revision=core.revision_id).status == "ok"
    core.close()

    _write(source, STATER.format(version=2))
    try:
        open_core(workspace, state_dir=state)
    except ValueError as exc:
        assert "state schema mismatch" in str(exc)
    else:  # pragma: no cover - the guard is the subject
        raise AssertionError("plain restart reinterpreted stored state under a newer schema")

    with pytest.raises(ValueError, match="state schema mismatch"):
        adopt_generation(workspace=workspace, state_dir=state, session_id="s")

    _write(source, STATER.format(version=1))
    core = open_core(workspace, state_dir=state)
    assert core.invoke_command("s", "statep.touch", {}, expected_revision=core.revision_id).status == "ok"
    with pytest.raises(RuntimeError, match="another process owns this workspace"):
        adopt_generation(workspace=workspace, state_dir=state, session_id="s")
    core.close()


CONFIRMER = """
from __future__ import annotations

from collections.abc import Mapping
from uuid import uuid4

from voidcode.sdk.commands import CommandDefinition, CommandInvocation, CommandResult, ConfirmationRequest
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import ToolEffect


class Mutate:
    definition = CommandDefinition(
        name="mutate.confirm",
        description="Mutate only after an explicit confirmation",
        argument_schema={"type": "object", "properties": {}, "additionalProperties": False},
        effects=(ToolEffect.WRITE,),
    )

    def invoke(self, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        state, version = services.get_state("session")
        if invocation.context.actor != "user":
            request_id = uuid4().hex
            return CommandResult(
                status="pending_confirmation",
                confirmation=ConfirmationRequest(
                    request_id=request_id,
                    owner="confirmer",
                    command_name=self.definition.name,
                    arguments={},
                    ui_type="confirmation",
                    ui_data={"request_id": request_id, "message": "mutate?", "actions": ["allow", "deny"]},
                    expected_state_version=version,
                ),
            )
        services.replace_state({"done": True}, expected_version=version, scope="session")
        return CommandResult(status="ok", output="mutated")


def create_plugin(config: Mapping[str, object]) -> Plugin:
    return Plugin(commands=(Mutate(),))
"""


def test_confirmation_is_provenance_not_a_read_only_exemption(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write(workspace / "confirmer", CONFIRMER)
    (workspace / "voidcode.toml").write_text(dumps_toml({"schema_version": 1, "plugins": {"confirmer": {"path": "confirmer"}}}), encoding="utf-8")
    core = open_core(workspace, state_dir=tmp_path / "state")
    try:
        core.create_session("s")
        pending = core.invoke_command("s", "mutate.confirm", {}, expected_revision=core.revision_id)
        assert pending.status == "pending_confirmation" and pending.confirmation is not None
        # A repeated ordinary call still asks: nothing was applied before the decision.
        again = core.invoke_command("s", "mutate.confirm", {}, expected_revision=core.revision_id)
        assert again.status == "pending_confirmation" and again.confirmation is not None
        assert core.invoke_command("s", "plan", {}, expected_revision=core.revision_id).status == "ok"
        denied = core.confirm_action("s", pending.confirmation.request_id, "allow", expected_revision=core.revision_id)
        assert denied.status == "error" and "read-only policy" in (denied.error or "")
        rows = {row.owner: row for row in core.store.plugin_state_rows("session", "s")}
        assert "done" not in (rows["confirmer"].payload if "confirmer" in rows else {})
        assert core.invoke_command("s", "plan.off", {}, expected_revision=core.revision_id).status == "ok"

        # Goal keeps its own confirmation phase: replacing an unfinished goal needs the user.
        assert core.invoke_command("s", "goal.set", {"objective": "first"}, expected_revision=core.revision_id).status == "ok"
        replace = core.invoke_command("s", "goal.set", {"objective": "second"}, expected_revision=core.revision_id)
        assert replace.status == "pending_confirmation" and replace.confirmation is not None
        assert core.confirm_action("s", replace.confirmation.request_id, "allow", expected_revision=core.revision_id).status == "ok"
        goal_rows = {row.owner: row for row in core.store.plugin_state_rows("session", "s")}
        assert goal_rows["goal"].payload.get("objective") == "second"
    finally:
        core.close()


def test_pending_confirmation_blocks_quiescent_adoption_until_resolved(tmp_path: Path) -> None:
    """A pending command confirmation blocks generation adoption until it is decided."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write(workspace / "confirmer", CONFIRMER)
    (workspace / "voidcode.toml").write_text(dumps_toml({"schema_version": 1, "plugins": {"confirmer": {"path": "confirmer"}}}), encoding="utf-8")
    core = open_core(workspace, state_dir=tmp_path / "state")
    try:
        core.create_session("s")
        pending = core.invoke_command("s", "mutate.confirm", {}, expected_revision=core.revision_id)
        assert pending.status == "pending_confirmation" and pending.confirmation is not None
        request_id = pending.confirmation.request_id
    finally:
        core.close()

    with pytest.raises(StoreConflict):
        adopt_generation(workspace=workspace, state_dir=tmp_path / "state", session_id="s")

    core = open_core(workspace, state_dir=tmp_path / "state")
    try:
        denied = core.confirm_action("s", request_id, "deny", expected_revision=core.revision_id)
        assert denied.status == "ok", denied.as_payload()
    finally:
        core.close()

    report = adopt_generation(workspace=workspace, state_dir=tmp_path / "state", session_id="s")
    assert report["to_revision_id"] != report["from_revision_id"]


def test_adoption_verifies_the_recorded_private_config_before_loading(tmp_path: Path) -> None:
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    _config(workspace, {})
    with open_core(workspace, state_dir=state) as core:
        revision = core.revision_id
    snapshot = FilePrivateSnapshotStore(state).path(revision)
    snapshot.write_text('{"changed": true}', encoding="utf-8")
    with pytest.raises(ValueError, match="private configuration snapshot does not match"):
        adopt_generation(workspace=workspace, state_dir=state, session_id=None)


def test_reload_carries_resumable_sessions_and_state_only_in_its_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _config(workspace, {})
    with open_core(workspace, state_dir=tmp_path / "state") as core:
        store, revision = core.store, core.revision_id
        core.create_session("acting")
        other = str(tmp_path / "other")
        store.record_workspace_revision(other, revision)
        for sid, scope, kind in (
            ("archived", str(workspace), CheckpointKind.INTERRUPTED),
            ("done", str(workspace), CheckpointKind.TERMINAL),
            ("foreign", other, CheckpointKind.INTERRUPTED),
        ):
            store.create_session(sid, scope, revision)
            store.commit_staged(
                sid,
                run_id=f"run-{sid}",
                revision_id=revision,
                events=(EventDraft("plugin.saved", "plugin", "plugin", {}),),
                status=SessionStatus.INTERRUPTED if kind == CheckpointKind.INTERRUPTED else SessionStatus.COMPLETED,
                checkpoint_kind=kind,
                checkpoint_payload={"logical_turn": f"turn-{sid}"},
                staged_state=(
                    StagedStateUpdate("inactive", "session", sid, {"saved": sid}, 0, 1),
                    StagedStateUpdate(sid, "workspace", scope, {}, 0, 1),
                ),
            )
        archived = store.set_session_archived("archived", workspace=str(workspace), archived=True)
        tips = {(row.scope, row.owner, row.scope_key): tip for row, tip in store.workspace_plugin_states(str(workspace))}
        assert tips == {
            ("session", "inactive", "archived"): archived.last_event_sequence,
            ("session", "inactive", "done"): 1,
            ("workspace", "archived", str(workspace)): None,
            ("workspace", "done", str(workspace)): None,
        }
        before = store.checkpoint("archived")
        assert before is not None
        result = core.invoke_command("acting", "reload", {}, expected_revision=revision)
        assert result.status == "ok", result.error
        assert core.revision_id != revision
        after = store.checkpoint("archived")
        assert after is not None and after.revision_id == core.revision_id
        assert after.payload == before.payload and after.run_id == before.run_id
        assert after.kind == before.kind and after.last_event_sequence == before.last_event_sequence
        for sid in ("done", "foreign"):
            checkpoint = store.checkpoint(sid)
            assert checkpoint is not None and checkpoint.revision_id == revision
        assert store.session("foreign").active_revision_id == store.workspace_current(other) == revision
        assert store.session("done").active_revision_id == core.revision_id


def test_deactivated_observer_already_delivered_facts_never_block_reload_or_emit_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write(workspace / "observer_plugin", OBSERVER.format(facts=("run_finished", "usage")))
    replies = [openai_response(message={"role": "assistant", "content": "ok"}, finish="stop")]
    server = OpenAILoopbackServer(replies)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()

    def write_cfg(*, include_observer: bool) -> None:
        plugins: dict[str, object] = {
            **{plugin_id: {"enabled": False} for plugin_id in bundled_sources()},
            "providers": {"enabled": True},
        }
        if include_observer:
            plugins["observer"] = {"path": "observer_plugin", "enabled": True}
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "endpoint/exact-model"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"endpoint": {"api_key": "k", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": plugins,
                }
            ),
            encoding="utf-8",
        )

    try:
        write_cfg(include_observer=True)
        with open_core(workspace, state_dir=tmp_path / "state") as core:
            core.create_session("s")
            assert core.run("hello", session_id="s").status == "completed"
            # Disable the observer via reload #1: receipts are already committed.
            write_cfg(include_observer=False)
            first_reload = core.invoke_command("s", "reload", {}, expected_revision=core.revision_id)
            assert first_reload.status == "ok", first_reload.error
            assert [ev for ev in core.events_after("s") if ev.event_type == "core.observer_error"] == []

            # A subsequent reload #2 must NOT reject already-delivered facts of the deactivated observer.
            second_reload = core.invoke_command("s", "reload", {}, expected_revision=core.revision_id)
            assert second_reload.status == "ok", second_reload.error
            assert [ev for ev in core.events_after("s") if ev.event_type == "core.observer_error"] == []

            # Settled replay must not fall back to full store.events scans.
            full_reads: list[str] = []
            orig_events = core.store.events

            def spy_events(session_id: str, *args: object, **kwargs: object):
                full_reads.append(session_id)
                return orig_events(session_id, *args, **kwargs)  # type: ignore[arg-type]

            monkeypatch.setattr(core.store, "events", spy_events)
            core.fact_delivery.replay_pending(require_complete=True)
            assert full_reads == []
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)
