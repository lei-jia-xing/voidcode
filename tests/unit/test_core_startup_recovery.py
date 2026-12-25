"""Regression tests for startup orphan recovery, PROVIDER_INTERRUPTED metadata, and compaction overflow fallback."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.fake_services import FakeServices
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.events import EventType
from voidcode.core.storage.recovery import recover_running_sessions
from voidcode.core.storage.store import (
    DATABASE_FILENAME,
    CheckpointKind,
    EventDraft,
    SessionStatus,
    SqliteStore,
)
from voidcode.plugins.compaction import compaction_plugin
from voidcode.plugins.compaction.compaction_plugin import CompactionConfig, ProjectionOutcome, compaction_overflow_handler
from voidcode.sdk.hooks import ContextOverflowContext
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import ProviderMessage
from voidcode.sdk.transcript import ContextRecord, TranscriptEntry


def _write_loopback_config(workspace: Path, port: int) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": "endpoint/exact-model"},
                "policy": {"approval_mode": "yolo"},
                "providers": {"endpoint": {"api_key": "k", "base_url": f"http://127.0.0.1:{port}/v1"}},
                "plugins": {"files": {"enabled": False}, "compaction": {"enabled": False}},
            }
        ),
        encoding="utf-8",
    )


def _write_plugin_config(workspace: Path, *, provider_name: str, model_name: str, plugin_id: str, plugin_path: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": f"{provider_name}/{model_name}"},
                "policy": {"approval_mode": "yolo"},
                "providers": {provider_name: {"api_key": "k", "base_url": "http://127.0.0.1:1"}},
                "plugins": {
                    plugin_id: {"enabled": True, "path": str(plugin_path)},
                    "files": {"enabled": False},
                    "compaction": {"enabled": False},
                },
            }
        ),
        encoding="utf-8",
    )


def test_core_startup_recovers_orphaned_running_sessions_and_preserves_waiting(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    state_dir = tmp_path / "state"
    replies = [
        openai_response(message={"role": "assistant", "content": "resumed ok"}, finish="stop"),
        openai_response(message={"role": "assistant", "content": "fresh turn ok"}, finish="stop"),
    ]
    with loopback_server(replies) as server:
        _write_loopback_config(workspace, server.server_port)
        with open_core(workspace, state_dir=state_dir) as core:
            rev_id = core.revision_id
            ws = str(core.workspace)
            core.create_session("orphan-midturn")
            core.create_session("orphan-terminal")
            core.create_session("waiting-approval")
            core.create_session("other-rev")

            core.store.commit(
                "orphan-midturn",
                expected_sequence=0,
                expected_run_id=None,
                run_id="run-midturn",
                revision_id=rev_id,
                events=(
                    EventDraft(EventType.USER_MESSAGE, "client", "user", {"content": "crash mid turn", "trigger": "user", "eligible_owners": []}),
                    EventDraft(
                        EventType.PROVIDER_INTENT,
                        "core",
                        "core",
                        {
                            "dispatch_id": "d-1",
                            "provider": "endpoint",
                            "model": "exact-model",
                            "logical_turn": "turn-mid",
                            "request_window": {"message_characters": 14, "tool_schema_characters": 0},
                            "eligible_owners": [],
                        },
                    ),
                ),
                status=SessionStatus.RUNNING,
                checkpoint_kind=CheckpointKind.READY,
                checkpoint_payload={"root_id": "root-mid", "initial_root_budget": None, "logical_turn": "turn-mid"},
            )
            core.store.commit(
                "orphan-terminal",
                expected_sequence=0,
                expected_run_id=None,
                run_id="run-term",
                revision_id=rev_id,
                events=(
                    EventDraft(EventType.USER_MESSAGE, "client", "user", {"content": "already finished", "trigger": "user", "eligible_owners": []}),
                    EventDraft(EventType.RUN_COMPLETED, "core", "core", {"logical_turn": "turn-term", "eligible_owners": []}),
                ),
                status=SessionStatus.RUNNING,
                checkpoint_kind=CheckpointKind.READY,
                checkpoint_payload={"root_id": "root-term", "logical_turn": "turn-term"},
            )
            core.store.commit(
                "waiting-approval",
                expected_sequence=0,
                expected_run_id=None,
                run_id="run-wait",
                revision_id=rev_id,
                events=(
                    EventDraft(EventType.USER_MESSAGE, "client", "user", {"content": "needs approval", "trigger": "user", "eligible_owners": []}),
                ),
                status=SessionStatus.WAITING,
                checkpoint_kind=CheckpointKind.APPROVAL_WAIT,
                checkpoint_payload={"root_id": "root-wait", "logical_turn": "turn-wait", "approval_sequence": 1},
            )
            other_rev = core.store.put_revision({"plugins": []})
            core.store.commit(
                "other-rev",
                expected_sequence=0,
                expected_run_id=None,
                run_id="run-other-rev",
                revision_id=rev_id,
                events=(EventDraft(EventType.USER_MESSAGE, "client", "user", {"content": "foreign rev", "trigger": "user", "eligible_owners": []}),),
                status=SessionStatus.RUNNING,
                checkpoint_kind=CheckpointKind.READY,
                checkpoint_payload={"root_id": "root-other", "logical_turn": "turn-other"},
            )
            core.store._connection.execute(
                "UPDATE sessions SET active_revision_id = ? WHERE session_id = 'other-rev'",
                (other_rev,),
            )
            core.store._connection.execute(
                "UPDATE checkpoints SET revision_id = ? WHERE session_id = 'other-rev'",
                (other_rev,),
            )
            assert core.store.session("other-rev").workspace == ws

        # Reopen cleanly on the same revision (no `state adopt`).
        with open_core(workspace, state_dir=state_dir) as core:
            mid = core.store.session("orphan-midturn")
            assert mid.status is SessionStatus.INTERRUPTED
            mid_cp = core.store.checkpoint("orphan-midturn")
            assert mid_cp is not None and mid_cp.kind is CheckpointKind.INTERRUPTED
            mid_events = core.store.events("orphan-midturn")
            interrupted = next(ev for ev in mid_events if ev.event_type == EventType.RUN_INTERRUPTED)
            assert interrupted.payload["stop_cause"] == "shutdown"
            assert any(ev.event_type == EventType.PROVIDER_INTERRUPTED for ev in mid_events)

            # Mid-turn crash never silently queues a follow-up behind a dead run.
            with pytest.raises(ValueError, match="unfinished session requires explicit resume"):
                core.run("should not queue", session_id="orphan-midturn")
            assert core.store.pending_continuations("orphan-midturn") == ()
            resumed = core.resume("orphan-midturn")
            assert resumed.status == "completed", resumed.error
            assert resumed.output == "resumed ok"

            # Crash after RUN_COMPLETED settles to TERMINAL so a fresh run executes immediately.
            term = core.store.session("orphan-terminal")
            assert term.status is SessionStatus.COMPLETED
            term_cp = core.store.checkpoint("orphan-terminal")
            assert term_cp is not None and term_cp.kind is CheckpointKind.TERMINAL
            fresh = core.run("next turn", session_id="orphan-terminal")
            assert fresh.status == "completed", fresh.error
            assert fresh.output == "fresh turn ok"

            # Parked approval wait checkpoint is untouched.
            waiting = core.store.session("waiting-approval")
            assert waiting.status is SessionStatus.WAITING
            waiting_cp = core.store.checkpoint("waiting-approval")
            assert waiting_cp is not None and waiting_cp.kind is CheckpointKind.APPROVAL_WAIT
            assert not any(ev.event_type == EventType.RUN_INTERRUPTED for ev in core.store.events("waiting-approval"))

            # Session belonging to another revision is not mutated by startup recovery.
            assert core.store.session("other-rev").status is SessionStatus.RUNNING

        with SqliteStore(state_dir / DATABASE_FILENAME, create=False) as store:
            other_ws = str(tmp_path / "other-ws")
            assert recover_running_sessions(store, workspace=other_ws, revision_id=rev_id, fact_observers={}) == ()
            assert store.session("other-rev").status is SessionStatus.RUNNING


def test_provider_interrupted_event_preserves_structured_error_metadata(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "ext" / "err_provider"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "__init__.py").write_text(
        """from voidcode.sdk import Plugin, ProviderExecutionError, ProviderTurnRequest, ProviderTurnResult

