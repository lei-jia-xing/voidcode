"""Subagent delegation, isolated git worktree merge, and conflict:// inspection benchmark."""

from __future__ import annotations

import subprocess
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from voidcode.bootstrap import open_core
from voidcode.capabilities.worktrees import bind_worktree_child, create_worktree, load_conflict_worktree, merge_worktree, remove_worktree
from voidcode.config import dumps_toml

from .ledger import EvalLedger, EvalRunRecord, ExperimentSummary

if TYPE_CHECKING:
    from voidcode.core.engine import Core


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_bench_repo(ws: Path) -> None:
    ws.mkdir(parents=True, exist_ok=True)
    _git(ws, "init")
    _git(ws, "config", "user.name", "Eval User")
    _git(ws, "config", "user.email", "eval@example.com")
    (ws / "module_a.py").write_text("VALUE_A = 1\n", encoding="utf-8")
    (ws / "module_b.py").write_text("VALUE_B = 1\n", encoding="utf-8")
    (ws / "shared.py").write_text("SHARED = 'base'\n", encoding="utf-8")
    _git(ws, "add", "module_a.py", "module_b.py", "shared.py")
    _git(ws, "commit", "-m", "initial")


def _write_delegation_oracle_plugin(root: Path) -> Path:
    pkg = root / "eval_delegation_oracle"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(
        """\
import json
from voidcode.sdk import Plugin, ProviderTurnRequest, ProviderTurnResult, ToolCall


class _DelegationOracleProvider:
    name = "eval_delegation"

    def __init__(self) -> None:
        self._parent_step = 0

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        prompt_text = "\\n".join(str(m.content) for m in request.messages if m.role == "user")
        if "ISOLATED_TASK_A" in prompt_text:
            for msg in reversed(request.messages):
                if msg.role == "tool" and msg.tool_name == "edit":
                    return ProviderTurnResult(output="Updated module_a.py in isolated worktree.")
            return ProviderTurnResult(
                output="Editing module_a.py",
                tool_calls=(
                    ToolCall(
                        "edit",
                        {"path": "module_a.py", "oldString": "VALUE_A = 1", "newString": "VALUE_A = 42"},
                        "ca-1",
                    ),
                ),
            )
        if "ISOLATED_TASK_B" in prompt_text:
            for msg in reversed(request.messages):
                if msg.role == "tool" and msg.tool_name == "edit":
                    return ProviderTurnResult(output="Updated module_b.py in isolated worktree.")
            return ProviderTurnResult(
                output="Editing module_b.py",
                tool_calls=(
                    ToolCall(
                        "edit",
                        {"path": "module_b.py", "oldString": "VALUE_B = 1", "newString": "VALUE_B = 99"},
                        "cb-1",
                    ),
                ),
            )

        self._parent_step += 1
        if "DISJOINT_MERGE_CASE" in prompt_text:
            if self._parent_step == 1:
                return ProviderTurnResult(
                    output="Dispatching disjoint parallel isolated tasks.",
                    tool_calls=(
                        ToolCall(
                            "task_batch",
                            {
                                "tasks": [
                                    {"prompt": "ISOLATED_TASK_A", "label": "task-a", "isolate": True},
                                    {"prompt": "ISOLATED_TASK_B", "label": "task-b", "isolate": True},
                                ],
                            },
                            "pb-1",
                        ),
                    ),
                )
            last_tool = next((m for m in reversed(request.messages) if m.role == "tool"), None)
            if self._parent_step == 2 or (
                last_tool is not None
                and last_tool.tool_name == "wait"
                and isinstance(last_tool.content, str)
                and "0 current child run(s) remain pending" not in last_tool.content
            ):
                return ProviderTurnResult(
                    output="Waiting for isolated children to merge back.",
                    tool_calls=(ToolCall("wait", {}, f"pb-{self._parent_step}"),),
                )
            return ProviderTurnResult(output="Disjoint parallel worktrees merged.")

        if "CONFLICT_INSPECT_CASE" in prompt_text:
            if self._parent_step == 1:
                return ProviderTurnResult(
                    output="Enumerating conflict:// resources.",
                    tool_calls=(ToolCall("glob", {"pattern": "*", "path": "conflict://"}, "pc-1"),),
                )
            if self._parent_step == 2:
                for msg in reversed(request.messages):
                    if msg.role == "tool" and msg.tool_name == "glob" and isinstance(msg.content, str):
                        try:
                            payload = json.loads(msg.content)
                        except json.JSONDecodeError:
                            payload = None
                        candidates: list[str] = []
                        if isinstance(payload, dict):
                            raw_matches = payload.get("matches")
                            if isinstance(raw_matches, list):
                                candidates.extend(str(item) for item in raw_matches)
                            raw_text = payload.get("text")
                            if isinstance(raw_text, str):
                                candidates.extend(raw_text.splitlines())
                        else:
                            candidates.extend(msg.content.splitlines())
                        for match in candidates:
                            cleaned = match.strip()
                            if cleaned.startswith("conflict://") and cleaned.endswith("shared.py"):
                                return ProviderTurnResult(
                                    output="Reading conflict:// file view.",
                                    tool_calls=(ToolCall("read", {"path": cleaned}, "pc-2"),),
                                )
            return ProviderTurnResult(output=json.dumps({"conflict_inspected": True}))

        return ProviderTurnResult(output="Done")


def create_plugin(config=None) -> Plugin:
    del config
    return Plugin(providers=(_DelegationOracleProvider(),))
""",
        encoding="utf-8",
    )
    return pkg


