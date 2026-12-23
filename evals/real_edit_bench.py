"""Deterministic real-repo reversible Python edit benchmark (modeled on OMP edit-bench)."""

from __future__ import annotations

import ast
import random
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .edit_bench import EditArm, EditCase, EditHunk, run_edit_live_bench, run_edit_oracle_bench
from .ledger import EvalLedger, ExperimentSummary

RealEditCategory = Literal[
    "indentation",
    "duplicate_block",
    "long_file_local",
    "multi_hunk",
    "unicode_cjk",
    "crlf_bom",
]

REAL_EDIT_CATEGORIES: tuple[RealEditCategory, ...] = (
    "indentation",
    "duplicate_block",
    "long_file_local",
    "multi_hunk",
    "unicode_cjk",
    "crlf_bom",
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_SOURCE_DIR = _REPO_ROOT / "src" / "voidcode"
_MAX_SOURCE_BYTES = 64 * 1024
_MAX_CONTEXT_SPAN = 12
_SKIP_DIR_PARTS = frozenset({"__pycache__", ".venv", "venv", ".git", "node_modules"})
_SIMPLE_STRING_RE = re.compile(r"^[A-Za-z0-9_.:/\- ]+$")

_DUPLICATE_LINE_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("return None", "return False"),
    ("return False", "return True"),
    ("return True", "return False"),
    ("return ()", "return (None,)"),
    ("return []", "return [None]"),
    ("return {}", 'return {"_eval": True}'),
    ("continue", "break"),
)


@dataclass(frozen=True, slots=True)
class _LiteralMutation:
    lineno: int
    old_token: str
    new_token: str
    new_line: str
    indent: int
    scope: str


@dataclass(frozen=True, slots=True)
class _SourceFile:
    rel_path: str
    text: str
    lines: tuple[str, ...]
    tree: ast.Module
    scopes: dict[int, str]
    mutations: tuple[_LiteralMutation, ...]


def _collect_scopes(tree: ast.Module) -> dict[int, str]:
    scopes: dict[int, str] = {}

    def walk(node: ast.AST, stack: tuple[str, ...]) -> None:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            next_stack = (*stack, node.name)
            label = ".".join(next_stack)
            end_line = node.end_lineno or node.lineno
            for lineno in range(node.lineno, end_line + 1):
                scopes[lineno] = label
            for child in ast.iter_child_nodes(node):
                walk(child, next_stack)
            return
        for child in ast.iter_child_nodes(node):
            walk(child, stack)

    walk(tree, ())
    return scopes


def _collect_excluded_constants(tree: ast.Module) -> set[int]:
    """Skip docstrings, f-string fragments, and annotation nodes."""
    excluded: set[int] = set()

    def mark_subtree(node: ast.AST) -> None:
        for desc in ast.walk(node):
            if isinstance(desc, ast.Constant):
                excluded.add(id(desc))

    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant):
                if isinstance(node.body[0].value.value, str):
                    excluded.add(id(node.body[0].value))
        if isinstance(node, (ast.JoinedStr, ast.FormattedValue)):
            mark_subtree(node)
        elif isinstance(node, ast.AnnAssign):
            mark_subtree(node.annotation)
        elif isinstance(node, ast.arg) and node.annotation is not None:
            mark_subtree(node.annotation)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.returns is not None:
            mark_subtree(node.returns)
    return excluded


def _replace_byte_slice(line: str, start_col: int, end_col: int, replacement: str) -> tuple[str, str] | None:
    line_bytes = line.encode("utf-8")
    if start_col < 0 or end_col > len(line_bytes) or end_col <= start_col:
        return None
    try:
        old_token = line_bytes[start_col:end_col].decode("utf-8")
    except UnicodeDecodeError:
        return None
    new_bytes = line_bytes[:start_col] + replacement.encode("utf-8") + line_bytes[end_col:]
    try:
        new_line = new_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return old_token, new_line