NEXT_ERROR: ProviderExecutionError | None = None


class _ErrProvider:
    configuration_mode = "workspace"
    name = "errprov"

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        del request
        assert NEXT_ERROR is not None
        raise NEXT_ERROR


def create_plugin(config=None) -> Plugin:
    del config
    return Plugin(providers=(_ErrProvider(),))
""",
        encoding="utf-8",
    )
    ws = tmp_path / "ws"
    _write_plugin_config(ws, provider_name="errprov", model_name="m1", plugin_id="err_provider", plugin_path=plugin_dir)

    from voidcode.sdk.provider import ProviderExecutionError

    with open_core(ws, state_dir=tmp_path / "state") as core:
        prov, _owner = core.plugin_runtime._providers["errprov"]
        mod = sys.modules[type(prov).__module__]

        mod.NEXT_ERROR = ProviderExecutionError(
            kind="rate_limit",
            provider_name="errprov",
            model_name="m1",
            message="too many requests",
            retryable=True,
            details={"status_code": 429},
        )
        s1 = core.create_session("s-429").session_id
        r1 = core.run("fail 429", session_id=s1)
        assert r1.status == "failed"
        ev1 = next(ev for ev in core.store.events(s1) if ev.event_type == EventType.PROVIDER_INTERRUPTED)
        assert ev1.payload["error_kind"] == "rate_limit"
        assert ev1.payload["status_code"] == 429
        assert ev1.payload["retryable"] is True

        mod.NEXT_ERROR = ProviderExecutionError(
            kind="transient_failure",
            provider_name="errprov",
            model_name="m1",
            message="service unavailable",
            retryable=False,
            details={"status": 503},
        )
        s2 = core.create_session("s-503").session_id
        r2 = core.run("fail 503", session_id=s2)
        assert r2.status == "failed"
        ev2 = next(ev for ev in core.store.events(s2) if ev.event_type == EventType.PROVIDER_INTERRUPTED)
        assert ev2.payload["error_kind"] == "transient_failure"
        assert ev2.payload["status_code"] == 503
        assert ev2.payload["retryable"] is False

        mod.NEXT_ERROR = ProviderExecutionError(
            kind="provider_error",
            provider_name="errprov",
            model_name="m1",
            message="unknown error",
            retryable=None,
            details=None,
        )
        s3 = core.create_session("s-unknown").session_id
        r3 = core.run("fail unknown", session_id=s3)
        assert r3.status == "failed"
        ev3 = next(ev for ev in core.store.events(s3) if ev.event_type == EventType.PROVIDER_INTERRUPTED)
        assert ev3.payload["error_kind"] == "provider_error"
        assert "status_code" not in ev3.payload
        assert "retryable" not in ev3.payload


def _overflow_context(tmp_path: Path) -> tuple[ContextOverflowContext, ToolContext, FakeServices, tuple[ContextRecord, ...]]:
    overflow = ContextOverflowContext(provider="mock", model="small", error="context exceeded", attempt=1)
    context = ToolContext(
        workspace=tmp_path,
        session_id="sess-ovf",
        run_id="run-ovf",
        invocation_id="inv-ovf",
        revision_id="rev-ovf",
        actor="plugin",
    )
    services = FakeServices(owner="compaction", session_id="sess-ovf")
    records = (
        ContextRecord(
            1,
            2_000,
            True,
            TranscriptEntry(1, "run-ovf", "rev-ovf", "client", ProviderMessage("user", "hello " * 100)),
        ),
    )
    return overflow, context, services, records


def test_compaction_overflow_handler_retries_keep_recent_zero_after_value_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    overflow, context, services, records = _overflow_context(tmp_path)
    attempts: list[int | None] = []
    updated: list[str] = []

    def _fake_apply(services_arg, **kwargs) -> ProjectionOutcome:
        del services_arg
        keep_recent = kwargs["keep_recent_tokens_override"]
        attempts.append(keep_recent)
        if keep_recent != 0:
            raise ValueError("the model summary was blank")
        return ProjectionOutcome(
            status="projected",
            reason="overflow",
            covered_from_sequence=1,
            covered_to_sequence=1,
            covered_bytes=2_000,
            dropped_bytes=1_500,
            covered_events=1,
            summary_kind="model",
        )

    monkeypatch.setattr(compaction_plugin, "_read_window", lambda _services: (records, True))
    monkeypatch.setattr(compaction_plugin, "apply_projection", _fake_apply)

    recovered = compaction_overflow_handler(
        overflow,
        context,
        services,
        config=CompactionConfig(enabled=True, keep_recent_tokens=8_000),
        on_update=updated.append,
    )
    assert recovered is True
    assert attempts == [2_000, 0]
    assert updated == ["sess-ovf"]


def test_compaction_overflow_handler_propagates_value_error_when_fallbacks_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    overflow, context, services, records = _overflow_context(tmp_path)
    attempts: list[int | None] = []
    updated: list[str] = []

    def _all_fail(services_arg, **kwargs) -> ProjectionOutcome:
        del services_arg
        keep_recent = kwargs["keep_recent_tokens_override"]
        attempts.append(keep_recent)
        raise ValueError(f"failed at keep_recent={keep_recent}")

    monkeypatch.setattr(compaction_plugin, "_read_window", lambda _services: (records, True))
    monkeypatch.setattr(compaction_plugin, "apply_projection", _all_fail)

    with pytest.raises(ValueError, match="failed at keep_recent=0"):
        compaction_overflow_handler(
            overflow,
            context,
            services,
            config=CompactionConfig(enabled=True, keep_recent_tokens=8_000),
            on_update=updated.append,
        )
    assert attempts == [2_000, 0]
    assert updated == []

    attempts.clear()

    def _fail_then_noop(services_arg, **kwargs) -> ProjectionOutcome:
        del services_arg
        keep_recent = kwargs["keep_recent_tokens_override"]
        attempts.append(keep_recent)
        if keep_recent != 0:
            raise ValueError("emergency tail summary did not shrink")
        return ProjectionOutcome(status="noop", reason="nothing_new_to_cover")

    monkeypatch.setattr(compaction_plugin, "apply_projection", _fail_then_noop)

    with pytest.raises(ValueError, match="emergency tail summary did not shrink"):
        compaction_overflow_handler(
            overflow,
            context,
            services,
            config=CompactionConfig(enabled=True, keep_recent_tokens=8_000),
            on_update=updated.append,
        )
    assert attempts == [2_000, 0]
    assert updated == []
