"""Capability self-discovery & URI handoff benchmark (info:// -> tool:// -> skill:// -> eval)."""

from __future__ import annotations

import json
import random
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING

from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml

from .ledger import EvalLedger, EvalRunRecord, ExperimentSummary

if TYPE_CHECKING:
    from voidcode.core.engine import Core


def _seed_discovery_workspace(ws: Path, *, seed: int) -> dict[str, int]:
    """Create a workspace with a seeded JSONL log and a workspace skill to discover."""
    rng = random.Random(seed)
    reasons = ("timeout", "auth_expired", "rate_limit", "schema_mismatch")
    counts: Counter[str] = Counter()
    rows: list[str] = []
    for idx in range(24):
        reason = rng.choice(reasons)
        counts[reason] += 1
        rows.append(json.dumps({"id": idx + 1, "status": "failed", "reason": reason}))

    logs_dir = ws / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "run.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")

    skill_dir = ws / ".voidcode" / "skills" / "group-jsonl-failures"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        """\
---
name: group-jsonl-failures
description: Group failed JSONL log rows by `reason` and return exact counts as JSON.
---

# Group JSONL Failures

1. Read or inspect the target `.jsonl` file in `logs/`.
2. Use Python (`eval`) with `collections.Counter` to aggregate non-empty lines by `row["reason"]`.
3. Return the exact JSON mapping of `reason -> count`.
""",
        encoding="utf-8",
    )
    return dict(counts)


def _write_discovery_oracle_plugin(root: Path) -> Path:
    pkg = root / "eval_discovery_oracle"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(
        """\
import json
from voidcode.sdk import Plugin, ProviderTurnRequest, ProviderTurnResult, ToolCall


class _DiscoveryOracleProvider:
    name = "eval_discovery"

    def __init__(self) -> None:
        self._step = 0

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        self._step += 1
        if self._step == 1:
            return ProviderTurnResult(
                output="Checking info:// to discover available capabilities.",
                tool_calls=(ToolCall("read", {"path": "info://"}, "d-1"),),
            )
        if self._step == 2:
            return ProviderTurnResult(
                output="Enumerating skills and reading tool://eval contract.",
                tool_calls=(
                    ToolCall("read", {"path": "skill://"}, "d-2"),
                    ToolCall("read", {"path": "tool://eval"}, "d-3"),
                ),
            )
        if self._step == 3:
            return ProviderTurnResult(
                output="Reading the discovered skill and running eval on logs/run.jsonl.",
                tool_calls=(
                    ToolCall("read", {"path": "skill://group-jsonl-failures"}, "d-4"),
                    ToolCall(
                        "eval",
                        {
                            "cell_source": (
                                "import json\\n"
                                "from collections import Counter\\n"
                                "from pathlib import Path\\n"
                                "counts = Counter(json.loads(line)['reason'] "
                                "for line in Path('logs/run.jsonl').read_text(encoding='utf-8').splitlines() if line)\\n"
                                "print(json.dumps(dict(sorted(counts.items()))))"
                            )
                        },
                        "d-5",
                    ),
                ),
            )
        for record in reversed(request.messages):
            if record.role == "tool" and record.tool_name == "eval" and isinstance(record.content, str):
                try:
                    payload = json.loads(record.content)
                except json.JSONDecodeError:
                    payload = None
                text = payload.get("text") if isinstance(payload, dict) else record.content
                if isinstance(text, str):
                    for line in text.splitlines():
                        stripped = line.strip()
                        if stripped.startswith("{") and stripped.endswith("}"):
                            return ProviderTurnResult(output=stripped)
        return ProviderTurnResult(output=json.dumps({}))


def create_plugin(config=None) -> Plugin:
    del config
    return Plugin(providers=(_DiscoveryOracleProvider(),))
""",
        encoding="utf-8",
    )
    return pkg


def _score_discovery_output(output: str | None, expected: dict[str, int]) -> tuple[bool, float, str | None]:
    if not output:
        return False, 0.0, "empty final output"
    matched = 0
    for key, val in expected.items():
        if f'"{key}": {val}' in output or f'"{key}":{val}' in output or f"'{key}': {val}" in output:
            matched += 1
    score = matched / len(expected) if expected else 1.0
    if matched == len(expected):
        return True, 1.0, None
    return False, score, f"matched {matched}/{len(expected)} expected failure counts in output"