def _extract_mutations(lines: tuple[str, ...], tree: ast.Module, scopes: dict[int, str]) -> tuple[_LiteralMutation, ...]:
    excluded = _collect_excluded_constants(tree)
    mutations: list[_LiteralMutation] = []
    seen_lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or id(node) in excluded:
            continue
        if node.lineno < 2 or node.end_lineno != node.lineno:
            continue
        if node.end_col_offset is None or node.lineno in seen_lines:
            continue
        line = lines[node.lineno - 1]
        if not line.endswith("\n"):
            continue
        line_bytes = line.encode("utf-8")
        if node.end_col_offset > len(line_bytes):
            continue
        try:
            raw_token = line_bytes[node.col_offset : node.end_col_offset].decode("utf-8")
        except UnicodeDecodeError:
            continue

        new_token: str | None = None
        if isinstance(node.value, int) and not isinstance(node.value, bool):
            if raw_token.isdigit():
                new_token = str(node.value + 17)
        elif isinstance(node.value, str):
            if len(raw_token) >= 4 and raw_token[0] in ("'", '"') and raw_token[-1] == raw_token[0] and raw_token[:3] not in ('"""', "'''"):
                inner = raw_token[1:-1]
                if inner.strip() and _SIMPLE_STRING_RE.match(inner):
                    suffix = "_alt" if inner.endswith("_rev") else "_rev"
                    new_token = f"{raw_token[0]}{inner}{suffix}{raw_token[0]}"

        if new_token is None or new_token == raw_token:
            continue
        replaced = _replace_byte_slice(line, node.col_offset, node.end_col_offset, new_token)
        if replaced is None:
            continue
        old_token, new_line = replaced
        if new_line == line:
            continue
        indent = len(line) - len(line.lstrip(" "))
        seen_lines.add(node.lineno)
        mutations.append(
            _LiteralMutation(
                lineno=node.lineno,
                old_token=old_token,
                new_token=new_token,
                new_line=new_line,
                indent=indent,
                scope=scopes.get(node.lineno, "module scope"),
            )
        )
    mutations.sort(key=lambda item: item.lineno)
    return tuple(mutations)


def _display_rel_path(path: Path, source_dir: Path) -> str:
    resolved = path.resolve()
    if source_dir.resolve().is_relative_to(_REPO_ROOT):
        return resolved.relative_to(_REPO_ROOT).as_posix()
    return resolved.relative_to(source_dir.resolve()).as_posix()


def _load_source_pool(source_dir: Path) -> tuple[_SourceFile, ...]:
    resolved_root = source_dir.resolve()
    if not resolved_root.is_dir():
        raise FileNotFoundError(f"source_dir does not exist or is not a directory: {source_dir}")
    pool: list[_SourceFile] = []
    for path in sorted(resolved_root.rglob("*.py")):
        if any(part in _SKIP_DIR_PARTS for part in path.relative_to(resolved_root).parts):
            continue
        if not path.is_file():
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if not raw or len(raw) > _MAX_SOURCE_BYTES:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if "\r" in text or text.startswith("\ufeff") or not text.endswith("\n"):
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        lines = tuple(text.splitlines(keepends=True))
        if len(lines) < 6 or "".join(lines) != text:
            continue
        scopes = _collect_scopes(tree)
        mutations = _extract_mutations(lines, tree, scopes)
        pool.append(
            _SourceFile(
                rel_path=_display_rel_path(path, resolved_root),
                text=text,
                lines=lines,
                tree=tree,
                scopes=scopes,
                mutations=mutations,
            )
        )
    return tuple(pool)


def _build_unique_hunk(
    lines: Sequence[str],
    target_idx: int,
    new_line: str,
    *,
    min_before: int = 0,
    min_after: int = 0,
    min_start_idx: int = 0,
    max_span: int = _MAX_CONTEXT_SPAN,
) -> EditHunk | None:
    """Construct a hunk with minimal surrounding context that occurs uniquely in ``lines``."""
    full_text = "".join(lines)
    start_idx = max(min_start_idx, target_idx - min_before)
    end_idx = min(len(lines), target_idx + 1 + min_after)
    while end_idx - start_idx <= max_span:
        old_chunk = "".join(lines[start_idx:end_idx])
        if full_text.count(old_chunk) == 1:
            updated = list(lines[start_idx:end_idx])
            updated[target_idx - start_idx] = new_line
            return EditHunk(
                old_string=old_chunk,
                new_string="".join(updated),
                start_line=start_idx + 1,
                end_line=end_idx,
            )
        if start_idx > min_start_idx:
            start_idx -= 1
        elif end_idx < len(lines):
            end_idx += 1
        else:
            break
    return None


