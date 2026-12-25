"""Core regressions for idempotent keyed child spawn and captured root authorization.

Keyed spawns map (parent, owner, key) to one child: retries return it, differing
specs refuse, and a full budget still re-fetches it.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server as _server
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import BUNDLED_PLUGIN_IDS, open_core
from voidcode.config import dumps_toml
from voidcode.core.engine import Core, CoreResult
from voidcode.core.events import EventType
from voidcode.core.storage.store import EventDraft, SessionRecord
from voidcode.sdk.services import ChildSpawnIncomplete

PLUGIN_ID = "keyed-child-fixture"

_PLUGIN_CODE = '''
"""Minimal fixture plugin owning keyed children."""

from __future__ import annotations

from voidcode.sdk.plugin import Plugin


def create_plugin(config):
    _ = config
    return Plugin()
'''


def _write_plugin(source: Path) -> None:
    source.mkdir(parents=True, exist_ok=True)
    (source / "__init__.py").write_text(_PLUGIN_CODE, encoding="utf-8")


def _turn(output: str | None = None) -> dict[str, object]:
    return openai_response(message={"role": "assistant", "content": output, "tool_calls": []}, finish="stop")


_CREATED: list[Core] = []


@pytest.fixture(autouse=True)
def _close_cores() -> Iterator[None]:
    yield
    while _CREATED:
        _CREATED.pop().close()


def _open(tmp_path: Path, server: OpenAILoopbackServer) -> Core:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    config_path = workspace / "voidcode.toml"
    if not config_path.exists():
        source = tmp_path / "plugin"
        _write_plugin(source)
        config = {
            "schema_version": 1,
            "model": {"model": "endpoint/exact-model"},
            "policy": {"approval_mode": "yolo", "read_only": False},
            "providers": {"endpoint": {"api_key": "loopback-secret-not-for-storage", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
            "plugins": {"files": {"enabled": False}, PLUGIN_ID: {"path": str(source), "enabled": True}},
        }
        config_path.write_text(dumps_toml(config), encoding="utf-8")
    core = open_core(workspace, state_dir=tmp_path / "state")
    _CREATED.append(core)
    return core


def test_keyed_spawn_returns_one_child_and_refuses_a_differing_spec(tmp_path: Path) -> None:
    """Same parent/owner/key/spec re-fetches one child; a differing spec is refused."""
    with _server([_turn(output="child done")]) as server:
        core = _open(tmp_path, server)
        core.create_session("parent")
        first = core.spawn_child("parent", "child work", owner=PLUGIN_ID, idempotency_key="node-a")
        assert core.spawn_child("parent", "child work", owner=PLUGIN_ID, idempotency_key="node-a") == first
        assert len(core.store.descendant_sessions("parent")) == 1
        with pytest.raises(ValueError, match="different spec"):
            core.spawn_child("parent", "DIFFERENT work", owner=PLUGIN_ID, idempotency_key="node-a")
        assert core.find_keyed_child("parent", PLUGIN_ID, "node-a") == first
        assert core.find_keyed_child("parent", PLUGIN_ID, "missing") is None
        assert core.find_keyed_child("parent", "other-owner", "node-a") is None
        assert core.join_child("parent", first, timeout_seconds=30).status == "completed"


def test_keyed_retry_on_notify_less_spawn_fact_fails_loudly(tmp_path: Path) -> None:
    """A spawn fact without notify_on_completion is corrupt: KeyError, never silent repair."""
    with _server([_turn(output="child done")]) as server:
        core = _open(tmp_path, server)
        core.create_session("parent")
        child = core.spawn_child("parent", "child work", owner=PLUGIN_ID, idempotency_key="node-repair")
        facts = [
            e.payload for e in core.store.events("parent") if e.event_type == EventType.CHILD_SPAWNED and e.payload.get("child_session_id") == child
        ]
        assert len(facts) == 1
        keyless = dict(facts[0])
        del keyless["notify_on_completion"]
        before = len(core.store.events("parent"))
        core.commit_control_event("parent", EventDraft(EventType.CHILD_SPAWNED, "core", "plugin", keyless))
        assert len(core.store.events("parent")) == before + 1
        with pytest.raises(KeyError, match="notify_on_completion"):
            core.spawn_child("parent", "child work", owner=PLUGIN_ID, idempotency_key="node-repair")
        assert len(core.store.events("parent")) == before + 1, "no repair commit appended"


def test_full_budget_still_refetches_a_keyed_child(tmp_path: Path) -> None:
    """At budget, a fresh key is refused but an existing key re-fetches without counting again."""
    with _server([_turn(output=f"child-{i}") for i in range(4)]) as server:
        core = _open(tmp_path, server)
        core.create_session("parent")
        assert core.config.max_root_children == 4
        for index in range(4):
            core.spawn_child("parent", f"work {index}", owner=PLUGIN_ID, idempotency_key=f"fill-{index}")
        assert len(core.store.descendant_sessions("parent")) == 4
        assert core.spawn_child("parent", "work 0", owner=PLUGIN_ID, idempotency_key="fill-0") == core.find_keyed_child("parent", PLUGIN_ID, "fill-0")
        # Full budget never bypasses spec verification for a mapped key.
        with pytest.raises(ValueError, match="different spec"):
            core.spawn_child("parent", "DIFFERENT work 0", owner=PLUGIN_ID, idempotency_key="fill-0")
        with pytest.raises(ValueError, match="budget exhausted"):
            core.spawn_child("parent", "one too many", owner=PLUGIN_ID, idempotency_key="fill-9")
        assert len(core.store.descendant_sessions("parent")) == 4


def test_crash_between_child_row_and_parent_fact_stays_recoverable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A crash after the child row but before the parent fact keeps the mapping verifiable.

    The failure surfaces as ``ChildSpawnIncomplete`` carrying the durable child id. The
    birth record commits atomically with the row, so the lookup still finds that child, a
    differing spec is still refused, and a same-spec retry repairs exactly one child
    instead of spawning a second.
    """
    with _server([_turn(output="repaired child done")]) as server:
        core = _open(tmp_path, server)
        core.create_session("parent")
        original_commit = core.commit_public_fact
        gate = {"armed": True}

        def _crash_once(
            session_id: str,
            event: EventDraft,
            *,
            run_id: str | None = None,
            root_action_id: str | None = None,
            initial_root_budget: int | None = None,
        ) -> SessionRecord:
            if gate["armed"] and event.event_type == EventType.CHILD_SPAWNED:
                gate["armed"] = False
                raise RuntimeError("injected crash before the parent spawn fact")
            return original_commit(session_id, event, run_id=run_id, root_action_id=root_action_id, initial_root_budget=initial_root_budget)

        monkeypatch.setattr(core, "commit_public_fact", _crash_once)
        with pytest.raises(ChildSpawnIncomplete) as raised:
            core.spawn_child("parent", "crash-window work", owner=PLUGIN_ID, idempotency_key="crash-node")
        assert isinstance(raised.value.__cause__, RuntimeError)
        assert "injected crash" in str(raised.value.__cause__)
        monkeypatch.setattr(core, "commit_public_fact", original_commit)
        assert len(core.store.descendant_sessions("parent")) == 1
        found = core.find_keyed_child("parent", PLUGIN_ID, "crash-node")
        assert found is not None
        assert raised.value.child_id == found
        # The birth record is core bookkeeping: no public fact, transcript, or history block.
        from voidcode.core.facts import fact_for_event
        from voidcode.core.history_renderer import render_event_block
        from voidcode.core.transcript import transcript_entry

        birth = core.store.events(found, limit=1)[0]
        assert (birth.sequence, birth.event_type) == (1, "core.child_reserved")
        assert fact_for_event(birth, ()) is None
        assert transcript_entry(birth) is None
        assert render_event_block(birth) is None
        assert len(core.store.descendant_sessions("parent")) == 1
        with pytest.raises(ValueError, match="different spec"):
            core.spawn_child("parent", "DIFFERENT work", owner=PLUGIN_ID, idempotency_key="crash-node")
        assert core.spawn_child("parent", "crash-window work", owner=PLUGIN_ID, idempotency_key="crash-node") == found
        assert len(core.store.descendant_sessions("parent")) == 1
        assert core.join_child("parent", found, timeout_seconds=30).status == "completed"


