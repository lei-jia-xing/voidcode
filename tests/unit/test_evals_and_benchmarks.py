"""Tests for out-of-core evals ledger, deterministic edit benchmark, and checkpoint-fork compaction benchmark."""

from __future__ import annotations

from pathlib import Path

from evals import (
    EvalLedger,
    EvalRunRecord,
    format_summary_table,
    generate_edit_cases,
    run_compaction_checkpoint_bench,
    run_delegation_oracle_bench,
    run_discovery_oracle_bench,
    run_edit_oracle_bench,
)
from evals.edit_bench import run_edit_live_bench


def test_eval_ledger_persists_experiments_runs_and_traces(tmp_path: Path) -> None:
    db = tmp_path / "ledger.db"
    with EvalLedger(db) as ledger:
        exp = ledger.create_experiment(suite="edit", arm="test-arm", model="mock/m1", seed=7, metadata={"tag": "v1"})
        r1 = ledger.record_run(
            exp,
            EvalRunRecord(
                case_id="c1",
                category="indentation",
                passed=True,
                score=1.0,
                turns=2,
                retries=0,
                input_tokens=100,
                output_tokens=20,
                cache_read_tokens=50,
                cost_usd=0.001,
                elapsed_ms=40,
                trace={"steps": [1, 2]},
            ),
        )
        ledger.record_run(
            exp,
            EvalRunRecord(
                case_id="c2",
                category="multi_hunk",
                passed=False,
                score=0.0,
                turns=4,
                retries=2,
                failure_reason="stale_edit",
            ),
        )
        summary = ledger.summarize(exp)
        assert summary.total_runs == 2
        assert summary.passed_runs == 1
        assert summary.pass_rate == 0.5
        assert summary.total_retries == 2
        assert summary.total_cache_read_tokens == 50
        assert ledger.fetch_trace(r1) == {"steps": [1, 2]}
        table = format_summary_table((summary,))
        assert "test-arm" in table and "1/2 (50%)" in table


def test_seeded_edit_benchmark_is_deterministic_and_passes_both_oracle_arms(tmp_path: Path) -> None:
    cases_a = generate_edit_cases(seed=123, count_per_category=2)
    cases_b = generate_edit_cases(seed=123, count_per_category=2)
    assert cases_a == cases_b
    assert len(cases_a) == 12

    with EvalLedger(tmp_path / "edit.db") as ledger:
        edit_summary = run_edit_oracle_bench(ledger, arm="edit", seed=42, count_per_category=1)
        range_summary = run_edit_oracle_bench(ledger, arm="range_edit", seed=42, count_per_category=1)

    assert edit_summary.total_runs == 6
    assert edit_summary.passed_runs == 6
    assert range_summary.total_runs == 6
    assert range_summary.passed_runs == 6
    # multi_hunk takes 1 fewer tool turn with range_edit than sequential single-hunk edit!
    assert range_summary.avg_turns < edit_summary.avg_turns


def test_checkpoint_fork_compaction_benchmark_scores_arms_from_same_prefix(tmp_path: Path) -> None:
    with EvalLedger(tmp_path / "compact.db") as ledger:
        summaries = run_compaction_checkpoint_bench(ledger, seed=42)

    by_arm = {s.arm: s for s in summaries}
    assert set(by_arm) == {"full_ceiling", "preprune_shake", "handoff_structured"}
    # Pre-pruning preserves planted facts while compressing superseded reads.
    assert by_arm["preprune_shake"].avg_score >= 0.8
    # /handoff structured preserves ALL 5 planted facts including local://plans/01-webhook-rollout.md!
    assert by_arm["handoff_structured"].avg_score == 1.0
    assert by_arm["handoff_structured"].passed_runs == 1


def test_bench_perf_runtime_and_file_tools_helpers_execute_cleanly() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("bench_perf", Path("scripts/bench_perf.py"))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    ft = mod._measure_file_tools()
    rt = mod._measure_sqlite_and_tui()
    assert ft["glob_src_ms"] >= 0.0
    assert ft["grep_src_ms"] >= 0.0
    assert rt["sqlite_append_500_ms"] >= 0.0
    assert rt["sqlite_tail_window_ms"] >= 0.0
    assert rt["tui_markdown_stream_40_chunks_ms"] >= 0.0


def test_edit_live_bench_records_usage_trace_and_retries(tmp_path: Path, monkeypatch) -> None:
    import json

    from tests.fixtures.core_factory import loopback_server
    from tests.provider_loopback import openai_response

    case = generate_edit_cases(seed=42, count_per_category=1, categories=("unicode_cjk",))[0]
    hunk = case.oracle_hunks[0]
    step = 0

    def handler(payload: dict[str, object], _idx: int) -> dict[str, object]:
        nonlocal step
        if payload.get("method") == "GET":
            return {"data": [{"id": "test-model"}]}
        step += 1
        if step == 1:
            return openai_response(
                message={
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "edit",
                                "arguments": json.dumps({"path": case.rel_path, "oldString": "nonexistent snippet", "newString": hunk.new_string}),
                            },
                        }
                    ],
                },
                finish="tool_calls",
                usage={"prompt_tokens": 50, "completion_tokens": 12},
            )
        if step == 2:
            return openai_response(
                message={
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call-2",
                            "type": "function",
                            "function": {
                                "name": "edit",
                                "arguments": json.dumps({"path": case.rel_path, "oldString": hunk.old_string, "newString": hunk.new_string}),
                            },
                        }
                    ],
                },
                finish="tool_calls",
                usage={"prompt_tokens": 70, "completion_tokens": 18},
            )
        return openai_response(
            message={"role": "assistant", "content": "Edited successfully."},
            finish="stop",
            usage={"prompt_tokens": 80, "completion_tokens": 10},
        )

    with loopback_server([]) as server:
        server.before_reply = handler
        monkeypatch.setenv("ENDPOINT_API_KEY", "eval-key")
        monkeypatch.setenv("ENDPOINT_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        with EvalLedger(tmp_path / "live.db") as ledger:
            summary = run_edit_live_bench(
                ledger,
                model="endpoint/test-model",
                arm="edit",
                seed=42,
                count_per_category=1,
                categories=("unicode_cjk",),
                max_steps=6,
            )

    assert summary.total_runs == 1
    assert summary.passed_runs == 1
    assert summary.avg_score == 1.0
    assert summary.total_retries == 1
    assert summary.total_input_tokens == 200
    assert summary.total_output_tokens == 40


def test_discovery_and_delegation_offline_oracle_benchmarks_pass(tmp_path: Path) -> None:
    with EvalLedger(tmp_path / "extra-evals.db") as ledger:
        discovery_summary = run_discovery_oracle_bench(ledger, seed=42)
        delegation_summary = run_delegation_oracle_bench(ledger, seed=42)

    assert discovery_summary.total_runs == 1
    assert discovery_summary.passed_runs == 1
    assert discovery_summary.avg_score == 1.0

    assert delegation_summary.total_runs == 2
    assert delegation_summary.passed_runs == 2
    assert delegation_summary.avg_score == 1.0
