"""Normalized SQLite evaluation ledger: experiments -> runs -> traces with pass@k / pass^k."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from collections import Counter, defaultdict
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
    metadata_json TEXT NOT NULL,
    git_sha TEXT NOT NULL DEFAULT '',
    trials INTEGER NOT NULL DEFAULT 1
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
    metrics_json TEXT NOT NULL DEFAULT '{}',
    trial_index INTEGER NOT NULL DEFAULT 0,
    first_pass_ok INTEGER NOT NULL DEFAULT 0 CHECK (first_pass_ok IN (0, 1)),
    has_unknown_usage INTEGER NOT NULL DEFAULT 0 CHECK (has_unknown_usage IN (0, 1)),
    error_kinds_json TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS runs_experiment_idx ON runs (experiment_id, category);

CREATE TABLE IF NOT EXISTS traces (
    run_id TEXT PRIMARY KEY REFERENCES runs (run_id),
    trace_json TEXT NOT NULL
) STRICT;
"""

_EXPERIMENT_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("git_sha", "ALTER TABLE experiments ADD COLUMN git_sha TEXT NOT NULL DEFAULT ''"),
    ("trials", "ALTER TABLE experiments ADD COLUMN trials INTEGER NOT NULL DEFAULT 1"),
)

_RUN_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("trial_index", "ALTER TABLE runs ADD COLUMN trial_index INTEGER NOT NULL DEFAULT 0"),
    ("first_pass_ok", "ALTER TABLE runs ADD COLUMN first_pass_ok INTEGER NOT NULL DEFAULT 0 CHECK (first_pass_ok IN (0, 1))"),
    ("has_unknown_usage", "ALTER TABLE runs ADD COLUMN has_unknown_usage INTEGER NOT NULL DEFAULT 0 CHECK (has_unknown_usage IN (0, 1))"),
    ("error_kinds_json", "ALTER TABLE runs ADD COLUMN error_kinds_json TEXT NOT NULL DEFAULT '{}'"),
)


