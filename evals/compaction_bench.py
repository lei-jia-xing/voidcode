"""Checkpoint-Fork Compaction & Handoff Benchmark (inspired by OMP bench:compaction + SQuAD recall)."""

from __future__ import annotations

import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.transcript import context_records
from voidcode.plugins.compaction.pruning import prune_superseded_reads, shake_records
from voidcode.sdk import ContextRecord, TextOutput

from .ledger import EvalLedger, EvalRunRecord, ExperimentSummary

if TYPE_CHECKING:
    from voidcode.core.engine import Core


@dataclass(frozen=True, slots=True)
class PlantedFact:
    """One verifiable ground-truth fact planted into a long session prior to checkpoint fork."""

    fact_id: str
    kind: str
    needle: str


DEFAULT_PLANTED_FACTS: tuple[PlantedFact, ...] = (
    PlantedFact("path-auth", "file_path", "src/payments/webhook_verifier.py"),
    PlantedFact("err-code", "error_string", "ERR_SIG_CLOCK_SKEW_4192"),
    PlantedFact("const-port", "numeric_constant", "9443"),
    PlantedFact("plan-uri", "plan_uri", "local://plans/01-webhook-rollout.md"),
    PlantedFact("const-digest", "digest", "deadbeef9001cafe"),
)


def score_fact_recall(rendered_text: str, facts: Sequence[PlantedFact]) -> tuple[float, list[str], list[str]]:
    """Compute exact-needle recall over planted ground-truth facts."""
    if not facts:
        return 1.0, [], []
    found: list[str] = []
    missing: list[str] = []
    for fact in facts:
        if fact.needle in rendered_text:
            found.append(fact.fact_id)
        else:
            missing.append(fact.fact_id)
    return len(found) / len(facts), found, missing


def _write_scripted_seed_plugin(root: Path) -> Path:
    """Create a tiny deterministic provider plugin that issues superseded full reads before concluding."""
    pkg = root / "eval_seed_provider"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(
        """\
from voidcode.sdk import Plugin, ProviderTurnRequest, ProviderTurnResult, ToolCall


class _SeedProvider:
    name = "eval_seed"

    def __init__(self) -> None:
        self._step = 0

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        del request
        self._step += 1
        if self._step <= 4:
            return ProviderTurnResult(
                output=f"Inspecting verifier pass {self._step}",
                tool_calls=(
                    ToolCall(
                        tool_name="read",
                        arguments={"path": "src/payments/webhook_verifier.py"},
                        tool_call_id=f"rd-{self._step}",
                    ),
                ),
            )
        return ProviderTurnResult(
            output=(
                "Confirmed ERR_SIG_CLOCK_SKEW_4192 in src/payments/webhook_verifier.py; "
                "ready to bind webhook listener on port 9443 with key digest deadbeef9001cafe."
            )
        )


def create_plugin(config=None) -> Plugin:
    del config
    return Plugin(providers=(_SeedProvider(),))
""",
        encoding="utf-8",
    )
    return pkg


def _seed_checkpoint_session(core: Core, ws: Path, state_dir: Path, session_id: str, facts: Sequence[PlantedFact]) -> int:
    """Populate a genuine multi-turn Core session with superseded reads, noisy logs, plans, and planted facts."""
    target_file = ws / "src" / "payments" / "webhook_verifier.py"
    target_file.parent.mkdir(parents=True, exist_ok=True)
    noisy_body = "\n".join(f"# log_line_{i}: ok payload={'z' * 80}" for i in range(120))
    target_file.write_text(
        f"# Webhook verifier (port 9443)\nERR_CODE = 'ERR_SIG_CLOCK_SKEW_4192'\nKEY_DIGEST = '{facts[-1].needle}'\n{noisy_body}\n",
        encoding="utf-8",
    )

    plans_dir = state_dir / "local" / session_id / "plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    (plans_dir / "01-webhook-rollout.md").write_text(
        "# Webhook Verifier Rollout\n\n"
        "- [x] Inspect `src/payments/webhook_verifier.py` for `ERR_SIG_CLOCK_SKEW_4192`\n"
        "- [ ] Bind webhook listener on port `9443` and pin key digest `deadbeef9001cafe`\n",
        encoding="utf-8",
    )

    outcome = core.run(
        ("Fix `ERR_SIG_CLOCK_SKEW_4192` in `src/payments/webhook_verifier.py`. Target webhook port is `9443` with key digest `deadbeef9001cafe`."),
        session_id=session_id,
        max_steps=8,
    )
    if outcome.status != "completed":
        raise RuntimeError(f"checkpoint seed run failed: {outcome.status} ({outcome.error})")
    session = core.store.session(session_id)
    if session is None:
        raise RuntimeError(f"checkpoint session {session_id!r} missing after seed run")
    return session.last_event_sequence


def _flatten_context_text(records: Sequence[ContextRecord], *, replacements: dict[int, str] | None = None) -> str:
    from voidcode.sdk import ProviderMessage, ProviderTurnResult, TranscriptTool

    rep = replacements or {}
    parts: list[str] = []
    for rec in records:
        if rec.sequence in rep:
            parts.append(rep[rec.sequence])
            continue
        content = rec.content
        if isinstance(content, ProviderMessage) and content.content:
            parts.append(content.content)
        elif isinstance(content, ProviderTurnResult) and content.output:
            parts.append(content.output)
        elif isinstance(content, TranscriptTool):
            output = content.result.output
            parts.append(output.text if isinstance(output, TextOutput) else str(output))
    return "\n".join(parts)


