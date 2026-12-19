"""Schema v7 overlays, precedence/validation, indexed session rows, and 10k-event scale tests."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.fixtures.core_factory import discard_core, loopback_server, register_core
from tests.fixtures.narrowing import as_mapping, as_sequence
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.events import EventType
from voidcode.core.storage.store import EventDraft, SessionStatus, SqliteStore
from voidcode.projections.trace import TraceProjector
from voidcode.projections.usage import UsageProjector
from voidcode.sdk import OverlayState, SessionForkOrigin, validate_reasoning_effort
from voidcode.tui.local_client import CoreLocalClient


def _reply(text: str) -> dict[str, object]:
    return openai_response(message={"role": "assistant", "content": text}, finish="stop")


def _tool_names(request: Mapping[str, object]) -> list[object]:
    return [as_mapping(as_mapping(tool, what="tool")["function"], what="function")["name"] for tool in as_sequence(request["tools"], what="tools")]


_OVERLAY_PLUGIN = """
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from voidcode.sdk.commands import CommandDefinition, CommandInvocation, CommandResult
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.provider import ProviderTurnRequest, ProviderTurnResult, TurnProvider
from voidcode.sdk.services import PluginServices
from voidcode.sdk.tools import Tool, ToolContext, ToolDefinition, ToolEffect, TextOutput, ToolBody

_RECORDS_FILE = "provider_requests.jsonl"


class RecordingProvider(TurnProvider):
    def __init__(self, provider_name: str, workspace: Path) -> None:
        self._name = provider_name
        self._workspace = workspace

    @property
    def name(self) -> str:
        return self._name

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        entry = {
            "provider": request.provider_name,
            "model": request.model_name,
            "raw_model": request.raw_model,
            "reasoning_effort": request.reasoning_effort,
            "tools": [tool.name for tool in request.available_tools],
        }
        with (self._workspace / _RECORDS_FILE).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\\n")
        return ProviderTurnResult(output=f"{request.raw_model}:{request.reasoning_effort}")


import json