def test_cancel_before_first_run_is_never_started_late(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An accepted cancel of a reserved child claims it; no late driver may start it."""
    with _server([_turn(output="must never run")]) as server:
        core = _open(tmp_path, server)
        core.create_session("parent")
        started: list[str] = []
        original_start = core.delegation.start_child_run

        def _hold(parent_id: str, child_id: str, *args: object) -> None:
            started.append(child_id)

        monkeypatch.setattr(core.delegation, "start_child_run", _hold)
        child = core.spawn_child("parent", "reserved work", owner=PLUGIN_ID, idempotency_key="reserved-node")
        monkeypatch.setattr(core.delegation, "start_child_run", original_start)
        assert started == [child]
        assert core.cancel_child("parent", child, reason="cancel before start") is True
        assert core.join_child("parent", child, timeout_seconds=10).status == "cancelled"
        # The late driver thread from the spawn races in now: it must refuse to start.
        core.delegation.run_child("parent", child, "reserved work", 32, "", False)
        assert [e.event_type for e in core.store.events(child) if e.event_type == "core.user_message"] == []
        assert len(server.requests) == 0
        # An explicit follow-up afterwards is still a legal fresh run.
        receipt = core.send_child("parent", child, "explicit follow-up")
        assert receipt.delivery == "started"
        assert core.join_child("parent", child, timeout_seconds=30).status == "completed"


def test_concurrent_same_key_spawns_start_exactly_one_initial_run(tmp_path: Path) -> None:
    """Two threads racing one key get one child id and trigger exactly one model turn."""
    with _server([_turn(output="one winner")]) as server:
        core = _open(tmp_path, server)
        core.create_session("parent")
        gate = threading.Barrier(2, timeout=30)
        original_run_child = core.delegation.run_child
        entered: list[str] = []

        def _gated_run_child(parent_id: str, child_id: str, prompt: str, max_steps: int | None, label: str, notify_on_completion: bool) -> None:
            entered.append(child_id)
            return original_run_child(parent_id, child_id, prompt, max_steps, label, notify_on_completion)

        core.delegation.run_child = _gated_run_child  # ty: ignore[invalid-assignment]
        results: dict[str, str] = {}
        start = threading.Barrier(3, timeout=30)

        def _contend(name: str) -> None:
            start.wait()
            try:
                results[name] = core.spawn_child("parent", "raced work", owner=PLUGIN_ID, idempotency_key="race-node")
            finally:
                gate.wait()

        threads = [threading.Thread(target=_contend, args=(name,)) for name in ("a", "b")]
        try:
            for thread in threads:
                thread.start()
            start.wait()
            for thread in threads:
                thread.join(timeout=30)
        finally:
            core.delegation.run_child = original_run_child  # type: ignore[method-assign]
        assert not [thread for thread in threads if thread.is_alive()]
        assert len(results) == 2
        assert set(results.values()) == {core.find_keyed_child("parent", PLUGIN_ID, "race-node")}
        assert len(core.store.descendant_sessions("parent")) == 1
        child = next(iter(results.values()))
        joined = core.join_child("parent", child, timeout_seconds=30)
        assert (joined.status, joined.output) == ("completed", "one winner")
        assert len(server.requests) == 1, "one initial run, not one per contender"


def test_parallel_child_sessions_share_finite_captured_authorization_across_restart(tmp_path: Path) -> None:
    source = tmp_path / "parallel_plugin"
    source.mkdir()
    (source / "__init__.py").write_text(
        "from voidcode.sdk.plugin import Plugin\n"
        "from voidcode.sdk.arguments import JsonArguments\n"
        "from voidcode.sdk.tools import tool, ToolEffect, ToolSuccess, TextOutput\n"
        "@tool(name='spawn_parallel', description='Start two children', args=JsonArguments({'type': 'object'}),\n"
        "      effects={ToolEffect.SPAWN, ToolEffect.SESSION})\n"
        "def spawn(args, *, context, services):\n"
        "    ids = [services.spawn_child('parallel-budget-child-' + name, max_steps=None) for name in ('A', 'B')]\n"
        "    for child in ids:\n"
        "        outcome = services.join_child(child, timeout_seconds=30)\n"
        "        if outcome.status != 'completed':\n"
        "            raise RuntimeError(str(outcome.error))\n"
        "    return ToolSuccess('spawn_parallel', TextOutput('both independent children completed'))\n"
        "def create_plugin(config):\n"
        "    return Plugin(tools=(spawn,))\n",
        encoding="utf-8",
    )
    entered = {name: threading.Event() for name in ("A", "B")}
    release = threading.Event()
    with _server([]) as server:

        def reply(payload, _index):
            text = json.dumps(payload["messages"])
            for name in ("A", "B"):
                if f"parallel-budget-child-{name}" in text:
                    entered[name].set()
                    assert release.wait(timeout=30)
                    return _turn(output=f"child {name} complete")
            return openai_response(
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "parallel-spawn",
                            "type": "function",
                            "function": {"name": "spawn_parallel", "arguments": "{}"},
                        }
                    ],
                },
                finish="tool_calls",
            )

        server.before_reply = reply
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        plugins: dict[str, Mapping[str, object]] = {name: {"enabled": name == "providers"} for name in BUNDLED_PLUGIN_IDS}
        plugins["parallel_fixture"] = {"path": str(source)}
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "endpoint/exact-model"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"endpoint": {"api_key": "parallel-key", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                    "plugins": plugins,
                }
            ),
            encoding="utf-8",
        )
        core = _open(tmp_path, server)
        outcomes: list[CoreResult] = []
        runner = threading.Thread(
            target=lambda: outcomes.append(core.run("start parallel children", session_id="parent", root_action_budget=3)),
            daemon=True,
        )
        try:
            runner.start()
            assert entered["A"].wait(timeout=30), core.list_descendants("parent")
            assert entered["B"].wait(timeout=30), core.list_descendants("parent")
            nodes = core.list_descendants("parent")
            assert len(nodes) == 2 and len({node.session_id for node in nodes}) == 2
            checkpoint = core.store.checkpoint("parent")
            assert checkpoint is not None
            root_id = checkpoint.payload["root_id"]
            assert isinstance(root_id, str)
            assert core.store.root_budget_state(root_id) == (3, 3)
            for node in nodes:
                birth = core.raw_birth_record(node.session_id)
                assert birth is not None
                assert birth["root_id"] == root_id and birth["root_action_budget"] == 3
        finally:
            release.set()
            runner.join(timeout=30)
        outcome = outcomes[0]
        assert not runner.is_alive() and outcome.status == "interrupted"
        outcome_exhaustion = outcome.budget_exhaustion
        assert outcome_exhaustion is not None
        assert outcome_exhaustion.dimension == "root_actions"
        assert len(server.requests) == 3
        assert all(core.session(node.session_id).status == "completed" for node in nodes)
        core.close()
        reopened = _open(tmp_path, server)
        resumed = reopened.resume("parent")
        assert resumed.status == "interrupted"
        resumed_exhaustion = resumed.budget_exhaustion
        assert resumed_exhaustion is not None
        assert resumed_exhaustion.consumed == 3
        late = reopened.spawn_child(
            "parent",
            "child under exhausted original authorization",
            max_steps=None,
            root_action_id=root_id,
            initial_root_budget=3,
        )
        assert reopened.join_child("parent", late, timeout_seconds=30).status == "interrupted"
        assert reopened.store.root_budget_state(root_id) == (3, 3)
        assert len(server.requests) == 3, "neither completed tool calls nor child dispatches replay on recovery"