def _tree_usage(core: Core, root_session_id: str) -> tuple[int, int, int, int, float]:
    """Sum turns, token buckets, and cost across root and spawned descendant sessions."""
    pending = [root_session_id]
    seen: set[str] = set()
    turns = 0
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    cost_usd = 0.0
    while pending:
        sid = pending.pop()
        if sid in seen:
            continue
        seen.add(sid)
        report = core.reports.usage(sid)
        turns += report.turn_count
        input_tokens += report.input_tokens or 0
        output_tokens += report.output_tokens or 0
        cache_read_tokens += report.cache_read_tokens or 0
        cost_usd += report.total_cost_usd or 0.0
        for ev in core.store.events_by_types(sid, ("core.child_spawned",)):
            child_id = ev.payload.get("child_session_id")
            if isinstance(child_id, str) and child_id and child_id not in seen:
                pending.append(child_id)
    return turns, input_tokens, output_tokens, cache_read_tokens, cost_usd


def _run_disjoint_case(core: Core, ws: Path) -> EvalRunRecord:
    t0 = time.perf_counter()
    sess = core.create_session("eval-worktree-disjoint")
    outcome = core.run(
        (
            "DISJOINT_MERGE_CASE: Run two parallel isolated subagents to update "
            "module_a.py (VALUE_A = 42) and module_b.py (VALUE_B = 99), then wait and merge."
        ),
        session_id=sess.session_id,
        max_steps=8,
    )
    elapsed_ms = max(0, int((time.perf_counter() - t0) * 1000))
    turns, input_tokens, output_tokens, cache_read_tokens, cost_usd = _tree_usage(core, sess.session_id)
    trace = core.reports.trace(sess.session_id)
    retries = sum(1 for span in trace.spans if span.retry_count > 0)
    a_ok = "VALUE_A = 42" in (ws / "module_a.py").read_text(encoding="utf-8")
    b_ok = "VALUE_B = 99" in (ws / "module_b.py").read_text(encoding="utf-8")
    passed = outcome.status == "completed" and a_ok and b_ok
    reason = None if passed else f"status={outcome.status}, a_ok={a_ok}, b_ok={b_ok}, error={outcome.error}"
    return EvalRunRecord(
        case_id="worktree-disjoint-merge",
        category="disjoint_merge",
        passed=passed,
        score=1.0 if passed else (0.5 if a_ok or b_ok else 0.0),
        turns=turns,
        retries=retries,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cost_usd=cost_usd,
        elapsed_ms=elapsed_ms,
        failure_reason=reason,
    )


