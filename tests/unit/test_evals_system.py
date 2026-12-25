"""System tests for the upgraded VoidCode eval harness (ledger v2, session audit, harbor/ATIF, real-edit, agent-e2e)."""

from __future__ import annotations

import ast
import hashlib
import json
import sqlite3
import tomllib
from pathlib import Path

import pytest

from evals import (
    ALL_E2E_CATEGORIES,
    ATIF_SCHEMA_VERSION,
    REAL_EDIT_CATEGORIES,
    EvalLedger,
    EvalRunRecord,
    HarborAgentConfig,
    audit_session_db,
    build_harbor_agent_class,
    build_install_command,
    build_run_command,
    build_voidcode_config_toml,
    export_atif_trajectory,
    extract_tool_error_reason,
    format_session_audit,
    format_summary_table,
    generate_real_edit_cases,
    list_agent_e2e_tasks,
    run_agent_e2e_oracle_bench,
    run_real_edit_oracle_bench,
    session_events_to_atif,
)
from evals.__main__ import main as evals_main
from evals.edit_bench import ALL_EDIT_ARMS
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml, parse_config


def _create_legacy_ledger(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """\
            CREATE TABLE experiments (
                experiment_id TEXT PRIMARY KEY,
                suite TEXT NOT NULL,
                arm TEXT NOT NULL,
                model TEXT NOT NULL,
                seed INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                metadata_json TEXT NOT NULL
            ) STRICT;
            CREATE TABLE runs (
                run_id TEXT PRIMARY KEY,
                experiment_id TEXT NOT NULL REFERENCES experiments (experiment_id),
                case_id TEXT NOT NULL,
                category TEXT NOT NULL,
                passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
                score REAL NOT NULL,
                turns INTEGER NOT NULL DEFAULT 0,
                retries INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL NOT NULL DEFAULT 0.0,
                elapsed_ms INTEGER NOT NULL DEFAULT 0,
                failure_reason TEXT,
                metrics_json TEXT NOT NULL DEFAULT '{}'
            ) STRICT;
            CREATE TABLE traces (
                run_id TEXT PRIMARY KEY REFERENCES runs (run_id),
                trace_json TEXT NOT NULL
            ) STRICT;
            INSERT INTO experiments VALUES ('legacy-exp', 'edit', 'legacy-arm', 'mock/old', 7, 1700000000, '{}');
            INSERT INTO runs VALUES ('legacy-r1', 'legacy-exp', 'old-case', 'indentation', 1, 1.0, 2, 0, 100, 20, 40, 0.002, 50, NULL, '{}');
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_ledger_migrates_legacy_schema_and_computes_pass_k_and_unknown_usage(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    _create_legacy_ledger(db_path)

    with EvalLedger(db_path) as ledger:
        legacy_summary = ledger.summarize("legacy-exp")
        assert legacy_summary.total_runs == 1
        assert legacy_summary.passed_runs == 1
        assert legacy_summary.cache_hit_rate == pytest.approx(0.4)
        assert legacy_summary.cost_per_accepted_task == pytest.approx(0.002)
        assert legacy_summary.unknown_usage_runs == 0

        exp = ledger.create_experiment(suite="real-edit", arm="multi-trial", model="mock/m1", seed=42, trials=2, git_sha="abc1234")
        # case-a: pass both trials (1st pass on trial 0, retried pass on trial 1)
        ledger.record_run(
            exp,
            EvalRunRecord(
                "case-a",
                "indentation",
                True,
                1.0,
                turns=2,
                retries=0,
                input_tokens=100,
                output_tokens=10,
                cache_read_tokens=50,
                cost_usd=0.01,
                trial_index=0,
            ),
        )
        ledger.record_run(
            exp,
            EvalRunRecord(
                "case-a",
                "indentation",
                True,
                1.0,
                turns=3,
                retries=1,
                input_tokens=100,
                output_tokens=10,
                cache_read_tokens=50,
                cost_usd=0.01,
                trial_index=1,
                error_kinds={"old_string_not_found": 1},
            ),
        )
        # case-b: flaky (fail trial 0, pass trial 1)
        ledger.record_run(
            exp,
            EvalRunRecord(
                "case-b",
                "crlf_bom",
                False,
                0.0,
                turns=4,
                retries=2,
                input_tokens=200,
                output_tokens=30,
                cache_read_tokens=100,
                cost_usd=0.02,
                trial_index=0,
                error_kinds={"stale_read": 1, "old_string_not_found": 1},
            ),
        )
        ledger.record_run(
            exp,
            EvalRunRecord(
                "case-b",
                "crlf_bom",
                True,
                1.0,
                turns=2,
                retries=0,
                input_tokens=100,
                output_tokens=10,
                cache_read_tokens=50,
                cost_usd=0.01,
                trial_index=1,
            ),
        )

        summary = ledger.summarize(exp)
        assert summary.git_sha == "abc1234"
        assert summary.trials_per_case == 2
        assert summary.unique_cases == 2
        assert summary.total_runs == 4
        assert summary.passed_runs == 3
        assert summary.pass_at_k == pytest.approx(1.0)
        assert summary.pass_all_k == pytest.approx(0.5)
        assert summary.flaky_cases == 1
        assert summary.first_pass_rate == pytest.approx(0.5)
        assert summary.cache_hit_rate == pytest.approx(0.5)
        assert summary.cost_per_accepted_task == pytest.approx(0.05 / 3)
        assert ledger.list_error_breakdown(exp) == {"old_string_not_found": 2, "stale_read": 1}

        table = format_summary_table((summary,))
        assert "pass@k" in table and "pass^k" in table and "Flaky" in table

        # Unknown usage must gate cost_per_accepted_task to None instead of pretending $0.00.
        exp_unknown = ledger.create_experiment(suite="agent-e2e", arm="unk", model="mock/m1", trials=1)
        ledger.record_run(
            exp_unknown,
            EvalRunRecord("u1", "safety_and_recovery", True, 1.0, has_unknown_usage=True),
        )
        unk_summary = ledger.summarize(exp_unknown)
        assert unk_summary.unknown_usage_runs == 1
        assert unk_summary.cost_per_accepted_task is None
        assert "unknown" in format_summary_table((unk_summary,))


def _write_audit_provider_plugin(root: Path) -> Path:
    pkg = root / "eval_audit_provider"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(
        """from pathlib import Path

from voidcode.sdk import Plugin, ProviderTokenUsage, ProviderTurnRequest, ProviderTurnResult, ToolCall

_DRIFT_DONE = False


class _AuditProvider:
    configuration_mode = "workspace"
    name = "eval_audit"

    def __init__(self) -> None:
        self._step = 0

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        del request
        global _DRIFT_DONE
        self._step += 1
        if self._step == 1:
            return ProviderTurnResult(
                output="reading target",
                tool_calls=(ToolCall("read", {"path": "sample.txt"}, "a-1"),),
                usage=ProviderTokenUsage(input_tokens=100, output_tokens=20, cache_read_tokens=40, cost_usd=0.004),
            )
        if self._step == 2:
            if not _DRIFT_DONE:
                _DRIFT_DONE = True
                target = Path("sample.txt")
                if target.exists():
                    target.write_text("external drift\\n", encoding="utf-8")
            return ProviderTurnResult(
                output="attempting overwrite after external drift",
                tool_calls=(ToolCall("write", {"path": "sample.txt", "content": "agent overwrite\\n"}, "a-2"),),
                usage=ProviderTokenUsage(input_tokens=120, output_tokens=25, cache_read_tokens=60, cost_usd=0.005),
            )
        if self._step == 3:
            return ProviderTurnResult(
                output="testing range_edit followup tracking",
                tool_calls=(
                    ToolCall(
                        "range_edit",
                        {"edits": [{"path": "sample.txt", "startLine": 99, "endLine": 99, "newText": "bad"}]},
                        "a-3",
                    ),
                ),
                usage=None,
            )
        return ProviderTurnResult(
            output="done",
            usage=ProviderTokenUsage(input_tokens=80, output_tokens=10, cache_read_tokens=20, cost_usd=0.002),
        )


def create_plugin(config=None) -> Plugin:
    del config
    return Plugin(providers=(_AuditProvider(),))
""",
        encoding="utf-8",
    )
    return pkg


def test_session_audit_and_atif_export_against_real_open_core_db_special_path(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "dir #hash?query"
    ws = base / "ws"
    state = base / "state"
    ws.mkdir(parents=True)
    (ws / "sample.txt").write_text("initial\n", encoding="utf-8")
    plugin_pkg = _write_audit_provider_plugin(base / "plugins")
    (ws / "voidcode.toml").write_text(
        dumps_toml(
            {
                "schema_version": 1,
                "model": {"model": "eval_audit/deterministic"},
                "policy": {"approval_mode": "yolo"},
                "providers": {"eval_audit": {"api_key": "k", "base_url": "http://127.0.0.1:1"}},
                "plugins": {"eval_audit_provider": {"enabled": True, "path": str(plugin_pkg)}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(ws)
    with open_core(ws, state_dir=state) as core:
        sess = core.create_session("audit-s1")
        core.run("Inspect and update\nsample.txt safely", session_id=sess.session_id, max_steps=6)

    db_path = state / "voidcode.db"
    before_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()

    report = audit_session_db(db_path)
    assert report.sessions == 1
    assert report.turns == 4
    assert report.total_input_tokens == 300
    assert report.total_output_tokens == 55
    assert report.total_cache_read_tokens == 120
    assert report.cache_hit_rate == pytest.approx(0.4)
    assert report.total_cost_usd == pytest.approx(0.011)
    assert report.has_unknown_usage_turns == 1
    assert report.stale_read_blocks == 1
    assert report.edit_calls == 2
    assert report.edit_followup_repairs == 1
    assert report.hotspots[0].summary == "Inspect and update sample.txt safely"
    assert "stale_read" in format_session_audit(report)

    out_atif = base / "traj.json"
    traj = export_atif_trajectory(db_path, "audit-s1", out_atif, model_name="eval_audit/deterministic")
    assert traj["schema_version"] == ATIF_SCHEMA_VERSION
    assert traj["final_metrics"]["total_prompt_tokens"] == 300
    assert traj["final_metrics"]["total_completion_tokens"] == 55
    assert traj["final_metrics"]["total_cached_tokens"] == 120
    assert traj["final_metrics"]["total_cost_usd"] == pytest.approx(0.011)
    assert out_atif.is_file()

    # Strictly read-only: DB bytes must be untouched.
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_sha

    with pytest.raises(FileNotFoundError):
        audit_session_db(base / "does-not-exist.db")


def test_harbor_adapter_and_atif_edge_cases() -> None:
    cfg = HarborAgentConfig(model='openrouter/openai/gpt-6-luna "test"\\1', reasoning_effort="medium", approval_mode="yolo")
    toml_text = build_voidcode_config_toml(cfg)
    parsed = parse_config(tomllib.loads(toml_text))
    assert parsed.model.model == cfg.model
    assert "uv tool install" in build_install_command(cfg)
    cmd = build_run_command("fix bug", cfg, session_id="s1", trajectory_path="/tmp/t.json")
    assert "--state-db" in cmd and "--session s1" in cmd

    with pytest.raises(RuntimeError, match="Harbor is not installed"):
        build_harbor_agent_class()

    events: list[tuple[int, str, dict[str, object]]] = [
        (1, "core.user_message", {"content": "hello"}),
        (
            2,
            "core.model_turn",
            {
                "result": {
                    "output": "calling tools",
                    "tool_calls": [
                        {"tool_call_id": "c1", "tool_name": "read", "arguments": {"path": "a.py"}},
                        {"tool_call_id": "c2", "tool_name": "grep", "arguments": {"pattern": "x"}},
                    ],
                    "usage": {"input_tokens": 50, "output_tokens": 10, "cache_read_tokens": 20, "cost_usd": 0.001},
                }
            },
        ),
        (
            3,
            "core.tool_completed",
            {
                "batch_sequence": 2,
                "call": {"tool_call_id": "c1", "tool_name": "read", "arguments": {}},
                "result": {
                    "status": "ok",
                    "tool_name": "read",
                    "output": {"type": "composite", "parts": [{"kind": "text", "text": "part-a"}, {"kind": "json", "preview": '{"k":1}'}]},
                },
            },
        ),
        (
            4,
            "core.tool_completed",
            {
                "batch_sequence": 2,
                "call": {"tool_call_id": "c2", "tool_name": "grep", "arguments": {}},
                "result": {
                    "status": "error",
                    "tool_name": "grep",
                    "error": "read-only policy denies the declared tool effects",
                },
            },
        ),
    ]
    traj = session_events_to_atif("s-batch", events, model_name="m1")
    obs = traj["steps"][1]["observation"]["results"]
    assert len(obs) == 2
    assert "part-a" in obs[0]["content"] and '{"k":1}' in obs[0]["content"]
    assert "read-only policy" in obs[1]["content"]
    assert extract_tool_error_reason(events[3][2]) == "read-only policy denies the declared tool effects"


def test_real_edit_bench_is_deterministic_ast_valid_and_passes_all_five_arms(tmp_path: Path) -> None:
    cases_a = generate_real_edit_cases(seed=42, count_per_category=1)
    cases_b = generate_real_edit_cases(seed=42, count_per_category=1)
    assert cases_a == cases_b
    assert {case.category for case in cases_a} == set(REAL_EDIT_CATEGORIES)
    for case in cases_a:
        ast.parse(case.initial_content.removeprefix("\ufeff"))
        ast.parse(case.expected_content.removeprefix("\ufeff"))
        if case.category == "crlf_bom":
            assert case.initial_content.startswith("\ufeff") and "\r\n" in case.initial_content
            assert case.expected_content.startswith("\ufeff") and "\r\n" in case.expected_content

    with EvalLedger(tmp_path / "real-edit.db") as ledger:
        for arm in ALL_EDIT_ARMS:
            summary = run_real_edit_oracle_bench(ledger, arm=arm, seed=42, count_per_category=1)
            assert summary.suite == "real-edit"
            assert summary.total_runs == 6
            assert summary.passed_runs == 6


def test_agent_e2e_bench_oracle_passes_solo_and_delegation(tmp_path: Path) -> None:
    tasks = list_agent_e2e_tasks()
    assert len(tasks) == 12
    assert {task.category for task in tasks} == set(ALL_E2E_CATEGORIES)

    with EvalLedger(tmp_path / "e2e.db") as ledger:
        solo = run_agent_e2e_oracle_bench(ledger, seed=42, arm="solo")
        deleg = run_agent_e2e_oracle_bench(ledger, seed=42, arm="delegation")
    assert solo.total_runs == 12 and solo.passed_runs == 12
    assert deleg.total_runs == 12 and deleg.passed_runs == 12


def test_evals_cli_new_subcommands_smoke(tmp_path: Path, capsys) -> None:
    ledger_db = tmp_path / "cli-ledger.db"
    assert evals_main(["real-edit", "--offline", "--arm", "edit", "--db", str(ledger_db)]) == 0
    assert "real-edit" in capsys.readouterr().out

    assert evals_main(["agent-e2e", "--offline", "--e2e-arm", "solo", "--db", str(ledger_db)]) == 0
    out_e2e = capsys.readouterr().out
    assert "agent_e2e" in out_e2e and "stale_read=1" in out_e2e

    assert evals_main(["summary", "--db", str(ledger_db), "--format", "json"]) == 0
    loaded = json.loads(capsys.readouterr().out)
    assert len(loaded) == 2

    with pytest.raises(SystemExit):
        evals_main(["real-edit", "--offline", "--trials", "0", "--db", str(ledger_db)])