def current_git_sha(cwd: Path | None = None) -> str:
    """Return short HEAD SHA when running inside a git checkout, else empty string."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _ensure_columns(conn: sqlite3.Connection, table: str, migrations: Sequence[tuple[str, str]]) -> None:
    existing = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for column, ddl in migrations:
        if column not in existing:
            conn.execute(ddl)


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
    trial_index: int = 0
    first_pass_ok: bool | None = None
    has_unknown_usage: bool = False
    error_kinds: Mapping[str, int] | None = None


@dataclass(frozen=True, slots=True)
class ExperimentSummary:
    """Aggregate summary of one benchmark experiment arm across cases and trials."""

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
    git_sha: str = ""
    trials_per_case: int = 1
    unique_cases: int = 0
    pass_at_k: float = 0.0
    pass_all_k: float = 0.0
    flaky_cases: int = 0
    first_pass_rate: float = 0.0
    cache_hit_rate: float = 0.0
    cost_per_accepted_task: float | None = None
    unknown_usage_runs: int = 0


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
        _ensure_columns(self._conn, "experiments", _EXPERIMENT_MIGRATIONS)
        _ensure_columns(self._conn, "runs", _RUN_MIGRATIONS)
        self._conn.execute("CREATE INDEX IF NOT EXISTS runs_case_idx ON runs (experiment_id, case_id, trial_index)")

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
        trials: int = 1,
        git_sha: str | None = None,
        metadata: Mapping[str, object] | None = None,
        experiment_id: str | None = None,
    ) -> str:
        if trials < 1:
            raise ValueError("trials must be >= 1")
        exp_id = experiment_id or f"{suite}-{arm}-{uuid4().hex[:8]}"
        sha = current_git_sha() if git_sha is None else git_sha
        self._conn.execute(
            """
            INSERT INTO experiments (experiment_id, suite, arm, model, seed, created_at, metadata_json, git_sha, trials)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                exp_id,
                suite,
                arm,
                model,
                seed,
                int(time.time()),
                json.dumps(dict(metadata or {}), ensure_ascii=False, sort_keys=True),
                sha,
                int(trials),
            ),
        )
        return exp_id

    def record_run(self, experiment_id: str, run: EvalRunRecord) -> str:
        run_id = uuid4().hex[:12]
        metrics_json = json.dumps(dict(run.metrics or {}), ensure_ascii=False, sort_keys=True)
        error_kinds_json = json.dumps(dict(run.error_kinds or {}), ensure_ascii=False, sort_keys=True)
        first_pass = (run.passed and run.retries == 0) if run.first_pass_ok is None else run.first_pass_ok
        self._conn.execute("BEGIN")
        try:
            self._conn.execute(
                """
                INSERT INTO runs (
                    run_id, experiment_id, case_id, category, passed, score,
                    turns, retries, input_tokens, output_tokens, cache_read_tokens,
                    cost_usd, elapsed_ms, failure_reason, metrics_json,
                    trial_index, first_pass_ok, has_unknown_usage, error_kinds_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    int(run.trial_index),
                    1 if first_pass else 0,
                    1 if run.has_unknown_usage else 0,
                    error_kinds_json,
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
            "SELECT experiment_id, suite, arm, model, seed, git_sha, trials FROM experiments WHERE experiment_id = ?",
            (experiment_id,),
        ).fetchone()
        if exp is None:
            raise KeyError(f"experiment not found: {experiment_id}")
        rows = self._conn.execute(
            """
            SELECT case_id, passed, score, turns, retries, input_tokens, output_tokens,
                   cache_read_tokens, cost_usd, elapsed_ms, first_pass_ok, has_unknown_usage
            FROM runs WHERE experiment_id = ?
            """,
            (experiment_id,),
        ).fetchall()
        total = len(rows)
        passed = sum(int(row[1]) for row in rows)
        avg_score = (sum(float(row[2]) for row in rows) / total) if total else 0.0
        avg_turns = (sum(int(row[3]) for row in rows) / total) if total else 0.0
        total_retries = sum(int(row[4]) for row in rows)
        total_in = sum(int(row[5]) for row in rows)
        total_out = sum(int(row[6]) for row in rows)
        total_cache = sum(int(row[7]) for row in rows)
        total_cost = sum(float(row[8]) for row in rows)
        avg_ms = (sum(int(row[9]) for row in rows) / total) if total else 0.0
        first_pass_ok = sum(int(row[10]) for row in rows)
        unknown_usage_runs = sum(int(row[11]) for row in rows)

        by_case: dict[str, list[bool]] = defaultdict(list)
        for row in rows:
            by_case[str(row[0])].append(bool(row[1]))
        unique_cases = len(by_case)
        any_passed = sum(1 for outcomes in by_case.values() if any(outcomes))
        all_passed = sum(1 for outcomes in by_case.values() if all(outcomes))
        flaky_cases = sum(1 for outcomes in by_case.values() if any(outcomes) and not all(outcomes))
        # ``input_tokens`` is inclusive of ``cache_read_tokens`` per ProviderTokenUsage.
        cache_hit = (total_cache / total_in) if total_in > 0 else 0.0
        cost_per_ok = (total_cost / passed) if (passed > 0 and total_cost > 0.0 and unknown_usage_runs == 0) else None

        return ExperimentSummary(
            experiment_id=str(exp[0]),
            suite=str(exp[1]),
            arm=str(exp[2]),
            model=str(exp[3]),
            seed=int(exp[4]),
            total_runs=total,
            passed_runs=passed,
            pass_rate=(passed / total) if total else 0.0,
            avg_score=avg_score,
            avg_turns=avg_turns,
            total_retries=total_retries,
            total_input_tokens=total_in,
            total_output_tokens=total_out,
            total_cache_read_tokens=total_cache,
            total_cost_usd=total_cost,
            avg_elapsed_ms=avg_ms,
            git_sha=str(exp[5]),
            trials_per_case=max(1, int(exp[6])),
            unique_cases=unique_cases,
            pass_at_k=(any_passed / unique_cases) if unique_cases else 0.0,
            pass_all_k=(all_passed / unique_cases) if unique_cases else 0.0,
            flaky_cases=flaky_cases,
            first_pass_rate=(first_pass_ok / total) if total else 0.0,
            cache_hit_rate=cache_hit,
            cost_per_accepted_task=cost_per_ok,
            unknown_usage_runs=unknown_usage_runs,
        )

    def list_error_breakdown(self, experiment_id: str) -> dict[str, int]:
        """Aggregate recorded tool/run error kinds across all trials of an experiment."""
        counts: Counter[str] = Counter()
        for (raw,) in self._conn.execute("SELECT error_kinds_json FROM runs WHERE experiment_id = ?", (experiment_id,)).fetchall():
            loaded = json.loads(str(raw))
            if isinstance(loaded, dict):
                for key, value in loaded.items():
                    if isinstance(key, str) and isinstance(value, int) and not isinstance(value, bool):
                        counts[key] += value
        return dict(counts.most_common())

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
    show_k = any(item.trials_per_case > 1 or item.flaky_cases > 0 for item in summaries)
    if show_k:
        header = (
            "| Experiment | Suite | Arm | Model | Pass | pass@k | pass^k | Flaky "
            "| 1st | Cache | $/OK | Turns | Retries | Tokens (in/out/cache) | Avg ms |"
        )
        sep = "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
    else:
        header = "| Experiment | Suite | Arm | Model | Pass | 1st | Cache | $/OK | Score | Turns | Retries | Tokens (in/out/cache) | Avg ms |"
        sep = "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
    lines = [header, sep]
    for item in summaries:
        pass_col = f"{item.passed_runs}/{item.total_runs} ({item.pass_rate * 100:.0f}%)"
        first_col = f"{item.first_pass_rate * 100:.0f}%"
        cache_col = f"{item.cache_hit_rate * 100:.0f}%" if item.total_input_tokens else "-"
        cost_col = (
            f"${item.cost_per_accepted_task:.4f}" if item.cost_per_accepted_task is not None else ("unknown" if item.unknown_usage_runs > 0 else "-")
        )
        tok_col = f"{item.total_input_tokens}/{item.total_output_tokens}/{item.total_cache_read_tokens}"
        if item.unknown_usage_runs > 0:
            tok_col = f"{tok_col} (?)"
        if show_k:
            lines.append(
                f"| `{item.experiment_id}` | {item.suite} | {item.arm} | `{item.model}` | "
                f"{pass_col} | {item.pass_at_k * 100:.0f}% | {item.pass_all_k * 100:.0f}% | {item.flaky_cases} | "
                f"{first_col} | {cache_col} | {cost_col} | {item.avg_turns:.1f} | {item.total_retries} | "
                f"{tok_col} | {item.avg_elapsed_ms:.1f} |"
            )
        else:
            lines.append(
                f"| `{item.experiment_id}` | {item.suite} | {item.arm} | `{item.model}` | "
                f"{pass_col} | {first_col} | {cache_col} | {cost_col} | {item.avg_score:.3f} | "
                f"{item.avg_turns:.1f} | {item.total_retries} | {tok_col} | {item.avg_elapsed_ms:.1f} |"
            )
    return "\n".join(lines)
