"""Normalized SQLite evaluation ledger: experiments -> runs -> traces."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

_SCHEMA = """\
CREATE TABLE IF NOT EXISTS experiments (
    experiment_id TEXT PRIMARY KEY,
    suite TEXT NOT NULL,
    arm TEXT NOT NULL,
    model TEXT NOT NULL,
    seed INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    metadata_json TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS runs (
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
CREATE INDEX IF NOT EXISTS runs_experiment_idx ON runs (experiment_id, category);

CREATE TABLE IF NOT EXISTS traces (
    run_id TEXT PRIMARY KEY REFERENCES runs (run_id),
    trace_json TEXT NOT NULL
) STRICT;
"""


@dataclass(frozen=True, slots=True)
class EvalRunRecord:
    """One normalized benchmark trial outcome stored in the SQLite ledger."""

    case_id: str
    category: str
    passed: bool
    score: float
    turns: int = 0
    retries: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: float = 0.0
    elapsed_ms: int = 0
    failure_reason: str | None = None
    metrics: Mapping[str, object] | None = None
    trace: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class ExperimentSummary:
    """Aggregate summary of one benchmark experiment arm."""

    experiment_id: str
    suite: str
    arm: str
    model: str
    seed: int
    total_runs: int
    passed_runs: int
    pass_rate: float
    avg_score: float
    avg_turns: float
    total_retries: int
    total_input_tokens: int
    total_output_tokens: int
    total_cache_read_tokens: int
    total_cost_usd: float
    avg_elapsed_ms: float


class EvalLedger:
    """Persistent SQLite store for comparing harness experiments, runs, and traces."""

    def __init__(self, db_path: Path | str) -> None:
        resolved = Path(db_path)
        if str(db_path) != ":memory:":
            resolved.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(resolved), isolation_level=None)
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> EvalLedger:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def create_experiment(
        self,
        *,
        suite: str,
        arm: str,
        model: str,
        seed: int = 42,
        metadata: Mapping[str, object] | None = None,
        experiment_id: str | None = None,
    ) -> str:
        exp_id = experiment_id or f"{suite}-{arm}-{uuid4().hex[:8]}"
        self._conn.execute(
            "INSERT INTO experiments (experiment_id, suite, arm, model, seed, created_at, metadata_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (exp_id, suite, arm, model, seed, int(time.time()), json.dumps(dict(metadata or {}), ensure_ascii=False, sort_keys=True)),
        )
        return exp_id

    def record_run(self, experiment_id: str, run: EvalRunRecord) -> str:
        run_id = uuid4().hex[:12]
        metrics_json = json.dumps(dict(run.metrics or {}), ensure_ascii=False, sort_keys=True)
        self._conn.execute("BEGIN")
        try:
            self._conn.execute(
                """
                INSERT INTO runs (
                    run_id, experiment_id, case_id, category, passed, score,
                    turns, retries, input_tokens, output_tokens, cache_read_tokens,
                    cost_usd, elapsed_ms, failure_reason, metrics_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    experiment_id,
                    run.case_id,
                    run.category,
                    1 if run.passed else 0,
                    float(run.score),
                    int(run.turns),
                    int(run.retries),
                    int(run.input_tokens),
                    int(run.output_tokens),
                    int(run.cache_read_tokens),
                    float(run.cost_usd),
                    int(run.elapsed_ms),
                    run.failure_reason,
                    metrics_json,
                ),
            )
            if run.trace is not None:
                self._conn.execute(
                    "INSERT INTO traces (run_id, trace_json) VALUES (?, ?)",
                    (run_id, json.dumps(dict(run.trace), ensure_ascii=False, sort_keys=True)),
                )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return run_id

    def summarize(self, experiment_id: str) -> ExperimentSummary:
        exp = self._conn.execute(
            "SELECT experiment_id, suite, arm, model, seed FROM experiments WHERE experiment_id = ?",
            (experiment_id,),
        ).fetchone()
        if exp is None:
            raise KeyError(f"experiment not found: {experiment_id}")
        agg = self._conn.execute(
            """
            SELECT
                COUNT(*),
                COALESCE(SUM(passed), 0),
                COALESCE(AVG(score), 0.0),
                COALESCE(AVG(turns), 0.0),
                COALESCE(SUM(retries), 0),
                COALESCE(SUM(input_tokens), 0),
                COALESCE(SUM(output_tokens), 0),
                COALESCE(SUM(cache_read_tokens), 0),
                COALESCE(SUM(cost_usd), 0.0),
                COALESCE(AVG(elapsed_ms), 0.0)
            FROM runs WHERE experiment_id = ?
            """,
            (experiment_id,),
        ).fetchone()
        assert agg is not None
        total = int(agg[0])
        passed = int(agg[1])
        return ExperimentSummary(
            experiment_id=str(exp[0]),
            suite=str(exp[1]),
            arm=str(exp[2]),
            model=str(exp[3]),
            seed=int(exp[4]),
            total_runs=total,
            passed_runs=passed,
            pass_rate=(passed / total) if total else 0.0,
            avg_score=float(agg[2]),
            avg_turns=float(agg[3]),
            total_retries=int(agg[4]),
            total_input_tokens=int(agg[5]),
            total_output_tokens=int(agg[6]),
            total_cache_read_tokens=int(agg[7]),
            total_cost_usd=float(agg[8]),
            avg_elapsed_ms=float(agg[9]),
        )

    def list_summaries(self, *, suite: str | None = None) -> tuple[ExperimentSummary, ...]:
        if suite is not None:
            rows = self._conn.execute(
                "SELECT experiment_id FROM experiments WHERE suite = ? ORDER BY created_at DESC, experiment_id",
                (suite,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT experiment_id FROM experiments ORDER BY created_at DESC, experiment_id",
            ).fetchall()
        return tuple(self.summarize(str(row[0])) for row in rows)

    def fetch_trace(self, run_id: str) -> dict[str, object] | None:
        row = self._conn.execute("SELECT trace_json FROM traces WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        loaded = json.loads(str(row[0]))
        return loaded if isinstance(loaded, dict) else None


def format_summary_table(summaries: Sequence[ExperimentSummary]) -> str:
    """Render a compact Markdown comparison table across experiment arms."""
    if not summaries:
        return "(no experiments recorded)"
    header = "| Experiment | Suite | Arm | Model | Pass | Score | Turns | Retries | Tokens (in/out/cache) | Avg ms |"
    sep = "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"
    lines = [header, sep]
    for item in summaries:
        pass_col = f"{item.passed_runs}/{item.total_runs} ({item.pass_rate * 100:.0f}%)"
        tok_col = f"{item.total_input_tokens}/{item.total_output_tokens}/{item.total_cache_read_tokens}"
        lines.append(
            f"| `{item.experiment_id}` | {item.suite} | {item.arm} | `{item.model}` | "
            f"{pass_col} | {item.avg_score:.3f} | {item.avg_turns:.1f} | {item.total_retries} | "
            f"{tok_col} | {item.avg_elapsed_ms:.1f} |"
        )
    return "\n".join(lines)
