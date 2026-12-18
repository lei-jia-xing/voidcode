"""Enforce downward dependency discipline for ``src/voidcode/core/``."""

from __future__ import annotations

import ast
from pathlib import Path

_FORBIDDEN_CORE_PREFIXES = (
    "voidcode.plugins",
    "voidcode.extensions",
    "voidcode.capabilities",
    "voidcode.maintenance",
    "voidcode.projections",
    "voidcode.transport",
    "voidcode.tui",
    "voidcode.bootstrap",
    "voidcode.cli",
    "voidcode.config",
    "voidcode._",
)


def _resolved_import(source: Path, core_root: Path, node: ast.ImportFrom) -> str | None:
    if node.level == 0:
        return node.module
    base = source.parent
    for _ in range(node.level - 1):
        base = base.parent
    try:
        rel = base.relative_to(core_root.parent)
    except ValueError:
        return "voidcode.<escaped>"
    parts = ("voidcode", *rel.parts)
    if node.module:
        parts = (*parts, *node.module.split("."))
    return ".".join(parts)


def test_core_cannot_import_outer_layers_capabilities_or_plugins() -> None:
    core_root = Path(__file__).resolve().parents[3] / "src" / "voidcode" / "core"
    assert core_root.is_dir()
    sources = tuple(core_root.rglob("*.py"))
    assert sources
    violations: list[str] = []
    for source in sources:
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.ImportFrom):
                resolved = _resolved_import(source, core_root, node)
                if resolved is not None:
                    targets.append(resolved)
            elif isinstance(node, ast.Import):
                targets.extend(alias.name for alias in node.names)
            for target in targets:
                if target == "voidcode.<escaped>" or any(target == prefix or target.startswith(f"{prefix}.") for prefix in _FORBIDDEN_CORE_PREFIXES):
                    violations.append(f"{source.relative_to(core_root)}:{node.lineno}: prohibited import {target}")
    assert not violations, "\n".join(violations)
