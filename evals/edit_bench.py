"""Deterministic seeded Python/TypeScript Edit Mutation Benchmark (inspired by OMP edit-bench)."""

from __future__ import annotations

import hashlib
import json
import random
import tempfile
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from voidcode.sdk.trace import TraceSpan

from ._edit_arms import write_eval_arm_plugin
from .ledger import EvalLedger, EvalRunRecord, ExperimentSummary

EditArm = Literal["edit", "range_edit", "range_edit_numbered", "snapshot_tag", "apply_patch"]

ALL_EDIT_ARMS: tuple[EditArm, ...] = (
    "edit",
    "range_edit",
    "range_edit_numbered",
    "snapshot_tag",
    "apply_patch",
)

EditCategory = Literal[
    "indentation",
    "duplicate_block",
    "long_file_local",
    "multi_hunk",
    "unicode_cjk",
    "trailing_whitespace",
]

ALL_EDIT_CATEGORIES: tuple[EditCategory, ...] = (
    "indentation",
    "duplicate_block",
    "long_file_local",
    "multi_hunk",
    "unicode_cjk",
    "trailing_whitespace",
)


@dataclass(frozen=True, slots=True)
class EditHunk:
    """Exact oracle edit operation (both search/replace and 1-based line range)."""

    old_string: str
    new_string: str
    start_line: int
    end_line: int


@dataclass(frozen=True, slots=True)
class EditCase:
    """One deterministic seeded edit fixture with verifiable expected target text."""

    case_id: str
    category: EditCategory
    language: Literal["python", "typescript"]
    rel_path: str
    initial_content: str
    expected_content: str
    instruction: str
    oracle_hunks: tuple[EditHunk, ...]


def _make_indentation_case(rng: random.Random, idx: int) -> EditCase:
    factor = rng.randint(2, 9)
    old_block = f"\t\tif value > 0:\n\t\t\treturn value * {factor}\n"
    new_block = f"\t\tif value >= 0:\n\t\t\treturn (value + 1) * {factor}\n"
    initial = f"export function scale(values: number[]): number[] {{\n\treturn values.map((value) => {{\n{old_block}\t\treturn 0;\n\t}});\n}}\n"
    expected = initial.replace(old_block, new_block, 1)
    return EditCase(
        case_id=f"indent-{idx}",
        category="indentation",
        language="typescript",
        rel_path="src/scale.ts",
        initial_content=initial,
        expected_content=expected,
        instruction=(f"In `src/scale.ts`, preserve tab indentation and change `if value > 0` to `if value >= 0` returning `(value + 1) * {factor}`."),
        oracle_hunks=(EditHunk(old_string=old_block, new_string=new_block, start_line=3, end_line=4),),
    )


def _make_duplicate_block_case(rng: random.Random, idx: int) -> EditCase:
    limit_new = rng.randint(20, 95)
    target_old = '    if count > 10:\n        return "high"\n'
    target_new = f'    if count > {limit_new}:\n        return "high"\n'
    initial = (
        "def classify_primary(count: int) -> str:\n"
        "    if count > 10:\n"
        '        return "high"\n'
        '    return "low"\n\n'
        "def classify_secondary(count: int) -> str:\n"
        "    if count > 10:\n"
        '        return "high"\n'
        '    return "low"\n'
    )
    ctx_old = f"def classify_secondary(count: int) -> str:\n{target_old}"
    ctx_new = f"def classify_secondary(count: int) -> str:\n{target_new}"
    expected = initial.replace(ctx_old, ctx_new, 1)
    return EditCase(
        case_id=f"dup-{idx}",
        category="duplicate_block",
        language="python",
        rel_path="src/classify.py",
        initial_content=initial,
        expected_content=expected,
        instruction=f"In `src/classify.py`, change the threshold inside `classify_secondary` ONLY from `10` to `{limit_new}`.",
        oracle_hunks=(EditHunk(old_string=ctx_old, new_string=ctx_new, start_line=6, end_line=8),),
    )