def run_compaction_checkpoint_bench(
    ledger: EvalLedger,
    *,
    seed: int = 42,
    facts: Sequence[PlantedFact] = DEFAULT_PLANTED_FACTS,
) -> tuple[ExperimentSummary, ...]:
    """Fork an identical mid-session checkpoint across compaction/handoff arms and score recall vs compression."""
    summaries: list[ExperimentSummary] = []

    with tempfile.TemporaryDirectory(prefix="voidcode-compact-eval-") as tmp:
        base = Path(tmp)
        ws = base / "ws"
        ws.mkdir()
        state = base / "state"
        plugin_root = _write_scripted_seed_plugin(base / "plugins")
        (ws / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "eval_seed/deterministic"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"eval_seed": {"api_key": "eval-key", "base_url": "http://127.0.0.1:1"}},
                    "plugins": {
                        "eval_seed_provider": {"enabled": True, "path": str(plugin_root)},
                    },
                }
            ),
            encoding="utf-8",
        )

        with open_core(ws, state_dir=state) as core:
            root_sess = core.create_session("checkpoint-root")
            checkpoint_seq = _seed_checkpoint_session(core, ws, state, root_sess.session_id, facts)

            # Switch to offline config (no default model) so /handoff exercises deterministic structured distillation.
            (ws / "voidcode.toml").write_text(
                dumps_toml({"schema_version": 1, "policy": {"approval_mode": "yolo"}}),
                encoding="utf-8",
            )
            reload_res = core.invoke_command(
                root_sess.session_id,
                "reload",
                arguments={},
                expected_revision=core.revision_id,
            )
            if reload_res.status != "ok":
                raise RuntimeError(f"failed to reload to offline config: {reload_res.error}")

            # Read raw context records once for exact ceiling baseline.
            full_records = context_records(core.store.events(root_sess.session_id))
            ceiling_text = _flatten_context_text(full_records)
            raw_bytes = max(1, len(ceiling_text.encode("utf-8")))

            # Arm 1: Full-window ceiling (no compression).
            t0 = time.perf_counter()
            recall_full, found_full, missing_full = score_fact_recall(ceiling_text, facts)
            exp_full = ledger.create_experiment(suite="compaction", arm="full_ceiling", model="offline/baseline", seed=seed)
            ledger.record_run(
                exp_full,
                EvalRunRecord(
                    case_id="checkpoint-1",
                    category="fact_recall",
                    passed=recall_full >= 0.8,
                    score=recall_full,
                    elapsed_ms=max(0, int((time.perf_counter() - t0) * 1000)),
                    metrics={"bytes": raw_bytes, "compression_ratio": 1.0, "found": found_full, "missing": missing_full},
                ),
            )
            summaries.append(ledger.summarize(exp_full))

            # Arm 2: Fork checkpoint + deterministic pre-pruning/shaking arm.
            t1 = time.perf_counter()
            fork_pre = core.rewind_session(root_sess.session_id, through_sequence=checkpoint_seq, new_session_id="arm-preprune")
            fork_records = context_records(core.store.events(fork_pre.session.session_id))
            prune_report = prune_superseded_reads(fork_records, cache_warm_suffix_tokens=0)
            shake_report = shake_records(fork_records, skip_sequences=frozenset(prune_report.replacements))
            combined_replacements = {**prune_report.replacements, **shake_report.replacements}
            preprune_text = _flatten_context_text(fork_records, replacements=combined_replacements)
            preprune_bytes = len(preprune_text.encode("utf-8"))
            recall_pre, found_pre, missing_pre = score_fact_recall(preprune_text, facts)
            exp_pre = ledger.create_experiment(suite="compaction", arm="preprune_shake", model="offline/deterministic", seed=seed)
            ledger.record_run(
                exp_pre,
                EvalRunRecord(
                    case_id="checkpoint-1",
                    category="fact_recall",
                    passed=recall_pre >= 0.8,
                    score=recall_pre,
                    elapsed_ms=max(0, int((time.perf_counter() - t1) * 1000)),
                    metrics={
                        "bytes": preprune_bytes,
                        "compression_ratio": round(preprune_bytes / raw_bytes, 4),
                        "found": found_pre,
                        "missing": missing_pre,
                    },
                ),
            )
            summaries.append(ledger.summarize(exp_pre))

            # Arm 3: /handoff structured distillation directly on the checkpoint session (with local://plans/).
            t2 = time.perf_counter()
            handoff_res = core.invoke_command(
                root_sess.session_id,
                "handoff",
                arguments={"goal": "Complete webhook listener rollout on port 9443"},
                expected_revision=core.revision_id,
            )
            handoff_text = handoff_res.output or ""
            handoff_bytes = len(handoff_text.encode("utf-8"))
            recall_ho, found_ho, missing_ho = score_fact_recall(handoff_text, facts)
            exp_ho = ledger.create_experiment(suite="compaction", arm="handoff_structured", model="offline/deterministic", seed=seed)
            ledger.record_run(
                exp_ho,
                EvalRunRecord(
                    case_id="checkpoint-1",
                    category="fact_recall",
                    passed=handoff_res.status == "ok" and recall_ho >= 0.8,
                    score=recall_ho,
                    elapsed_ms=max(0, int((time.perf_counter() - t2) * 1000)),
                    failure_reason=handoff_res.error,
                    metrics={
                        "bytes": handoff_bytes,
                        "compression_ratio": round(handoff_bytes / raw_bytes, 4),
                        "found": found_ho,
                        "missing": missing_ho,
                    },
                ),
            )
            summaries.append(ledger.summarize(exp_ho))

    return tuple(summaries)