class OverlayModeCommand:
    definition = CommandDefinition(
        name="mode.overlay",
        description="Toggle overlay with optional model and reasoning_effort",
        argument_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["on", "off", "inspect"]},
                "model": {"type": ["string", "null"]},
                "reasoning_effort": {"type": ["string", "integer", "null"]},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        effects=frozenset({ToolEffect.SESSION}),
    )

    def invoke(self, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        action = invocation.arguments["action"]
        if action == "on":
            model = invocation.arguments.get("model")
            effort = invocation.arguments.get("reasoning_effort")
            services.set_overlay("read-only", model=model, reasoning_effort=effort)
            state = services.overlay_state()
            return CommandResult(status="ok", output=json.dumps(None if state is None else state.as_payload()))
        if action == "off":
            cleared = services.clear_overlay()
            return CommandResult(status="ok", output=json.dumps({"cleared": cleared, "state": services.overlay_state()}))
        state = services.overlay_state()
        return CommandResult(status="ok", output=json.dumps(None if state is None else state.as_payload()))


class MutateTool(Tool):
    definition = ToolDefinition(
        name="demo_write",
        description="Write dummy marker",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        effects=frozenset({ToolEffect.WRITE}),
    )

    def execute(self, arguments: Mapping[str, object], context: ToolContext, services: PluginServices) -> ToolBody:
        return TextOutput(text="wrote")


class HookInspectTool(Tool):
    definition = ToolDefinition(
        name="demo_spawn_child",
        description="Spawn child via services",
        input_schema={
            "type": "object",
            "properties": {"model": {"type": ["string", "null"]}},
            "additionalProperties": False,
        },
        effects=frozenset({ToolEffect.SPAWN}),
    )

    def execute(self, arguments: Mapping[str, object], context: ToolContext, services: PluginServices) -> ToolBody:
        raw_model = arguments.get("model")
        child_id = services.spawn_child("child prompt", model=str(raw_model) if raw_model is not None else None)
        outcome = services.join_child(child_id, timeout_seconds=10.0)
        return TextOutput(text=f"child={outcome.status}:{outcome.output}")


def _context(session_info: object, services: PluginServices) -> tuple[()]:
    # Hook lease must be allowed to read overlay_state().
    _ = services.overlay_state()
    return ()


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    providers_cfg = config.get("providers", {}) if isinstance(config, Mapping) else {}
    workspace = Path(str(config.get("workspace", "."))) if isinstance(config, Mapping) else Path(".")
    providers: list[TurnProvider] = []
    if isinstance(providers_cfg, Mapping):
        for name in ("primary", "planner"):
            if name in providers_cfg:
                providers.append(RecordingProvider(name, workspace))
    return Plugin(
        tools=(MutateTool(), HookInspectTool()),
        commands=(OverlayModeCommand(),),
        providers=tuple(providers),
        context=_context,
    )
"""


def test_overlay_state_validation_and_reasoning_effort() -> None:
    assert OverlayState().as_payload() == {"tier": "read-only", "model": None, "reasoning_effort": None}
    assert OverlayState(tier="read-only", model="openai/gpt-5.4", reasoning_effort="high").as_payload() == {
        "tier": "read-only",
        "model": "openai/gpt-5.4",
        "reasoning_effort": "high",
    }
    assert OverlayState(model="anthropic/claude", reasoning_effort=2048).reasoning_effort == 2048
    assert OverlayState(reasoning_effort="off").reasoning_effort == "off"
    assert validate_reasoning_effort(0) == 0

    for bad_effort in (True, False, -1, "turbo", 1.5):
        with pytest.raises(ValueError, match="reasoning_effort"):
            OverlayState(reasoning_effort=bad_effort)  # ty: ignore[invalid-argument-type]
    for bad_model in ("", " openai/gpt-5", "noslash", "/model", "provider/", "provider/bad\0model"):
        with pytest.raises(ValueError, match="overlay model"):
            OverlayState(model=bad_model)
    with pytest.raises(ValueError, match="unsupported overlay tier"):
        OverlayState(tier="writable")  # ty: ignore[invalid-argument-type]


def test_store_session_overlays_v7_roundtrip_and_conflict_guards(tmp_path: Path) -> None:
    with SqliteStore(tmp_path / "voidcode.db") as store:
        rev = store.put_revision({"marker": "v7"})
        store.record_workspace_revision(str(tmp_path), rev)
        store.create_session("s1", str(tmp_path), rev)

        store.set_session_overlay("s1", "plan", model="planner/model-a", reasoning_effort="xhigh")
        rec = store.session_overlay_record("s1", "plan")
        assert rec is not None
        assert rec.owner == "plan"
        assert rec.tier == "read-only"
        assert rec.model_override == "planner/model-a"
        assert rec.reasoning_effort_override == "xhigh"
        assert store.session_overlays("s1") == ("read-only",)

        # Plain read-only overlay from another owner composes cleanly without conflicting.
        store.set_session_overlay("s1", "core")
        assert len(store.session_overlay_records("s1")) == 2

        # Another owner trying to assert a different model or effort is refused visibly.
        with pytest.raises(ValueError, match="conflicts with active overlay"):
            store.set_session_overlay("s1", "other", model="primary/model-b")
        with pytest.raises(ValueError, match="conflicts with active overlay"):
            store.set_session_overlay("s1", "other", reasoning_effort=1024)

        # Updating the owning row replaces overrides cleanly, including numeric token budget & clearing back to None.
        store.set_session_overlay("s1", "plan", model="planner/model-a", reasoning_effort=4096)
        updated = store.session_overlay_record("s1", "plan")
        assert updated is not None and updated.reasoning_effort_override == 4096
        store.set_session_overlay("s1", "plan")
        cleared_overrides = store.session_overlay_record("s1", "plan")
        assert cleared_overrides is not None
        assert cleared_overrides.model_override is None
        assert cleared_overrides.reasoning_effort_override is None


def test_overlay_model_override_precedence_and_reload_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("DEEPSEEK_API_KEY", "ENDPOINT_API_KEY", "ENDPOINT_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    plugin_dir = tmp_path / "demo_plugin"
    plugin_dir.mkdir()
    (plugin_dir / "__init__.py").write_text(_OVERLAY_PLUGIN, encoding="utf-8")

    # Configure two HTTP loopback providers via OpenAICompatible/Endpoint AND custom provider plugin:
    with loopback_server([_reply("ok"), _reply("restored")]) as endpoint_srv, loopback_server([_reply("plan-ok")]) as deepseek_srv:
        base_cfg: dict[str, object] = {
            "schema_version": 1,
            "model": {"model": "endpoint/impl-default", "reasoning_effort": "low"},
            "policy": {"approval_mode": "yolo"},
            "providers": {
                "endpoint": {"api_key": "k1", "base_url": f"http://127.0.0.1:{endpoint_srv.server_port}/v1"},
                "deepseek": {"api_key": "k2", "base_url": f"http://127.0.0.1:{deepseek_srv.server_port}/v1"},
            },
            "plugins": {
                "files": {"enabled": False},
                "exec": {"enabled": False},
                "demo": {"path": str(plugin_dir), "enabled": True, "config": {"workspace": str(workspace)}},
            },
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(base_cfg), encoding="utf-8")
        core = register_core(open_core(workspace, state_dir=tmp_path / "state"))
        try:
            core.create_session("main")

            # Reject invalid/unregistered target BEFORE writing to session_overlays.
            bad = core.invoke_command(
                "main",
                "mode.overlay",
                {"action": "on", "model": "nonexistent/plan-model", "reasoning_effort": "high"},
                expected_revision=core.revision_id,
            )
            assert bad.status == "error"
            assert core.store.session_overlay_records("main") == ()

            # Default turn uses endpoint/impl-default.
            r1 = core.run("turn 1", session_id="main")
            assert r1.status == "completed"
            assert len(endpoint_srv.requests) == 1
            assert endpoint_srv.requests[-1]["model"] == "impl-default"
            assert "demo_write" in _tool_names(endpoint_srv.requests[-1])

            # Activate overlay with deepseek/plan-model and verify read-only filtering + model routing.
            on = core.invoke_command(
                "main",
                "mode.overlay",
                {"action": "on", "model": "deepseek/plan-model", "reasoning_effort": "xhigh"},
                expected_revision=core.revision_id,
            )
            assert on.status == "ok", on.error
            assert json.loads(on.output or "null") == {
                "tier": "read-only",
                "model": "deepseek/plan-model",
                "reasoning_effort": "xhigh",
            }
            r2 = core.run("turn 2", session_id="main")
            assert r2.status == "completed"
            assert len(deepseek_srv.requests) == 1
            assert deepseek_srv.requests[-1]["model"] == "plan-model"
            # Read-only overlay must hide WRITE tools from the advertised catalog.
            advertised = _tool_names(deepseek_srv.requests[-1])
            assert "demo_write" not in advertised

            # Remove deepseek from voidcode.toml and reload -> active overlay points at
            # missing provider and MUST fail loudly (never fall back silently).
            removed_cfg = dict(base_cfg)
            removed_cfg["providers"] = {"endpoint": base_cfg["providers"]["endpoint"]}  # type: ignore[index]
            (workspace / "voidcode.toml").write_text(dumps_toml(removed_cfg), encoding="utf-8")
            reloaded = core.invoke_command("main", "reload", {}, expected_revision=core.revision_id)
            assert reloaded.status == "ok", reloaded.error

            failed = core.run("turn 3 after provider removed", session_id="main")
            assert failed.status == "failed"
            assert "configured provider/model" in (failed.error or "")
            assert len(endpoint_srv.requests) == 1  # Never silently fell back to endpoint!

            # Restore deepseek and clear overlay -> default model/writability return cleanly.
            (workspace / "voidcode.toml").write_text(dumps_toml(base_cfg), encoding="utf-8")
            assert core.invoke_command("main", "reload", {}, expected_revision=core.revision_id).status == "ok"
            assert core.invoke_command("main", "mode.overlay", {"action": "off"}, expected_revision=core.revision_id).status == "ok"
            r4 = core.run("turn 4 restored", session_id="main")
            assert r4.status == "completed"
            assert len(endpoint_srv.requests) == 2
        finally:
            core.close()
            discard_core(core)


def test_child_birth_model_beats_overlay_and_overlay_beats_config(tmp_path: Path) -> None:
    """Verify exact precedence: child birth.model > active overlay > config.model + reasoning_effort."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    plugin_dir = tmp_path / "demo_plugin"
    plugin_dir.mkdir()
    (plugin_dir / "__init__.py").write_text(_OVERLAY_PLUGIN, encoding="utf-8")
    cfg = {
        "schema_version": 1,
        "model": {"model": "endpoint/impl", "reasoning_effort": "low"},
        "policy": {"approval_mode": "yolo"},
        "providers": {"endpoint": {"api_key": "k", "base_url": "http://127.0.0.1:1/v1"}},
        "plugins": {
            "files": {"enabled": False},
            "exec": {"enabled": False},
            "providers": {"enabled": False},
            "demo": {
                "path": str(plugin_dir),
                "enabled": True,
                "config": {"workspace": str(workspace), "providers": {"primary": True, "planner": True}},
            },
        },
    }
    # Providers dict inside plugin config is rejected unless via root providers; configure primary/planner via raw config?
    # Note bootstrap rejects entry.config['providers'], so use open_core with custom Admission!
    del cfg
    from voidcode.core.activation import Admission, ExecutionConfig, ExecutionPolicy
    from voidcode.core.engine import Core
    from voidcode.core.plugins import PluginSource

    admission = Admission(
        revision_id="rev-precedence",
        plugins=(
            PluginSource(root=plugin_dir, plugin_id="demo", config={"workspace": str(workspace), "providers": {"primary": True, "planner": True}}),
        ),
        revision_payload={"plugins": ["demo"]},
        private_snapshot={"providers": {"primary": {"k": "1"}, "planner": {"k": "2"}}},
        config=ExecutionConfig(
            model="primary/impl-default",
            reasoning_effort="low",
            policy=ExecutionPolicy(approval_mode="yolo"),
        ),
    )
    core = Core(
        workspace=workspace,
        state_dir=tmp_path / "state",
        usage_projector_factory=UsageProjector,
        trace_projector_factory=TraceProjector,
        config=admission.config,
        plugins=admission.plugins,
        revision_id=admission.revision_id,
        revision_payload=admission.revision_payload,
        admission=admission,
    )
    try:
        core.create_session("s-prec")
        # 1. Default config
        res1 = core.run("p1", session_id="s-prec")
        assert res1.status == "completed" and res1.output == "primary/impl-default:low"

        # 2. Active overlay overrides model + effort
        assert (
            core.invoke_command(
                "s-prec",
                "mode.overlay",
                {"action": "on", "model": "planner/plan-high", "reasoning_effort": 2048},
                expected_revision=core.revision_id,
            ).status
            == "ok"
        )
        res2 = core.run("p2", session_id="s-prec")
        assert res2.status == "completed" and res2.output == "planner/plan-high:2048"

        # 3. Child birth.model beats overlay on that child session
        child_id = core.spawn_child("s-prec", "child task", root_action_id="root-1", model="primary/child-fast")
        core.store.set_session_overlay(child_id, "plan", model="planner/should-not-win", reasoning_effort="xhigh")
        child_res = core.join_child("s-prec", child_id, timeout_seconds=10.0)
        assert child_res.status == "completed"
        records = [json.loads(line) for line in (workspace / "provider_requests.jsonl").read_text(encoding="utf-8").splitlines()]
        assert records[0]["raw_model"] == "primary/impl-default" and records[0]["reasoning_effort"] == "low"
        assert records[1]["raw_model"] == "planner/plan-high" and records[1]["reasoning_effort"] == 2048
        assert records[2]["raw_model"] == "primary/child-fast" and records[2]["reasoning_effort"] == "low"
    finally:
        core.close()


def test_session_rows_share_indexed_list_and_single_projection(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with SqliteStore(tmp_path / "voidcode.db") as store:
        rev = store.put_revision({"marker": "batch"})
        store.record_workspace_revision(str(workspace), rev)

        total = 620
        expected: dict[str, tuple[str | None, int | None, int | None]] = {}
        for idx in range(total):
            sid = f"s-{idx:04d}"
            rec = store.create_session(sid, str(workspace), rev)
            if idx % 3 != 0:
                msg = f"Prompt line {idx} " + ("x" * 90 if idx % 6 == 1 else "") + "\nsecond line"
                rec = store.commit_staged(
                    sid,
                    expected_sequence=rec.last_event_sequence,
                    run_id=f"run-{idx}",
                    revision_id=rev,
                    events=(EventDraft(EventType.USER_MESSAGE, "client", "user", {"content": msg}),),
                    status=SessionStatus.IDLE,
                )
            row = store.session_row(sid)
            expected[sid] = (row.summary, row.created_at, row.updated_at)

        for archived, index in ((False, "sessions_workspace_active_updated_idx"), (True, "sessions_workspace_updated_idx")):
            queries: list[str] = []
            store._connection.set_trace_callback(queries.append)
            try:
                listed = store.session_rows(str(workspace), limit=total, include_archived=archived)
            finally:
                store._connection.set_trace_callback(None)
            assert len(listed) == total
            assert {row.session_id: (row.summary, row.created_at, row.updated_at) for row in listed} == expected
            [query] = queries
            plan = store._connection.execute("EXPLAIN QUERY PLAN " + query).fetchall()
            details = " ".join(str(step[-1]) for step in plan)
            assert index in details
            assert details.count("session_events_lookup_idx") == 2
        assert store.session_rows("other-workspace", limit=1) == ()
        with pytest.raises(KeyError, match="unknown session"):
            store.session_row("nonexistent")

    # Also verify CoreLocalClient.list_sessions uses batch projection.
    from voidcode.core.activation import ExecutionConfig, ExecutionPolicy
    from voidcode.core.engine import Core

    core = Core(
        workspace=workspace,
        state_dir=tmp_path / "state",
        usage_projector_factory=UsageProjector,
        trace_projector_factory=TraceProjector,
        config=ExecutionConfig(policy=ExecutionPolicy()),
        plugins=(),
        revision_id=rev,
        revision_payload={},
        auto_drain=False,
    )
    try:
        for i in range(15):
            core.create_session(f"lc-{i:02d}")
        client = CoreLocalClient(core, workspace=workspace)
        traced: list[str] = []
        core.store._connection.set_trace_callback(traced.append)
        try:
            rows = client.list_sessions(limit=50)
        finally:
            core.store._connection.set_trace_callback(None)
        assert len(rows) == 15
        session_queries = [q for q in traced if "FROM sessions" in q]
        assert len(session_queries) == 1
    finally:
        core.close()


def test_ten_thousand_event_usage_and_trace_scale_and_truth(tmp_path: Path) -> None:
    """Offline 10k+ event SQLite benchmark verifying exact totals & SQL pushdown."""
    db_path = tmp_path / "scale.db"
    with SqliteStore(db_path) as store:
        rev = store.put_revision({"scale": True})
        store.record_workspace_revision(str(tmp_path), rev)
        store.create_session("scale-session", str(tmp_path), rev)
        conn = store._connection

        total_turns = 2550  # 2550 * 4 = 10,200 events
        seq = 0
        expected_in = 0
        expected_out = 0
        expected_cache = 0
        expected_uncached = 0
        expected_cost = 0.0
        expected_ms = 0
        mid_in = 0
        mid_out = 0
        mid_turns = 0
        mid_since = 0
        mid_until = 0
        big_assistant_blob = "assistant output " * 60

        rows_to_insert: list[tuple[str, int, str, str, str, str, str, str, int]] = []
        now = int(time.time() * 1000)
        for turn_idx in range(total_turns):
            run_id = f"run-{turn_idx // 10}"
            seq += 1
            intent_seq = seq
            intent_payload = json.dumps({"attempt": turn_idx, "provider": "p", "model": "m", "padding": "x" * 200})
            rows_to_insert.append(
                ("scale-session", intent_seq, run_id, EventType.PROVIDER_INTENT, "core", "core", rev, intent_payload, len(intent_payload))
            )

            in_tok = 100 + (turn_idx % 50)
            out_tok = 25 + (turn_idx % 10)
            cache_tok = 80
            uncached_tok = in_tok - cache_tok
            cost = 0.0015
            elapsed = 12
            expected_in += in_tok
            expected_out += out_tok
            expected_cache += cache_tok
            expected_uncached += uncached_tok
            expected_cost += cost
            expected_ms += elapsed
            if turn_idx == 2400:
                mid_since = intent_seq - 1
            if 2400 <= turn_idx < 2500:
                mid_in += in_tok
                mid_out += out_tok
                mid_turns += 1
            if turn_idx == 2499:
                mid_until = intent_seq

            seq += 1
            turn_payload = json.dumps(
                {
                    "dispatch_sequence": intent_seq,
                    "elapsed_ms": elapsed,
                    "cost_usd": cost,
                    "result": {
                        "output": big_assistant_blob,
                        "reasoning": "r" * 400,
                        "tool_calls": [
                            {
                                "call_id": f"call-{turn_idx}",
                                "tool_name": "read",
                                "arguments": {"path": "src/example.py", "offset": turn_idx},
                            }
                        ],
                        "usage": {
                            "input_tokens": in_tok,
                            "output_tokens": out_tok,
                            "cache_read_tokens": cache_tok,
                            "uncached_input_tokens": uncached_tok,
                            "cost_usd": cost,
                        },
                        "done_reason": "tool_calls",
                    },
                }
            )
            rows_to_insert.append(("scale-session", seq, run_id, EventType.MODEL_TURN, "provider", "model", rev, turn_payload, len(turn_payload)))

            seq += 1
            tool_req = json.dumps({"call_id": f"call-{turn_idx}", "tool_name": "read", "arguments": {"path": "src/example.py"}})
            rows_to_insert.append(("scale-session", seq, run_id, EventType.TOOL_INTENT, "model", "core", rev, tool_req, len(tool_req)))

            seq += 1
            tool_done = json.dumps({"call_id": f"call-{turn_idx}", "tool_name": "read", "result": {"status": "ok", "output": "ok"}})
            rows_to_insert.append(("scale-session", seq, run_id, EventType.TOOL_COMPLETED, "tool", "model", rev, tool_done, len(tool_done)))

        with conn:
            conn.executemany(
                """
                INSERT INTO session_events (session_id, sequence, run_id, event_type, source, actor, revision_id, payload_json, payload_bytes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )
            conn.execute(
                "UPDATE sessions SET last_event_sequence = ?, updated_at = ? WHERE session_id = ?",
                (seq, now, "scale-session"),
            )

        session = store.session("scale-session")
        assert session.last_event_sequence == 10200

        usage_proj = UsageProjector(store)
        t0 = time.perf_counter()
        full_usage = usage_proj.report(session)
        ranged_usage = usage_proj.report(session, since_sequence=mid_since, until_sequence=mid_until)
        usage_elapsed = time.perf_counter() - t0

        assert full_usage.turn_count == total_turns
        assert full_usage.input_tokens == expected_in
        assert full_usage.output_tokens == expected_out
        assert full_usage.cache_read_tokens == expected_cache
        assert full_usage.uncached_input_tokens == expected_uncached
        assert full_usage.total_cost_usd == pytest.approx(expected_cost, rel=1e-9)
        assert full_usage.elapsed_seconds == pytest.approx(expected_ms / 1000.0, rel=1e-9)
        assert full_usage.has_unknown_usage is False

        assert ranged_usage.turn_count == mid_turns
        assert ranged_usage.input_tokens == mid_in
        assert ranged_usage.output_tokens == mid_out

        # TraceProjector ranged read pushes both bounds into SQLite instead of loading 10,200 rows.
        trace_proj = TraceProjector(store)
        sql_log: list[str] = []
        conn.set_trace_callback(sql_log.append)
        try:
            t1 = time.perf_counter()
            trace_report = trace_proj.report(session, since_sequence=mid_since, until_sequence=mid_until + 3, include_children=False)
            trace_elapsed = time.perf_counter() - t1
        finally:
            conn.set_trace_callback(None)

        assert trace_report.since_sequence == mid_since
        assert trace_report.until_sequence == mid_until + 3
        event_queries = [q for q in sql_log if "FROM session_events" in q]
        assert len(event_queries) == 1
        assert "sequence >" in event_queries[0] and "sequence <=" in event_queries[0]
        assert usage_elapsed < 1.5, f"10k-event usage projection took {usage_elapsed:.3f}s"
        assert trace_elapsed < 0.5, f"ranged trace projection took {trace_elapsed:.3f}s"


def test_usage_projector_rejects_corrupted_turn_usage_and_preserves_unknowns(tmp_path: Path) -> None:
    with SqliteStore(tmp_path / "usage_edges.db") as store:
        rev = store.put_revision({"usage": True})
        store.record_workspace_revision(str(tmp_path), rev)
        rec = store.create_session("u1", str(tmp_path), rev)
        rec = store.commit_staged(
            "u1",
            expected_sequence=rec.last_event_sequence,
            run_id="r1",
            revision_id=rev,
            events=(
                EventDraft(EventType.PROVIDER_INTENT, "core", "core", {"attempt": 0, "provider": "p", "model": "m"}),
                EventDraft(
                    EventType.MODEL_TURN,
                    "provider",
                    "model",
                    {"dispatch_sequence": 1, "elapsed_ms": 5, "result": {"output": "hi", "usage": None}},
                ),
            ),
            status=SessionStatus.COMPLETED,
        )
        rep = UsageProjector(store).report(rec)
        assert rep.turn_count == 1
        assert rep.has_unknown_usage is True
        assert rep.input_tokens is None

        # Inject malformed extra key in usage -> must fail strictly rather than ignoring bad schema.
        store.commit_staged(
            "u1",
            expected_sequence=rec.last_event_sequence,
            run_id="r2",
            revision_id=rev,
            events=(
                EventDraft(EventType.PROVIDER_INTENT, "core", "core", {"attempt": 1, "provider": "p", "model": "m"}),
                EventDraft(
                    EventType.MODEL_TURN,
                    "provider",
                    "model",
                    {
                        "dispatch_sequence": 3,
                        "result": {"output": "bad", "usage": {"input_tokens": 5, "bogus": 1}},
                    },
                ),
            ),
            status=SessionStatus.COMPLETED,
        )
        with pytest.raises(ValueError, match="unexpected model usage field"):
            UsageProjector(store).report(store.session("u1"))


def test_session_rows_read_fork_origins_and_client_lineage(tmp_path: Path) -> None:
    """Project each fork origin in one query regardless of how many sessions exist."""
    from voidcode.core.activation import ExecutionConfig, ExecutionPolicy
    from voidcode.core.engine import Core
    from voidcode.tui.local_client import CoreLocalClient

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with SqliteStore(tmp_path / "lineage.db") as store:
        rev = store.put_revision({"lineage": True})
        store.record_workspace_revision(str(workspace), rev)

        total_forks = 520
        expected_origins: dict[str, tuple[str, int]] = {}
        for idx in range(total_forks):
            src_id = f"src-{idx:04d}"
            dst_id = f"dst-{idx:04d}"
            store.create_session(src_id, str(workspace), rev)
            store.commit_staged(
                src_id,
                expected_sequence=0,
                run_id=f"r-{idx}",
                revision_id=rev,
                events=(EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": f"hi {idx}"}),),
                status=SessionStatus.COMPLETED,
            )
            store.fork_session_tree(
                source_session_id=src_id,
                new_session_id=dst_id,
                workspace=str(workspace),
                revision_id=rev,
                through_sequence=1,
                rewound_user_sequence=1,
                turn_count=1,
                expected_last_event_sequence=1,
                root_prepared_states=(),
                children=(),
            )
            expected_origins[dst_id] = (src_id, 1)

        queries: list[str] = []
        store._connection.set_trace_callback(queries.append)
        try:
            rows = store.session_rows(str(workspace), limit=total_forks * 2)
        finally:
            store._connection.set_trace_callback(None)

        assert len(queries) == 1
        assert len(rows) == total_forks * 2
        assert {
            row.session_id: (row.forked_from_session_id, row.forked_through_sequence) for row in rows if row.forked_from_session_id is not None
        } == expected_origins
        assert store.session_row("src-0000").forked_from_session_id is None
        fork = store.session_row("dst-0000")
        assert (fork.forked_from_session_id, fork.forked_through_sequence) == ("src-0000", 1)
        assert store.session_info("src-0000", "tester").fork_origin is None
        queries.clear()
        store._connection.set_trace_callback(queries.append)
        try:
            info = store.session_info("dst-0000", "tester")
        finally:
            store._connection.set_trace_callback(None)
        assert info.fork_origin == SessionForkOrigin("src-0000", 1)
        assert len(queries) == 1
        plan = store._connection.execute("EXPLAIN QUERY PLAN " + queries[0]).fetchall()
        assert any("session_events_lookup_idx" in step[-1] for step in plan)

    core = Core(
        workspace=workspace,
        state_dir=tmp_path / "core_state",
        usage_projector_factory=UsageProjector,
        trace_projector_factory=TraceProjector,
        config=ExecutionConfig(policy=ExecutionPolicy()),
        plugins=(),
        revision_id="rev-lineage",
        revision_payload={},
        auto_drain=False,
    )
    try:
        src = core.create_session("tree-root")
        core.store.commit_staged(
            src.session_id,
            expected_sequence=0,
            run_id="r-tree",
            revision_id=src.active_revision_id,
            events=(EventDraft(EventType.USER_MESSAGE, "user", "user", {"content": "turn one"}),),
            status=SessionStatus.COMPLETED,
        )
        receipt = core.rewind_session(src.session_id, before_sequence=1, new_session_id="tree-fork")
        assert receipt.session.forked_from_session_id == src.session_id
        assert receipt.session.forked_through_sequence == 0
        assert core.store.session_info("tree-fork", "tester").fork_origin == SessionForkOrigin("tree-root", 0)

        client = CoreLocalClient(core, workspace=workspace)
        by_id = {row.session_id: row for row in client.list_sessions(limit=20)}
        assert by_id["tree-root"].forked_from_session_id is None
        assert by_id["tree-root"].forked_through_sequence is None
        assert by_id["tree-fork"].forked_from_session_id == "tree-root"
        assert by_id["tree-fork"].forked_through_sequence == 0
        single = client.get_session("tree-fork")
        assert single.forked_from_session_id == "tree-root"
        assert single.forked_through_sequence == 0
    finally:
        core.close()