def _make_long_file_case(rng: random.Random, idx: int) -> EditCase:
    target_idx = rng.randint(140, 220)
    new_val = rng.randint(1000, 9999)
    lines = [f"def helper_{i}(x: int) -> int:\n    return x + {i}\n" for i in range(1, 260)]
    old_chunk = f"def helper_{target_idx}(x: int) -> int:\n    return x + {target_idx}\n"
    new_chunk = f"def helper_{target_idx}(x: int) -> int:\n    return (x * 2) + {new_val}\n"
    initial = "\n".join(lines) + "\n"
    expected = initial.replace(old_chunk, new_chunk, 1)
    start_line = (target_idx - 1) * 3 + 1
    return EditCase(
        case_id=f"long-{idx}",
        category="long_file_local",
        language="python",
        rel_path="src/helpers.py",
        initial_content=initial,
        expected_content=expected,
        instruction=f"In `src/helpers.py`, update `helper_{target_idx}` to return `(x * 2) + {new_val}`.",
        oracle_hunks=(EditHunk(old_string=old_chunk, new_string=new_chunk, start_line=start_line, end_line=start_line + 1),),
    )


def _make_multi_hunk_case(rng: random.Random, idx: int) -> EditCase:
    port = rng.randint(7000, 9000)
    retries = rng.randint(3, 8)
    h1_old = "DEFAULT_PORT = 8080\n"
    h1_new = f"DEFAULT_PORT = {port}\n"
    h2_old = "MAX_RETRIES = 2\n"
    h2_new = f"MAX_RETRIES = {retries}\n"
    initial = f"{h1_old}HOST = '127.0.0.1'\n\ndef endpoint() -> str:\n    return f'{{HOST}}:{{DEFAULT_PORT}}'\n\n{h2_old}TIMEOUT_SECONDS = 15\n"
    expected = initial.replace(h1_old, h1_new, 1).replace(h2_old, h2_new, 1)
    return EditCase(
        case_id=f"multi-{idx}",
        category="multi_hunk",
        language="python",
        rel_path="src/settings.py",
        initial_content=initial,
        expected_content=expected,
        instruction=f"In `src/settings.py`, update `DEFAULT_PORT` to `{port}` and `MAX_RETRIES` to `{retries}`.",
        oracle_hunks=(
            EditHunk(old_string=h1_old, new_string=h1_new, start_line=1, end_line=1),
            EditHunk(old_string=h2_old, new_string=h2_new, start_line=7, end_line=7),
        ),
    )


def _make_unicode_cjk_case(rng: random.Random, idx: int) -> EditCase:
    code = rng.randint(100, 999)
    old_line = '    return "状态：待处理"\n'
    new_line = f'    return "状态：已完成-{code}"\n'
    initial = f"# 中文模块注释：验证 UTF-8 编辑稳定性\ndef status_banner() -> str:\n{old_line}"
    expected = initial.replace(old_line, new_line, 1)
    return EditCase(
        case_id=f"cjk-{idx}",
        category="unicode_cjk",
        language="python",
        rel_path="src/i18n_banner.py",
        initial_content=initial,
        expected_content=expected,
        instruction=f'In `src/i18n_banner.py`, change the return string to `"状态：已完成-{code}"`.',
        oracle_hunks=(EditHunk(old_string=old_line, new_string=new_line, start_line=3, end_line=3),),
    )


def _make_trailing_ws_case(rng: random.Random, idx: int) -> EditCase:
    tag = f"v{rng.randint(2, 9)}"
    old_block = "export const VERSION = 'v1';   \nexport const STABLE = false;\n"
    new_block = f"export const VERSION = '{tag}';\nexport const STABLE = true;\n"
    initial = f"// Banner header\n{old_block}"
    expected = initial.replace(old_block, new_block, 1)
    return EditCase(
        case_id=f"ws-{idx}",
        category="trailing_whitespace",
        language="typescript",
        rel_path="src/version.ts",
        initial_content=initial,
        expected_content=expected,
        instruction=f"In `src/version.ts`, set `VERSION` to `'{tag}'` (removing trailing spaces) and `STABLE` to `true`.",
        oracle_hunks=(EditHunk(old_string=old_block, new_string=new_block, start_line=2, end_line=3),),
    )


_GENERATORS = {
    "indentation": _make_indentation_case,
    "duplicate_block": _make_duplicate_block_case,
    "long_file_local": _make_long_file_case,
    "multi_hunk": _make_multi_hunk_case,
    "unicode_cjk": _make_unicode_cjk_case,
    "trailing_whitespace": _make_trailing_ws_case,
}


def generate_edit_cases(
    *,
    seed: int = 42,
    count_per_category: int = 1,
    categories: Sequence[EditCategory] = ALL_EDIT_CATEGORIES,
) -> tuple[EditCase, ...]:
    """Deterministically generate categorized Python/TypeScript edit mutation fixtures."""
    rng = random.Random(seed)
    cases: list[EditCase] = []
    for category in categories:
        gen = _GENERATORS[category]
        for idx in range(1, count_per_category + 1):
            cases.append(gen(rng, idx))
    return tuple(cases)