def _parse_python_ok(content: str) -> bool:
    try:
        ast.parse(content.removeprefix("\ufeff"))
    except SyntaxError:
        return False
    return True


def _apply_hunks_by_line_range(initial_content: str, hunks: Sequence[EditHunk]) -> str:
    """Apply sorted non-overlapping 1-based line hunks directly to validate coordinates."""
    lines = initial_content.splitlines(keepends=True)
    for hunk in reversed(hunks):
        lines[hunk.start_line - 1 : hunk.end_line] = hunk.new_string.splitlines(keepends=True)
    return "".join(lines)


def _validate_case(case: EditCase) -> None:
    if case.initial_content == case.expected_content:
        raise RuntimeError(f"Generated no-op real edit case: {case.case_id}")
    if not _parse_python_ok(case.initial_content):
        raise RuntimeError(f"Generated case has invalid initial Python syntax: {case.case_id}")
    if not _parse_python_ok(case.expected_content):
        raise RuntimeError(f"Generated case has invalid expected Python syntax: {case.case_id}")
    if not case.oracle_hunks:
        raise RuntimeError(f"Generated case has no oracle hunks: {case.case_id}")
    initial_lines = case.initial_content.splitlines(keepends=True)
    prev_end = 0
    applied_search = case.initial_content
    for hunk in case.oracle_hunks:
        if hunk.start_line < 1 or hunk.end_line < hunk.start_line or hunk.end_line > len(initial_lines):
            raise RuntimeError(f"Generated hunk out of bounds in {case.case_id}: {hunk.start_line}..{hunk.end_line}")
        if hunk.start_line <= prev_end:
            raise RuntimeError(f"Generated hunks overlap or are unsorted in {case.case_id}")
        prev_end = hunk.end_line
        if case.initial_content.count(hunk.old_string) != 1:
            raise RuntimeError(f"Generated hunk old_string is not unique in {case.case_id}")
        applied_search = applied_search.replace(hunk.old_string, hunk.new_string, 1)
    if applied_search != case.expected_content:
        raise RuntimeError(f"Sequential search/replace mismatch in {case.case_id}")
    if _apply_hunks_by_line_range(case.initial_content, case.oracle_hunks) != case.expected_content:
        raise RuntimeError(f"Line-range application mismatch in {case.case_id}")


def _pick_source_order(pool: Sequence[_SourceFile], rng: random.Random, used_paths: set[str]) -> list[_SourceFile]:
    fresh = [sf for sf in pool if sf.rel_path not in used_paths]
    reused = [sf for sf in pool if sf.rel_path in used_paths]
    rng.shuffle(fresh)
    rng.shuffle(reused)
    return fresh + reused


def _make_indentation_case(pool: Sequence[_SourceFile], rng: random.Random, used_paths: set[str], idx: int) -> EditCase:
    for sf in _pick_source_order(pool, rng, used_paths):
        candidates = [m for m in sf.mutations if m.indent >= 8]
        if not candidates:
            continue
        rng.shuffle(candidates)
        for mut in candidates:
            hunk = _build_unique_hunk(sf.lines, mut.lineno - 1, mut.new_line)
            if hunk is None:
                continue
            expected = sf.text.replace(hunk.old_string, hunk.new_string, 1)
            if not _parse_python_ok(expected):
                continue
            case = EditCase(
                case_id=f"real-indent-{idx}",
                category="indentation",
                language="python",
                rel_path=sf.rel_path,
                initial_content=sf.text,
                expected_content=expected,
                instruction=(
                    f"In `{sf.rel_path}` inside `{mut.scope}` (line {mut.lineno}), "
                    f"preserve the exact {mut.indent}-space indentation and replace `{mut.old_token}` with `{mut.new_token}`."
                ),
                oracle_hunks=(hunk,),
            )
            _validate_case(case)
            used_paths.add(sf.rel_path)
            return case
    raise RuntimeError("No real Python file satisfied `indentation` (>= 8 spaces nested literal mutation)")