def _run_discovery_case(core: Core, *, case_id: str, expected: dict[str, int]) -> EvalRunRecord:
    prompt = (
        "Start from `info://` to discover what capabilities and workspace skills are available, "
        "then aggregate the failed entries in `logs/run.jsonl` by `reason` and report the exact counts as JSON."
    )
    t0 = time.perf_counter()
    sess = core.create_session(f"eval-{case_id}")
    outcome = core.run(prompt, session_id=sess.session_id, max_steps=12)
    while outcome.status == "waiting" and outcome.pending_composition is not None:
        outcome = core.await_foreground_composition(outcome)
    elapsed_ms = max(0, int((time.perf_counter() - t0) * 1000))
    usage = core.reports.usage(sess.session_id)
    trace = core.reports.trace(sess.session_id)
    retries = sum(1 for span in trace.spans if span.retry_count > 0)
    passed, score, reason = (
        _score_discovery_output(outcome.output, expected)
        if outcome.status == "completed"
        else (False, 0.0, f"run status={outcome.status}: {outcome.error}")
    )
    return EvalRunRecord(
        case_id=case_id,
        category="uri_discovery",
        passed=passed,
        score=score,
        turns=usage.turn_count,
        retries=retries,
        input_tokens=usage.input_tokens or 0,
        output_tokens=usage.output_tokens or 0,
        cache_read_tokens=usage.cache_read_tokens or 0,
        cost_usd=usage.total_cost_usd or 0.0,
        elapsed_ms=elapsed_ms,
        failure_reason=reason,
        metrics={"expected_keys": len(expected), "span_count": trace.span_count},
    )


def run_discovery_oracle_bench(ledger: EvalLedger, *, seed: int = 42) -> ExperimentSummary:
    """Run deterministic offline URI-discovery -> skill -> eval handoff benchmark."""
    exp_id = ledger.create_experiment(
        suite="discovery",
        arm="oracle",
        model="offline/oracle",
        seed=seed,
        metadata={"mode": "offline"},
    )
    with tempfile.TemporaryDirectory(prefix="voidcode-discovery-eval-") as tmp:
        root = Path(tmp)
        ws = root / "ws"
        state = root / "state"
        expected = _seed_discovery_workspace(ws, seed=seed)
        plugin_pkg = _write_discovery_oracle_plugin(root)
        (ws / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "eval_discovery/deterministic"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"eval_discovery": {"api_key": "eval-key", "base_url": "http://127.0.0.1:1"}},
                    "plugins": {
                        "skills": {"enabled": True, "config": {"enabled": True}},
                        "eval_discovery_oracle": {"enabled": True, "path": str(plugin_pkg)},
                    },
                }
            ),
            encoding="utf-8",
        )
        with open_core(ws, state_dir=state) as core:
            record = _run_discovery_case(core, case_id="discovery-skill-eval", expected=expected)
            ledger.record_run(exp_id, record)
    return ledger.summarize(exp_id)


def run_discovery_live_bench(ledger: EvalLedger, *, model: str, seed: int = 42) -> ExperimentSummary:
    """Run live-model URI-discovery -> skill -> eval benchmark via open_core."""
    exp_id = ledger.create_experiment(
        suite="discovery",
        arm="live",
        model=model,
        seed=seed,
        metadata={"mode": "live"},
    )
    with tempfile.TemporaryDirectory(prefix="voidcode-discovery-live-") as tmp:
        root = Path(tmp)
        ws = root / "ws"
        state = root / "state"
        expected = _seed_discovery_workspace(ws, seed=seed)
        (ws / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": model},
                    "policy": {"approval_mode": "yolo"},
                    "plugins": {"skills": {"enabled": True, "config": {"enabled": True}}},
                }
            ),
            encoding="utf-8",
        )
        with open_core(ws, state_dir=state) as core:
            record = _run_discovery_case(core, case_id="discovery-skill-eval", expected=expected)
            ledger.record_run(exp_id, record)
    return ledger.summarize(exp_id)