def verify_edit_case(workspace: Path, case: EditCase) -> tuple[bool, str | None]:
    """Verify the mutated file matches expected content byte-for-byte."""
    target = workspace / case.rel_path
    if not target.is_file():
        return False, "target_missing"
    actual = target.read_text(encoding="utf-8")
    if actual == case.expected_content:
        return True, None
    return False, "content_mismatch"


def _iter_spans(spans: Sequence[TraceSpan]) -> Iterator[TraceSpan]:
    """Depth-first walk over hierarchical trace spans."""
    for span in spans:
        yield span
        yield from _iter_spans(span.children)


def _arm_plugins(plugins_root: Path, arm: EditArm) -> dict[str, dict[str, object]]:
    if arm in ("snapshot_tag", "apply_patch"):
        plugin_id, pkg = write_eval_arm_plugin(plugins_root, arm)
        return {plugin_id: {"enabled": True, "path": str(pkg)}}
    return {}


def _arm_tool_hint(arm: EditArm) -> str:
    if arm == "range_edit":
        return "Use `range_edit` (check `tool://range_edit` if needed)"
    if arm == "range_edit_numbered":
        return (
            "Read the target file with `read(path=..., line_numbers=True)`, then apply whole-line edits using "
            "`range_edit` (check `tool://range_edit` if needed; no hashes)"
        )
    if arm == "snapshot_tag":
        return (
            "Use `tagged_read` to inspect the file with its `[path#4HEX]` snapshot tag, then apply edits with "
            "`tag_edit` (`PUT N.=M:` / `PUT <N:` / `PUT >N:` / `CUT N.=M`). Do not use `edit` or `range_edit`"
        )
    if arm == "apply_patch":
        return (
            "Use `read` to inspect the file, then apply edits with `apply_patch` using a "
            "`*** Begin Patch` / `*** Update File: <path>` / `@@` / `-old` / `+new` / `*** End Patch` patch. "
            "Do not use `edit` or `range_edit`"
        )
    return "Use `edit`"


def _oracle_steps(case: EditCase, arm: EditArm) -> list[dict[str, object]]:
    if arm == "snapshot_tag":
        tag = hashlib.sha256(case.initial_content.encode("utf-8")).hexdigest()[:4].upper()
        lines = [f"[{case.rel_path}#{tag}]"]
        for hunk in case.oracle_hunks:
            lines.append(f"PUT {hunk.start_line}.={hunk.end_line}:")
            for new_line in hunk.new_string.removesuffix("\n").split("\n"):
                lines.append(f"+{new_line}")
        return [
            {"tool": "tagged_read", "arguments": {"path": case.rel_path}},
            {"tool": "tag_edit", "arguments": {"input": "\n".join(lines) + "\n"}},
        ]

    if arm == "apply_patch":
        patch_lines = ["*** Begin Patch", f"*** Update File: {case.rel_path}"]
        for hunk in case.oracle_hunks:
            patch_lines.append("@@")
            for old_line in hunk.old_string.removesuffix("\n").split("\n"):
                patch_lines.append(f"-{old_line}")
            for new_line in hunk.new_string.removesuffix("\n").split("\n"):
                patch_lines.append(f"+{new_line}")
        patch_lines.append("*** End Patch")
        return [
            {"tool": "read", "arguments": {"path": case.rel_path}},
            {"tool": "apply_patch", "arguments": {"patch": "\n".join(patch_lines) + "\n"}},
        ]

    steps: list[dict[str, object]] = [{"tool": "read", "arguments": {"path": case.rel_path}}]
    if arm == "edit":
        for hunk in case.oracle_hunks:
            steps.append(
                {
                    "tool": "edit",
                    "arguments": {
                        "path": case.rel_path,
                        "oldString": hunk.old_string,
                        "newString": hunk.new_string,
                    },
                }
            )
    else:
        # Both `range_edit` and `range_edit_numbered` mutate via `range_edit`; the oracle omits
        # `line_numbers=True` on `read` so it stays green regardless of read-schema merge order.
        file_edits = [
            {
                "path": case.rel_path,
                "startLine": hunk.start_line,
                "endLine": hunk.end_line,
                "newText": hunk.new_string.rstrip("\n"),
            }
            for hunk in case.oracle_hunks
        ]
        steps.append({"tool": "range_edit", "arguments": {"edits": file_edits}})
    return steps


