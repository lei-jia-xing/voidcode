from __future__ import annotations

import ast
import subprocess
import sys
from importlib import import_module
from pathlib import Path

import voidcode.sdk as sdk


def test_sdk_cannot_depend_on_implementation_layers() -> None:
    root = Path(__file__).resolve().parents[3] / "src" / "voidcode" / "sdk"
    assert root.is_dir(), f"SDK directory missing: {root}"
    sources = (*root.rglob("*.py"), *root.rglob("*.pyi"))
    assert sources, "SDK guard did not discover any source files"
    violations: list[str] = []
    for source in sources:
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            targets: tuple[str, ...] = ()
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    base = source.parent
                    for _ in range(node.level - 1):
                        base = base.parent
                    try:
                        base.relative_to(root)
                    except ValueError:
                        violations.append(f"{source.name}:{node.lineno}: escaped relative import")
                elif node.module:
                    targets = (node.module,)
            elif isinstance(node, ast.Import):
                targets = tuple(alias.name for alias in node.names)
            for target in targets:
                if target == "voidcode.sdk" or target.startswith("voidcode.sdk."):
                    continue
                top = target.partition(".")[0]
                # The declared referencing dependency provides the public offline
                # JSON Schema resolver. Keep this exception local to that contract.
                if source.relative_to(root).as_posix() == "result_schema.py" and target in {
                    "referencing",
                    "referencing.exceptions",
                    "referencing.jsonschema",
                }:
                    continue
                if top not in sys.stdlib_module_names and top not in {"pydantic", "jsonschema"}:
                    violations.append(f"{source.name}: prohibited SDK dependency {target}")
    assert not violations, "\n".join(violations)


def test_sdk_exports_match_static_re_exports() -> None:
    stub = Path(sdk.__file__).with_suffix(".pyi")
    exports: dict[str, object] = {}
    for statement in ast.parse(stub.read_text(encoding="utf-8")).body:
        if isinstance(statement, ast.ImportFrom):
            for alias in statement.names:
                export_name = alias.asname
                assert export_name is not None, "stub re-exports must use redundant alias (Name as Name)"
                module = import_module(f".{statement.module or alias.name}", sdk.__name__)
                exports[export_name] = module if statement.module is None else getattr(module, alias.name)

    assert set(sdk.__all__) == exports.keys()
    assert exports.keys() <= set(dir(sdk))
    namespace: dict[str, object] = {}
    exec("from voidcode.sdk import *", namespace)
    assert all(namespace[name] is value for name, value in exports.items())


def test_lazy_export_table_resolves_to_defining_submodules() -> None:
    """Every lazy-exported name lives in the submodule the table claims.

    The lazy table is the one top-level surface, and each name resolves in
    its defining submodule. The async ownership facade lives outside the
    contracts SDK; the synchronous transport protocol stays private.
    """
    from importlib import import_module

    sdk_root = Path(sdk.__file__).resolve().parent
    assert not (sdk_root / "client.py").exists()
    assert "Client" not in sdk.__all__
    assert "SessionTransport" not in sdk.__all__
    assert "SessionClient" not in sdk.__all__
    assert "StreamCancellation" not in sdk.__all__
    assert "CoreClientError" not in sdk.__all__
    assert "ResumeSpec" not in sdk.__all__
    assert not (sdk_root / "ask.py").exists()
    exports = vars(sdk)["_EXPORTS"]
    for name, module_name in exports.items():
        module = import_module(f"voidcode.sdk.{module_name}")
        assert name == module_name or hasattr(module, name), (name, module_name)


def test_sdk_json_import_leaves_other_contracts_unloaded() -> None:
    source = Path(__file__).resolve().parents[3] / "src"
    script = """\
import sys

from voidcode import sdk

assert "own_json_object" in dir(sdk)
assert "voidcode.sdk.json_values" not in sys.modules
from voidcode.sdk import own_json_object
from voidcode.sdk.json_values import own_json_object as original

assert own_json_object is original
assert "voidcode.sdk._client_protocol" not in sys.modules
assert "voidcode.sdk.ui" not in sys.modules
assert "pydantic" not in sys.modules
assert "jsonschema" not in sys.modules
assert "referencing" not in sys.modules
"""
    subprocess.run([sys.executable, "-c", script], cwd=source, capture_output=True, timeout=10, check=True)


def test_public_client_remote_construction_does_not_import_core_or_tui() -> None:
    source = Path(__file__).resolve().parents[3] / "src"
    script = """\
import sys
from voidcode.client import Client
client = Client.remote("http://localhost:9999")
assert "voidcode.bootstrap" not in sys.modules
assert not any(name.startswith("voidcode.core.") for name in sys.modules)
assert not any(name.startswith("voidcode.tui.") for name in sys.modules)
"""
    subprocess.run([sys.executable, "-c", script], cwd=source, capture_output=True, timeout=10, check=True)


def test_sdk_submodules_import_standalone_without_circular_import() -> None:
    source = Path(__file__).resolve().parents[3] / "src"
    for module_name in ("voidcode.sdk.provider", "voidcode.sdk.tools", "voidcode.sdk.ui", "voidcode.sdk.resources"):
        subprocess.run(
            [sys.executable, "-c", f"import {module_name}"],
            cwd=source,
            capture_output=True,
            timeout=10,
            check=True,
        )


def test_semantic_consumers_use_public_facts_instead_of_private_event_parsers() -> None:
    plugins = Path(__file__).resolve().parents[3] / "src" / "voidcode" / "plugins"
    violations: list[str] = []
    for name in (
        "skills/state.py",
        "todo/observer.py",
        "compaction/compaction_plugin.py",
        "compaction/context_stats.py",
        "compaction/handoff.py",
        "compaction/projection.py",
    ):
        for node in ast.walk(ast.parse((plugins / name).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr == "read_events":
                violations.append(f"{name}:{node.lineno}: private event read")
    assert not violations, "\n".join(violations)


def test_provider_panels_use_public_transcript_instead_of_private_events() -> None:
    source = Path(__file__).resolve().parents[3] / "src/voidcode/capabilities/providers/panels.py"
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Attribute):
            assert node.attr != "read_events"
