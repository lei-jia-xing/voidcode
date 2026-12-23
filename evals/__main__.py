"""CLI entry point for VoidCode's out-of-core evaluation harness (`python -m evals`)."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from .agent_e2e_bench import ALL_E2E_CATEGORIES, run_agent_e2e_live_bench, run_agent_e2e_oracle_bench
from .compaction_bench import run_compaction_checkpoint_bench
from .delegation_bench import run_delegation_live_bench, run_delegation_oracle_bench
from .discovery_bench import run_discovery_live_bench, run_discovery_oracle_bench
from .edit_bench import ALL_EDIT_ARMS, ALL_EDIT_CATEGORIES, EditArm, run_edit_live_bench, run_edit_oracle_bench
from .harbor_agent import export_atif_trajectory
from .ledger import EvalLedger, ExperimentSummary, format_summary_table
from .real_edit_bench import REAL_EDIT_CATEGORIES, run_real_edit_live_bench, run_real_edit_oracle_bench
from .session_audit import audit_session_db, format_session_audit


def _resolve_edit_arms(raw_arm: str) -> tuple[EditArm, ...]:
    if raw_arm == "both":
        return ("edit", "range_edit")
    if raw_arm == "all":
        return ALL_EDIT_ARMS
    for candidate in ALL_EDIT_ARMS:
        if candidate == raw_arm:
            return (candidate,)
    raise ValueError(f"unsupported edit arm: {raw_arm}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals", description="VoidCode benchmark & eval runner.")
    parser.add_argument(
        "suite",
        choices=(
            "edit",
            "real-edit",
            "agent-e2e",
            "compaction",
            "discovery",
            "delegation",
            "all",
            "audit",
            "export-atif",
            "summary",
        ),
        help="Benchmark suite or diagnostic command to run.",
    )
    parser.add_argument("--db", type=Path, default=Path(".evals/ledger.db"), help="SQLite eval ledger path.")
    parser.add_argument("--state-db", type=Path, default=None, help="Path to a VoidCode voidcode.db (for audit / export-atif).")
    parser.add_argument("--session", type=str, default=None, help="Session ID to export (for export-atif).")
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON output path (for export-atif).")
    parser.add_argument("--model", type=str, default=None, help="Optional live provider/model id (e.g. openrouter/openai/gpt-6-luna).")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic fixture seed.")
    parser.add_argument("--count", type=int, default=1, help="Fixtures per edit mutation category.")
    parser.add_argument("--trials", type=int, default=1, help="Trials per case for live/oracle pass@k & pass^k metrics.")
    parser.add_argument("--max-steps", type=int, default=24, help="Maximum steps per agent-e2e task run.")
    parser.add_argument(
        "--arm",
        choices=(*ALL_EDIT_ARMS, "both", "all"),
        default="both",
        help="Edit tool arm(s) to evaluate ('both' runs edit+range_edit; 'all' runs all 5 arms).",
    )
    parser.add_argument(
        "--e2e-arm",
        choices=("solo", "delegation"),
        default="solo",
        help="Execution arm for agent-e2e delegation_vs_solo tasks.",
    )
    parser.add_argument("--limit-sessions", type=int, default=None, help="Maximum recent sessions to scan (for audit).")
    parser.add_argument("--format", choices=("text", "json"), default="text", dest="output_format", help="Output format for audit/summary.")
    parser.add_argument("--offline", action="store_true", help="Run deterministic offline baseline arms only (no API calls).")
    args = parser.parse_args(argv)

    if args.trials < 1:
        parser.error("--trials must be >= 1")
    if args.count < 1:
        parser.error("--count must be >= 1")
    if args.max_steps < 1:
        parser.error("--max-steps must be >= 1")

    if args.suite == "audit":
        if args.state_db is None:
            parser.error("--state-db is required for 'audit'")
        report = audit_session_db(args.state_db, limit_sessions=args.limit_sessions)
        if args.output_format == "json":
            print(json.dumps(report.as_payload(), ensure_ascii=False, indent=2))
        else:
            print(format_session_audit(report))
        return 0

    if args.suite == "export-atif":
        if args.state_db is None:
            parser.error("--state-db is required for 'export-atif'")
        if not args.session:
            parser.error("--session is required for 'export-atif'")
        trajectory = export_atif_trajectory(args.state_db, args.session, args.out, model_name=args.model or "")
        if args.out is None:
            print(json.dumps(trajectory, ensure_ascii=False, indent=2))
        else:
            print(f"wrote ATIF trajectory ({trajectory['final_metrics']['total_steps']} steps) to {args.out}")
        return 0

    with EvalLedger(args.db) as ledger:
        if args.suite == "summary":
            summaries = ledger.list_summaries()
            if args.output_format == "json":
                print(json.dumps([asdict(item) for item in summaries], ensure_ascii=False, indent=2))
            else:
                print(format_summary_table(summaries))
            return 0

        results: list[ExperimentSummary] = []
        arms = _resolve_edit_arms(args.arm)
        is_live = bool(args.model and not args.offline)

        if args.suite in ("edit", "all"):
            for arm in arms:
                if is_live:
                    results.append(
                        run_edit_live_bench(
                            ledger,
                            model=args.model,
                            arm=arm,
                            seed=args.seed,
                            count_per_category=args.count,
                            categories=ALL_EDIT_CATEGORIES,
                            trials=args.trials,
                        )
                    )
                else:
                    results.append(
                        run_edit_oracle_bench(
                            ledger,
                            arm=arm,
                            seed=args.seed,
                            count_per_category=args.count,
                            categories=ALL_EDIT_CATEGORIES,
                            trials=args.trials,
                        )
                    )

        if args.suite in ("real-edit", "all"):
            for arm in arms:
                if is_live:
                    results.append(
                        run_real_edit_live_bench(
                            ledger,
                            model=args.model,
                            arm=arm,
                            seed=args.seed,
                            count_per_category=args.count,
                            categories=REAL_EDIT_CATEGORIES,
                            trials=args.trials,
                        )
                    )
                else:
                    results.append(
                        run_real_edit_oracle_bench(
                            ledger,
                            arm=arm,
                            seed=args.seed,
                            count_per_category=args.count,
                            categories=REAL_EDIT_CATEGORIES,
                        )
                    )

        if args.suite in ("agent-e2e", "all"):
            if is_live:
                results.append(
                    run_agent_e2e_live_bench(
                        ledger,
                        model=args.model,
                        seed=args.seed,
                        categories=ALL_E2E_CATEGORIES,
                        arm=args.e2e_arm,
                        trials=args.trials,
                        max_steps=args.max_steps,
                    )
                )
            else:
                results.append(
                    run_agent_e2e_oracle_bench(
                        ledger,
                        seed=args.seed,
                        categories=ALL_E2E_CATEGORIES,
                        arm=args.e2e_arm,
                    )
                )

        if args.suite in ("compaction", "all"):
            results.extend(run_compaction_checkpoint_bench(ledger, seed=args.seed))

        if args.suite in ("discovery", "all"):
            if is_live:
                results.append(run_discovery_live_bench(ledger, model=args.model, seed=args.seed))
            else:
                results.append(run_discovery_oracle_bench(ledger, seed=args.seed))

        if args.suite in ("delegation", "all"):
            if is_live:
                results.append(run_delegation_live_bench(ledger, model=args.model, seed=args.seed))
            else:
                results.append(run_delegation_oracle_bench(ledger, seed=args.seed))

        if args.output_format == "json":
            print(json.dumps([asdict(item) for item in results], ensure_ascii=False, indent=2))
        else:
            print(format_summary_table(results))
            for item in results:
                breakdown = ledger.list_error_breakdown(item.experiment_id)
                if breakdown:
                    rendered = ", ".join(f"{reason}={count}" for reason, count in breakdown.items())
                    print(f"- errors `{item.experiment_id}`: {rendered}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