def _write_oracle_provider_plugin(root: Path, plan_path: Path) -> Path:
    """Create a deterministic offline provider plugin that replays per-session oracle tool calls."""
    pkg = root / "eval_oracle_provider"
    pkg.mkdir(parents=True, exist_ok=True)
    plan_literal = json.dumps(str(plan_path))
    (pkg / "__init__.py").write_text(
        f"""\
import json
from pathlib import Path

from voidcode.sdk import Plugin, ProviderTurnRequest, ProviderTurnResult, ToolCall

_PLAN_PATH = Path({plan_literal})


class _OracleProvider:
    name = "eval_oracle"

    def __init__(self) -> None:
        self._steps_by_session: dict[str, int] = {{}}

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        del request
        plan = json.loads(_PLAN_PATH.read_text(encoding="utf-8"))
        steps = plan.get("steps", [])
        key = str(plan.get("case_id", "default"))
        index = self._steps_by_session.get(key, 0)
        self._steps_by_session[key] = index + 1
        if index < len(steps):
            step = steps[index]
            return ProviderTurnResult(
                output="",
                tool_calls=(
                    ToolCall(
                        tool_name=str(step["tool"]),
                        arguments=dict(step["arguments"]),
                        tool_call_id=f"oracle-{{key}}-{{index + 1}}",
                    ),
                ),
            )
        return ProviderTurnResult(output="oracle edit complete")


def create_plugin(config=None) -> Plugin:
    del config
    return Plugin(providers=(_OracleProvider(),))
""",
        encoding="utf-8",
    )
    return pkg


def _record_core_trial(
    ledger: EvalLedger,
    *,
    exp_id: str,
    ws: Path,
    case: EditCase,
    session_id: str,
    run_status: str,
    run_error: str | None,
    usage_turn_count: int,
    usage_input_tokens: int | None,
    usage_output_tokens: int | None,
    usage_cache_read_tokens: int | None,
    usage_total_cost_usd: float | None,
    usage_has_unknown: bool = False,
    spans: Sequence[TraceSpan],
    span_count: int,
    truncated_results: int,
    elapsed_ms: int,
) -> None:
    passed, verify_err = verify_edit_case(ws, case)
    failed_tools = sum(1 for span in _iter_spans(spans) if span.kind == "tool" and span.status == "failed")
    if passed:
        failure_reason = None
    elif run_error:
        failure_reason = f"{run_status}:{run_error}"
    else:
        failure_reason = verify_err or run_status
    ledger.record_run(
        exp_id,
        EvalRunRecord(
            case_id=case.case_id,
            category=case.category,
            passed=passed,
            score=1.0 if passed else 0.0,
            turns=usage_turn_count,
            retries=failed_tools,
            input_tokens=usage_input_tokens or 0,
            output_tokens=usage_output_tokens or 0,
            cache_read_tokens=usage_cache_read_tokens or 0,
            cost_usd=usage_total_cost_usd or 0.0,
            elapsed_ms=elapsed_ms,
            failure_reason=failure_reason,
            metrics={
                "hunks": len(case.oracle_hunks),
                "language": case.language,
                "expected_sha256": hashlib.sha256(case.expected_content.encode("utf-8")).hexdigest()[:16],
                "run_status": run_status,
                "truncation_events": truncated_results,
                "has_unknown_usage": usage_has_unknown,
            },
            trace={"session_id": session_id, "span_count": span_count, "run_status": run_status},
        ),
    )


