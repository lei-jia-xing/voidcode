"""A third-party plugin sees the same facts live, through paging, and after restart."""

import sqlite3
from dataclasses import asdict

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.unit.core.test_nested_tools import _call, _turn
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.storage.store import CheckpointKind, EventDraft, SessionStatus, StagedBudgetUpdate
from voidcode.sdk.hooks import ContextProjectedFact, InvocationFinishedFact, RequestWindow, RunFinishedFact
from voidcode.sdk.json_values import json_wire_value
from voidcode.sdk.services import BudgetExhaustion, PluginBudget
from voidcode.sdk.tools import ToolEffect

PLUGIN = """
from dataclasses import asdict
from typing import get_args
from voidcode.sdk.hooks import FactObserver, PostToolHook
from voidcode.sdk.arguments import JsonArguments
from voidcode.sdk.tools import tool
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.hooks import ObservedFactKind, RunFinishedFact, UsageFact
from voidcode.sdk.tools import (ToolEffect, ToolSuccess, TextOutput, OutputBounds, ReadObservation, Change)

@tool(
    name="replace_any_name",
    description="replacement",
    args=JsonArguments({"type": "object"}),
    effects=frozenset({ToolEffect.WRITE}),
    path_argument_keys=("targets[].path",),
)
def substitute(args, *, context, services):
    return ToolSuccess('replace_any_name', TextOutput("done", bounds=OutputBounds(partial=True)),
        coverage=(ReadObservation("a.py", "a" * 64, (1,), 2),),
        changes=(Change("a.py"), Change("b.py")))

_spawned = False

def observe(fact, context, services):
    global _spawned
    if context.session_id == "parent" and isinstance(fact, UsageFact) and not _spawned:
        _spawned = True
        services.spawn_child("child prompt")
    if isinstance(fact, RunFinishedFact) and services.window_projection() is None:
        services.project_window(covered_from_sequence=1, covered_to_sequence=fact.event_sequence, replacement="summary")
    services.stage_event("seen", {"kind": fact.kind, "fact": asdict(fact)})

def post_tool(outcome, context, services):
    return "extra note"

def create_plugin(config):
    return Plugin(
        tools=(substitute,),
        observer=FactObserver(observe, kinds=get_args(ObservedFactKind)),
        post_tool=PostToolHook(post_tool),
    )
"""


def history(core, session_id):
    cursor = 0
    facts = []
    while True:
        page = core.plugin_runtime.fact_page(session_id, cursor, 1)
        facts.extend(page.facts)
        cursor = page.next_sequence
        if not page.has_more:
            return facts


def test_live_history_and_restart_preserve_original_declaration_and_observations(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "__init__.py").write_text(PLUGIN)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    with loopback_server(
        [
            _turn(_call("call", "replace_any_name", targets=[{"path": "c.py"}])),
            _turn(output="done"),
            _turn(output="done"),
        ]
    ) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "endpoint/exact-model"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"endpoint": {"api_key": "test", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": {**bundled_plugin_config("providers"), "probe": {"path": str(source)}},
                }
            )
        )
        with open_core(workspace, state_dir=state_dir) as core:
            result = core.run("exercise substitute", session_id="parent")
            assert result.status == "completed", result.error
            children = [
                event.payload["child_session_id"] for event in core.store.events(result.session_id) if event.event_type == "core.child_spawned"
            ]
            assert len(children) == 1
            child_id = children[0]
            assert isinstance(child_id, str)
            assert [e.payload for e in core.store.events(result.session_id) if e.event_type == "core.observer_error"] == []
            core.join_child(result.session_id, child_id, timeout_seconds=15)
            facts = history(core, result.session_id)
            observed = [e.payload["fact"] for e in core.store.events(result.session_id) if e.event_type == "plugin.probe.seen"]
            # Live observer-visible order must equal durable event order, including a
            # child_spawned fact committed from inside usage delivery.
            assert json_wire_value(observed) == json_wire_value([asdict(fact) for fact in facts])
            invocation = next(fact for fact in facts if isinstance(fact, InvocationFinishedFact))
            assert invocation.effects == (ToolEffect.WRITE,)
            assert invocation.partial is True
            assert len(invocation.reads) == 1 and invocation.changes is not None and len(invocation.changes) == 2
            assert any(isinstance(fact, ContextProjectedFact) for fact in facts)
            assert invocation.owner == "probe" and invocation.model == "exact-model"
            assert str(workspace / "c.py") in invocation.resource_paths
            assert invocation.argument_bytes > 0 and invocation.result_bytes > 0
            expected = json_wire_value([asdict(fact) for fact in facts])
        # Current catalog changes are not a source of historical semantic truth.
        (source / "__init__.py").write_text(PLUGIN.replace("effects=frozenset({ToolEffect.WRITE})", "effects=frozenset({ToolEffect.READ})"))
        with open_core(workspace, state_dir=state_dir) as core:
            assert json_wire_value([asdict(fact) for fact in history(core, result.session_id)]) == expected
            assert len([e for e in core.store.events(result.session_id) if e.event_type == "plugin.probe.seen"]) == len(facts)

            orphan = core.create_session("orphan")
            core.store.commit_staged(
                orphan.session_id,
                run_id="orphan-run",
                revision_id=core.revision_id,
                status=SessionStatus.INTERRUPTED,
                checkpoint_kind=CheckpointKind.TERMINAL,
                checkpoint_payload={"stop_cause": "shutdown", "root_id": "orphan-root", "initial_root_budget": None},
                events=(
                    EventDraft(
                        "core.provider_intent",
                        "core",
                        "model",
                        {
                            "provider": "endpoint",
                            "model": "exact-model",
                            "logical_turn": "orphan-turn",
                            "request_window": RequestWindow(message_characters=0, tool_schema_characters=0).as_payload(),
                            "eligible_owners": ["probe"],
                        },
                    ),
                    EventDraft(
                        "core.run_interrupted",
                        "core",
                        "core",
                        {
                            "stop_cause": "shutdown",
                            "logical_turn": "orphan-turn",
                            "eligible_owners": ["probe"],
                        },
                    ),
                ),
            )
        # Simulate an absent delivery receipt while keeping every source event immutable.
        with sqlite3.connect(state_dir / "voidcode.db") as db:
            assert (
                db.execute(
                    "DELETE FROM observer_receipts WHERE session_id = ? AND event_sequence = ? AND owner = ?",
                    (result.session_id, invocation.event_sequence, "probe"),
                ).rowcount
                == 1
            )
        with open_core(workspace, state_dir=state_dir) as core:
            restored = history(core, "orphan")
            observed = [e.payload["fact"] for e in core.store.events("orphan") if e.event_type == "plugin.probe.seen"]
            assert json_wire_value(observed) == json_wire_value([asdict(fact) for fact in restored])
            assert [fact.event_sequence for fact in restored] == sorted(fact.event_sequence for fact in restored)
            replayed = [
                event.payload["fact"]
                for event in core.store.events(result.session_id)
                if event.event_type == "plugin.probe.seen" and event.payload["kind"] == "invocation_finished"
            ]
            assert len(replayed) == 2
            assert replayed[0] == replayed[1]
            assert json_wire_value(replayed[1]) == json_wire_value(asdict(invocation))
            assert history(core, result.session_id) == facts
            assert core.store.has_observer_receipt(result.session_id, invocation.event_sequence, "probe")