def _make_duplicate_block_case(pool: Sequence[_SourceFile], rng: random.Random, used_paths: set[str], idx: int) -> EditCase:
    replacement_map = dict(_DUPLICATE_LINE_REPLACEMENTS)
    for sf in _pick_source_order(pool, rng, used_paths):
        occurrences: dict[str, list[int]] = defaultdict(list)
        for line_idx, raw_line in enumerate(sf.lines):
            stripped = raw_line.strip()
            if stripped in replacement_map:
                occurrences[raw_line].append(line_idx)
        dup_groups = [(raw_line, idxs) for raw_line, idxs in occurrences.items() if len(idxs) >= 2]
        if not dup_groups:
            continue
        rng.shuffle(dup_groups)
        for raw_line, idxs in dup_groups:
            stripped = raw_line.strip()
            replacement_stripped = replacement_map[stripped]
            indent = raw_line[: len(raw_line) - len(raw_line.lstrip(" "))]
            new_line = f"{indent}{replacement_stripped}\n"
            first_idx = idxs[0]
            target_choices = idxs[1:]
            rng.shuffle(target_choices)
            for target_idx in target_choices:
                if target_idx < 1:
                    continue
                hunk = _build_unique_hunk(sf.lines, target_idx, new_line, min_before=1, min_start_idx=first_idx + 1)
                if hunk is None:
                    continue
                expected = sf.text.replace(hunk.old_string, hunk.new_string, 1)
                if expected.splitlines(keepends=True)[first_idx] != raw_line:
                    continue
                if not _parse_python_ok(expected):
                    continue
                scope = sf.scopes.get(target_idx + 1, "module scope")
                case = EditCase(
                    case_id=f"real-dup-{idx}",
                    category="duplicate_block",
                    language="python",
                    rel_path=sf.rel_path,
                    initial_content=sf.text,
                    expected_content=expected,
                    instruction=(
                        f"In `{sf.rel_path}`, change ONLY the duplicate `{stripped}` inside `{scope}` at line {target_idx + 1} "
                        f"to `{replacement_stripped}`. Leave the earlier identical line at line {first_idx + 1} unchanged."
                    ),
                    oracle_hunks=(hunk,),
                )
                _validate_case(case)
                used_paths.add(sf.rel_path)
                return case
    raise RuntimeError("No real Python file satisfied `duplicate_block` (repeated AST-safe statement)")