def _run_conflict_case(core: Core, ws: Path) -> EvalRunRecord:
    wt = create_worktree(ws, worktree_id="eval-wt-conflict")
    bind_worktree_child(wt, "eval-child")
    (wt.worktree_path / "shared.py").write_text("SHARED = 'child'\n", encoding="utf-8")
    (ws / "shared.py").write_text("SHARED = 'parent'\n", encoding="utf-8")
    _git(ws, "add", "shared.py")
    _git(ws, "commit", "-m", "parent conflicting edit")
    merge_res = merge_worktree(wt)
    assert merge_res.clean is False

    try:
        t0 = time.perf_counter()
        sess = core.create_session("eval-worktree-conflict")
        outcome = core.run(
            "CONFLICT_INSPECT_CASE: Inspect active conflict:// resources and read the conflicted shared.py entry.",
            session_id=sess.session_id,
            max_steps=8,
        )
        elapsed_ms = max(0, int((time.perf_counter() - t0) * 1000))
        usage = core.reports.usage(sess.session_id)
        trace = core.reports.trace(sess.session_id)
        retries = sum(1 for span in trace.spans if span.retry_count > 0)
        events = core.store.events(sess.session_id)
        read_conflict = False
        for ev in events:
            if ev.event_type != "core.tool_completed":
                continue
            call = ev.payload.get("call")
            result = ev.payload.get("result")
            if not isinstance(call, Mapping) or not isinstance(result, Mapping):
                continue
            args = call.get("arguments")
            if (
                call.get("tool_name") == "read"
                and isinstance(args, Mapping)
                and str(args.get("path", "")).startswith("conflict://")
                and result.get("status") == "ok"
            ):
                read_conflict = True
                break
        passed = outcome.status == "completed" and read_conflict
        reason = None if passed else f"status={outcome.status}, read_conflict={read_conflict}, error={outcome.error}"
        return EvalRunRecord(
            case_id="worktree-conflict-reader",
            category="conflict_inspection",
            passed=passed,
            score=1.0 if passed else 0.0,
            turns=usage.turn_count,
            retries=retries,
            input_tokens=usage.input_tokens or 0,
            output_tokens=usage.output_tokens or 0,
            cache_read_tokens=usage.cache_read_tokens or 0,
            cost_usd=usage.total_cost_usd or 0.0,
            elapsed_ms=elapsed_ms,
            failure_reason=reason,
        )
    finally:
        preserved = load_conflict_worktree(ws, "eval-wt-conflict")
        if preserved is not None:
            remove_worktree(preserved)


def run_delegation_oracle_bench(ledger: EvalLedger, *, seed: int = 42) -> ExperimentSummary:
    """Run deterministic offline subagent worktree merge + conflict:// inspection benchmark."""
    exp_id = ledger.create_experiment(
        suite="delegation",
        arm="oracle",
        model="offline/oracle",
        seed=seed,
        metadata={"mode": "offline"},
    )
    with tempfile.TemporaryDirectory(prefix="voidcode-delegation-eval-") as tmp:
        root = Path(tmp)
        plugin_pkg = _write_delegation_oracle_plugin(root)

        ws1 = root / "ws1"
        state1 = root / "state1"
        _init_bench_repo(ws1)
        (ws1 / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "eval_delegation/deterministic"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"eval_delegation": {"api_key": "eval-key", "base_url": "http://127.0.0.1:1"}},
                    "plugins": {"eval_delegation_oracle": {"enabled": True, "path": str(plugin_pkg)}},
                }
            ),
            encoding="utf-8",
        )
        with open_core(ws1, state_dir=state1) as core1:
            ledger.record_run(exp_id, _run_disjoint_case(core1, ws1))

        ws2 = root / "ws2"
        state2 = root / "state2"
        _init_bench_repo(ws2)
        (ws2 / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "eval_delegation/deterministic"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"eval_delegation": {"api_key": "eval-key", "base_url": "http://127.0.0.1:1"}},
                    "plugins": {"eval_delegation_oracle": {"enabled": True, "path": str(plugin_pkg)}},
                }
            ),
            encoding="utf-8",
        )
        with open_core(ws2, state_dir=state2) as core2:
            ledger.record_run(exp_id, _run_conflict_case(core2, ws2))

    return ledger.summarize(exp_id)


def run_delegation_live_bench(ledger: EvalLedger, *, model: str, seed: int = 42) -> ExperimentSummary:
    """Run live-model parallel isolated subagent delegation benchmark."""
    exp_id = ledger.create_experiment(
        suite="delegation",
        arm="live",
        model=model,
        seed=seed,
        metadata={"mode": "live"},
    )
    with tempfile.TemporaryDirectory(prefix="voidcode-delegation-live-") as tmp:
        root = Path(tmp)
        ws = root / "ws"
        state = root / "state"
        _init_bench_repo(ws)
        (ws / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": model},
                    "policy": {"approval_mode": "yolo"},
                }
            ),
            encoding="utf-8",
        )
        with open_core(ws, state_dir=state) as core:
            ledger.record_run(exp_id, _run_disjoint_case(core, ws))
    return ledger.summarize(exp_id)