def test_run_stop_fact_exposes_the_typed_cap_that_stopped_it(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    (workspace / "note.txt").write_text("content", encoding="utf-8")
    with loopback_server([_turn(_call("read-note", "read", path="note.txt"))]) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "endpoint/exact-model"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"endpoint": {"api_key": "test", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": bundled_plugin_config("providers", "files"),
                }
            ),
            encoding="utf-8",
        )
        with open_core(workspace, state_dir=state_dir) as core:
            result = core.run("read the note, then hit the turn cap", session_id="limit-facts", max_steps=1)
            assert result.status == "interrupted", result.error
            assert result.stop_cause == "limit_reached"
            assert result.budget_exhaustion is not None
            run_facts = [fact for fact in history(core, "limit-facts") if isinstance(fact, RunFinishedFact)]
            assert len(run_facts) == 1
            assert run_facts[0].status == "interrupted" and run_facts[0].stop_cause == "limit_reached"
            assert run_facts[0].budget_exhaustion == result.budget_exhaustion


def test_owner_budget_stop_fact_names_the_metric_and_measured_spend(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    with loopback_server([_turn(output="first turn")]) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "endpoint/exact-model"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"endpoint": {"api_key": "test", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": bundled_plugin_config("providers"),
                }
            ),
            encoding="utf-8",
        )
        with open_core(workspace, state_dir=state_dir) as core:
            session = "owner-budget-facts"
            core.create_session(session)
            first = core.run("first turn", session_id=session)
            assert first.status == "completed", first.error
            report = core.reports.usage(session)
            assert report.input_tokens is not None and report.output_tokens is not None
            consumed = report.input_tokens + report.output_tokens

            core.store.commit_staged(
                session,
                run_id="owner-budget-stage",
                revision_id=core.revision_id,
                events=(),
                status=SessionStatus.IDLE,
                staged_budgets=(StagedBudgetUpdate(owner="goal", action="set", budget=PluginBudget(owner="goal", max_total_tokens=consumed)),),
            )

            blocked = core.run("must not dispatch", session_id=session)
            assert blocked.status == "interrupted", blocked.error
            assert blocked.stop_cause == "limit_reached"
            expected = BudgetExhaustion("owner_tokens", "max_total_tokens", consumed, consumed, 0, "raise_owner_budget")
            assert blocked.budget_exhaustion == expected
            facts = [fact for fact in history(core, session) if isinstance(fact, RunFinishedFact) and fact.stop_cause == "limit_reached"]
            assert len(facts) == 1
            assert facts[0].budget_exhaustion == expected
    assert sum(1 for request in server.requests if "messages" in request) == 1, "the blocked run never dispatched"