def _make_long_file_case(pool: Sequence[_SourceFile], rng: random.Random, used_paths: set[str], idx: int) -> EditCase:
    for sf in _pick_source_order(pool, rng, used_paths):
        if len(sf.lines) < 250:
            continue
        min_line = max(120, len(sf.lines) // 2)
        candidates = [m for m in sf.mutations if m.lineno >= min_line]
        if not candidates:
            continue
        rng.shuffle(candidates)
        for mut in candidates:
            hunk = _build_unique_hunk(sf.lines, mut.lineno - 1, mut.new_line)
            if hunk is None:
                continue
            expected = sf.text.replace(hunk.old_string, hunk.new_string, 1)
            if not _parse_python_ok(expected):
                continue
            case = EditCase(
                case_id=f"real-long-{idx}",
                category="long_file_local",
                language="python",
                rel_path=sf.rel_path,
                initial_content=sf.text,
                expected_content=expected,
                instruction=(
                    f"In `{sf.rel_path}` ({len(sf.lines)} lines), make a localized edit inside `{mut.scope}` "
                    f"at line {mut.lineno}: replace `{mut.old_token}` with `{mut.new_token}`."
                ),
                oracle_hunks=(hunk,),
            )
            _validate_case(case)
            used_paths.add(sf.rel_path)
            return case
    raise RuntimeError("No real Python file satisfied `long_file_local` (>= 250 lines with mutation at >= line 120)")


def _make_multi_hunk_case(pool: Sequence[_SourceFile], rng: random.Random, used_paths: set[str], idx: int) -> EditCase:
    for sf in _pick_source_order(pool, rng, used_paths):
        if len(sf.mutations) < 2:
            continue
        first_choices = list(sf.mutations)
        rng.shuffle(first_choices)
        for first in first_choices:
            distant = [m for m in sf.mutations if abs(m.lineno - first.lineno) >= 20]
            if not distant:
                continue
            rng.shuffle(distant)
            for second in distant:
                ordered = sorted((first, second), key=lambda m: m.lineno)
                h1 = _build_unique_hunk(sf.lines, ordered[0].lineno - 1, ordered[0].new_line)
                h2 = _build_unique_hunk(sf.lines, ordered[1].lineno - 1, ordered[1].new_line)
                if h1 is None or h2 is None or h1.end_line >= h2.start_line:
                    continue
                expected = sf.text.replace(h1.old_string, h1.new_string, 1).replace(h2.old_string, h2.new_string, 1)
                if not _parse_python_ok(expected):
                    continue
                case = EditCase(
                    case_id=f"real-multi-{idx}",
                    category="multi_hunk",
                    language="python",
                    rel_path=sf.rel_path,
                    initial_content=sf.text,
                    expected_content=expected,
                    instruction=(
                        f"In `{sf.rel_path}`, apply two edits: "
                        f"(1) in `{ordered[0].scope}` at line {ordered[0].lineno}, replace `{ordered[0].old_token}` with `{ordered[0].new_token}`; "
                        f"(2) in `{ordered[1].scope}` at line {ordered[1].lineno}, replace `{ordered[1].old_token}` with `{ordered[1].new_token}`."
                    ),
                    oracle_hunks=(h1, h2),
                )
                _validate_case(case)
                used_paths.add(sf.rel_path)
                return case
    raise RuntimeError("No real Python file satisfied `multi_hunk` (2+ mutations >= 20 lines apart)")


def _make_unicode_cjk_case(pool: Sequence[_SourceFile], rng: random.Random, used_paths: set[str], idx: int) -> EditCase:
    for sf in _pick_source_order(pool, rng, used_paths):
        if len(sf.lines) < 10 or not sf.mutations:
            continue
        candidates = [m for m in sf.mutations if m.lineno >= 2]
        if not candidates:
            continue
        rng.shuffle(candidates)
        for mut in candidates:
            target_idx = mut.lineno - 1
            indent = " " * mut.indent
            code_a = rng.randint(100, 499)
            code_b = rng.randint(500, 999)
            old_comment = f"{indent}# 状态校验：待处理-{code_a}\n"
            new_comment = f"{indent}# 状态校验：已完成-{code_b}\n"
            initial_lines = list(sf.lines)
            initial_lines.insert(target_idx, old_comment)
            initial = "".join(initial_lines)
            if not _parse_python_ok(initial):
                continue
            hunk = _build_unique_hunk(initial_lines, target_idx, new_comment, min_after=1)
            if hunk is None:
                continue
            expected = initial.replace(hunk.old_string, hunk.new_string, 1)
            if not _parse_python_ok(expected):
                continue
            case = EditCase(
                case_id=f"real-cjk-{idx}",
                category="unicode_cjk",
                language="python",
                rel_path=sf.rel_path,
                initial_content=initial,
                expected_content=expected,
                instruction=(
                    f"In `{sf.rel_path}` inside `{mut.scope}` (line {target_idx + 1}), "
                    f"update the CJK comment `# 状态校验：待处理-{code_a}` to `# 状态校验：已完成-{code_b}`."
                ),
                oracle_hunks=(hunk,),
            )
            _validate_case(case)
            used_paths.add(sf.rel_path)
            return case
    raise RuntimeError("No real Python file satisfied `unicode_cjk`")


def _make_crlf_bom_case(pool: Sequence[_SourceFile], rng: random.Random, used_paths: set[str], idx: int) -> EditCase:
    for sf in _pick_source_order(pool, rng, used_paths):
        if len(sf.lines) < 15:
            continue
        candidates = [m for m in sf.mutations if m.lineno >= 2]
        if not candidates:
            continue
        rng.shuffle(candidates)
        for mut in candidates:
            lf_hunk = _build_unique_hunk(sf.lines, mut.lineno - 1, mut.new_line, min_start_idx=1)
            if lf_hunk is None:
                continue
            lf_expected = sf.text.replace(lf_hunk.old_string, lf_hunk.new_string, 1)
            if not _parse_python_ok(lf_expected):
                continue
            initial = "\ufeff" + sf.text.replace("\n", "\r\n")
            expected = "\ufeff" + lf_expected.replace("\n", "\r\n")
            if "\n" in initial.replace("\r\n", "") or "\n" in expected.replace("\r\n", ""):
                continue
            hunk = EditHunk(
                old_string=lf_hunk.old_string.replace("\n", "\r\n"),
                new_string=lf_hunk.new_string.replace("\n", "\r\n"),
                start_line=lf_hunk.start_line,
                end_line=lf_hunk.end_line,
            )
            case = EditCase(
                case_id=f"real-crlf-bom-{idx}",
                category="crlf_bom",
                language="python",
                rel_path=sf.rel_path,
                initial_content=initial,
                expected_content=expected,
                instruction=(
                    f"In `{sf.rel_path}` inside `{mut.scope}` (line {mut.lineno}), "
                    f"replace `{mut.old_token}` with `{mut.new_token}` while preserving the leading UTF-8 BOM (`\\ufeff`) "
                    "and all CRLF (`\\r\\n`) line endings."
                ),
                oracle_hunks=(hunk,),
            )
            _validate_case(case)
            used_paths.add(sf.rel_path)
            return case
    raise RuntimeError("No real Python file satisfied `crlf_bom`")


_REAL_GENERATORS = {
    "indentation": _make_indentation_case,
    "duplicate_block": _make_duplicate_block_case,
    "long_file_local": _make_long_file_case,
    "multi_hunk": _make_multi_hunk_case,
    "unicode_cjk": _make_unicode_cjk_case,
    "crlf_bom": _make_crlf_bom_case,
}


def generate_real_edit_cases(
    *,
    source_dir: Path | None = None,
    seed: int = 42,
    count_per_category: int = 1,
    categories: Sequence[RealEditCategory] = REAL_EDIT_CATEGORIES,
) -> tuple[EditCase, ...]:
    """Deterministically extract AST-validated reversible edit cases from real Python files."""
    if count_per_category < 0:
        raise ValueError("count_per_category must be >= 0")
    if count_per_category == 0 or not categories:
        return ()
    pool = _load_source_pool(source_dir or _DEFAULT_SOURCE_DIR)
    if not pool:
        raise RuntimeError(f"No valid LF UTF-8 Python files found under {source_dir or _DEFAULT_SOURCE_DIR}")
    rng = random.Random(seed)
    used_paths: set[str] = set()
    cases: list[EditCase] = []
    for category in categories:
        gen = _REAL_GENERATORS[category]
        for idx in range(1, count_per_category + 1):
            cases.append(gen(pool, rng, used_paths, idx))
    return tuple(cases)


def run_real_edit_oracle_bench(
    ledger: EvalLedger,
    *,
    arm: EditArm = "edit",
    seed: int = 42,
    count_per_category: int = 1,
    categories: Sequence[RealEditCategory] = REAL_EDIT_CATEGORIES,
    source_dir: Path | None = None,
) -> ExperimentSummary:
    """Offline deterministic verification of real-repo edit cases through real ``open_core``."""
    cases = generate_real_edit_cases(
        source_dir=source_dir,
        seed=seed,
        count_per_category=count_per_category,
        categories=categories,
    )
    return run_edit_oracle_bench(
        ledger,
        arm=arm,
        seed=seed,
        count_per_category=count_per_category,
        cases=cases,
        suite="real-edit",
    )


def run_real_edit_live_bench(
    ledger: EvalLedger,
    *,
    model: str,
    arm: EditArm = "edit",
    seed: int = 42,
    count_per_category: int = 1,
    categories: Sequence[RealEditCategory] = REAL_EDIT_CATEGORIES,
    source_dir: Path | None = None,
    max_steps: int = 12,
    trials: int = 1,
) -> ExperimentSummary:
    """Run live model trials on real-repo edit cases through real ``open_core``."""
    cases = generate_real_edit_cases(
        source_dir=source_dir,
        seed=seed,
        count_per_category=count_per_category,
        categories=categories,
    )
    return run_edit_live_bench(
        ledger,
        model=model,
        arm=arm,
        seed=seed,
        count_per_category=count_per_category,
        max_steps=max_steps,
        trials=trials,
        cases=cases,
        suite="real-edit",
    )


__all__ = [
    "REAL_EDIT_CATEGORIES",
    "RealEditCategory",
    "generate_real_edit_cases",
    "run_real_edit_live_bench",
    "run_real_edit_oracle_bench",
]