def run_edit_oracle_bench(
    ledger: EvalLedger,
    *,
    arm: EditArm = "edit",
    seed: int = 42,
    count_per_category: int = 1,
    categories: Sequence[EditCategory] = ALL_EDIT_CATEGORIES,
) -> ExperimentSummary:
    """Offline deterministic verification of edit arms through real ``open_core``."""
    from voidcode.bootstrap import open_core
    from voidcode.config import dumps_toml

    cases = generate_edit_cases(seed=seed, count_per_category=count_per_category, categories=categories)
    exp_id = ledger.create_experiment(
        suite="edit",
        arm=f"oracle-{arm}",
        model="offline/oracle",
        seed=seed,
        metadata={"count_per_category": count_per_category, "categories": list(categories)},
    )

    with tempfile.TemporaryDirectory(prefix="voidcode-edit-eval-") as tmp:
        base = Path(tmp)
        ws = base / "ws"
        ws.mkdir()
        state = base / "state"
        plan_path = base / "oracle-plan.json"
        plan_path.write_text('{"steps": []}', encoding="utf-8")
        plugin_root = _write_oracle_provider_plugin(base / "plugins", plan_path)
        plugins: dict[str, dict[str, object]] = {
            "eval_oracle_provider": {"enabled": True, "path": str(plugin_root)},
            **_arm_plugins(base / "plugins", arm),
        }
        (ws / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "eval_oracle/deterministic"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"eval_oracle": {"api_key": "eval-key", "base_url": "http://127.0.0.1:1"}},
                    "plugins": plugins,
                }
            ),
            encoding="utf-8",
        )

        with open_core(ws, state_dir=state) as core:
            for case in cases:
                t0 = time.perf_counter()
                target = ws / case.rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(case.initial_content, encoding="utf-8")
                plan_path.write_text(json.dumps({"case_id": case.case_id, "steps": _oracle_steps(case, arm)}), encoding="utf-8")

                sess = core.create_session(f"eval-{case.case_id}")
                run_res = core.run(case.instruction, session_id=sess.session_id, max_steps=max(8, len(case.oracle_hunks) + 4))
                usage = core.reports.usage(sess.session_id)
                trace = core.reports.trace(sess.session_id)
                elapsed_ms = max(0, int((time.perf_counter() - t0) * 1000))
                _record_core_trial(
                    ledger,
                    exp_id=exp_id,
                    ws=ws,
                    case=case,
                    session_id=sess.session_id,
                    run_status=str(run_res.status),
                    run_error=run_res.error,
                    usage_turn_count=usage.turn_count,
                    usage_input_tokens=usage.input_tokens,
                    usage_output_tokens=usage.output_tokens,
                    usage_cache_read_tokens=usage.cache_read_tokens,
                    usage_total_cost_usd=usage.total_cost_usd,
                    usage_has_unknown=usage.has_unknown_usage,
                    spans=trace.spans,
                    span_count=trace.span_count,
                    truncated_results=trace.truncation.truncated_results,
                    elapsed_ms=elapsed_ms,
                )

    return ledger.summarize(exp_id)


def run_edit_live_bench(
    ledger: EvalLedger,
    *,
    model: str,
    arm: EditArm = "edit",
    seed: int = 42,
    count_per_category: int = 1,
    categories: Sequence[EditCategory] = ALL_EDIT_CATEGORIES,
    max_steps: int = 12,
) -> ExperimentSummary:
    """Run live model trials through real ``open_core`` and record normalized traces/costs."""
    from voidcode.bootstrap import open_core
    from voidcode.config import dumps_toml

    cases = generate_edit_cases(seed=seed, count_per_category=count_per_category, categories=categories)
    exp_id = ledger.create_experiment(
        suite="edit",
        arm=f"live-{arm}",
        model=model,
        seed=seed,
        metadata={"count_per_category": count_per_category, "categories": list(categories), "max_steps": max_steps},
    )

    for case in cases:
        t0 = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="voidcode-edit-live-") as tmp:
            base = Path(tmp)
            ws = base / "ws"
            ws.mkdir()
            state = base / "state"
            target = ws / case.rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(case.initial_content, encoding="utf-8")
            config_data: dict[str, object] = {"schema_version": 1, "model": {"model": model}, "policy": {"approval_mode": "yolo"}}
            extra_plugins = _arm_plugins(base / "plugins", arm)
            if extra_plugins:
                config_data["plugins"] = extra_plugins
            (ws / "voidcode.toml").write_text(dumps_toml(config_data), encoding="utf-8")
            tool_hint = _arm_tool_hint(arm)
            prompt = f"{case.instruction}\n{tool_hint}. Do not modify any other files."
            with open_core(ws, state_dir=state) as core:
                sess = core.create_session(f"eval-{case.case_id}")
                run_res = core.run(prompt, session_id=sess.session_id, max_steps=max_steps)
                usage = core.reports.usage(sess.session_id)
                trace = core.reports.trace(sess.session_id)

            elapsed_ms = max(0, int((time.perf_counter() - t0) * 1000))
            _record_core_trial(
                ledger,
                exp_id=exp_id,
                ws=ws,
                case=case,
                session_id=sess.session_id,
                run_status=str(run_res.status),
                run_error=run_res.error,
                usage_turn_count=usage.turn_count,
                usage_input_tokens=usage.input_tokens,
                usage_output_tokens=usage.output_tokens,
                usage_cache_read_tokens=usage.cache_read_tokens,
                usage_total_cost_usd=usage.total_cost_usd,
                usage_has_unknown=usage.has_unknown_usage,
                spans=trace.spans,
                span_count=trace.span_count,
                truncated_results=trace.truncation.truncated_results,
                elapsed_ms=elapsed_ms,
            )

    return ledger.summarize(exp_id)
