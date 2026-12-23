"""CLI entry point for VoidCode's out-of-core evaluation harness (`python -m evals`)."""

from __future__ import annotations

import argparse
from pathlib import Path

from .compaction_bench import run_compaction_checkpoint_bench
from .delegation_bench import run_delegation_live_bench, run_delegation_oracle_bench
from .discovery_bench import run_discovery_live_bench, run_discovery_oracle_bench
from .edit_bench import ALL_EDIT_ARMS, ALL_EDIT_CATEGORIES, EditArm, run_edit_live_bench, run_edit_oracle_bench
from .ledger import EvalLedger, ExperimentSummary, format_summary_table


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals", description="VoidCode benchmark & eval runner.")
    parser.add_argument(
        "suite",
        choices=("edit", "compaction", "discovery", "delegation", "all", "summary"),
        help="Benchmark suite to run, or 'summary' to print recorded ledger results.",
    )
    parser.add_argument("--db", type=Path, default=Path(".evals/ledger.db"), help="SQLite ledger path.")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic fixture seed.")
    parser.add_argument("--count", type=int, default=1, help="Fixtures per edit mutation category.")
    parser.add_argument(
        "--arm",
        choices=(*ALL_EDIT_ARMS, "both", "all"),
        default="both",
        help="Edit tool arm(s) to evaluate ('both' runs edit+range_edit; 'all' runs all 5 arms).",
    )
    parser.add_argument("--offline", action="store_true", help="Run deterministic offline baseline arms only (no API calls).")
    parser.add_argument("--model", type=str, default=None, help="Optional live provider/model id (e.g. openai/gpt-4o) for live edit evals.")
    args = parser.parse_args(argv)

    with EvalLedger(args.db) as ledger:
        if args.suite == "summary":
            print(format_summary_table(ledger.list_summaries()))
            return 0

        results: list[ExperimentSummary] = []
        if args.suite in ("edit", "all"):
            arms: tuple[EditArm, ...]
            if args.arm == "both":
                arms = ("edit", "range_edit")
            elif args.arm == "all":
                arms = ALL_EDIT_ARMS
            else:
                arms = (args.arm,)
            for arm in arms:
                if args.model and not args.offline:
                    results.append(
                        run_edit_live_bench(
                            ledger,
                            model=args.model,
                            arm=arm,
                            seed=args.seed,
                            count_per_category=args.count,
                            categories=ALL_EDIT_CATEGORIES,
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
                        )
                    )

        if args.suite in ("compaction", "all"):
            results.extend(run_compaction_checkpoint_bench(ledger, seed=args.seed))

        if args.suite in ("discovery", "all"):
            if args.model and not args.offline:
                results.append(run_discovery_live_bench(ledger, model=args.model, seed=args.seed))
            else:
                results.append(run_discovery_oracle_bench(ledger, seed=args.seed))

        if args.suite in ("delegation", "all"):
            if args.model and not args.offline:
                results.append(run_delegation_live_bench(ledger, model=args.model, seed=args.seed))
            else:
                results.append(run_delegation_oracle_bench(ledger, seed=args.seed))

        print(format_summary_table(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
