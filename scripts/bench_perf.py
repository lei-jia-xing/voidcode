"""Cold-start and hot-path micro-benchmarks for VoidCode (stdlib + local workspace only)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]


def _measure_cold_boot() -> dict[str, Any]:
    script = """\
import json, sys, tempfile, time
from pathlib import Path

t0 = time.perf_counter()
import voidcode.cli
t1 = time.perf_counter()
from voidcode.bootstrap import open_core
t2 = time.perf_counter()
with tempfile.TemporaryDirectory() as d:
    ws = Path(d) / "ws"
    ws.mkdir()
    st = Path(d) / "st"
    with open_core(ws, state_dir=st) as core:
        t3 = time.perf_counter()
        _ = core.command_catalog()
        t4 = time.perf_counter()
    with open_core(ws, state_dir=st) as core2:
        t5 = time.perf_counter()
heavy = [m for m in ("openai", "anthropic", "google.genai", "PIL", "markdownify", "websockets") if m in sys.modules]
print(json.dumps({
    "import_cli_ms": round((t1 - t0) * 1000.0, 2),
    "import_bootstrap_ms": round((t2 - t1) * 1000.0, 2),
    "open_core_cold_ms": round((t3 - t2) * 1000.0, 2),
    "command_catalog_ms": round((t4 - t3) * 1000.0, 2),
    "open_core_warm_ms": round((t5 - t4) * 1000.0, 2),
    "heavy_sdks_loaded": heavy,
}))
"""
    proc = subprocess.run([sys.executable, "-c", script], cwd=REPO_ROOT, capture_output=True, text=True, check=True, timeout=60)
    return dict(json.loads(proc.stdout.strip()))


def _measure_file_tools() -> dict[str, float]:
    from voidcode.capabilities.files.glob_tool import GlobTool
    from voidcode.capabilities.files.grep_tool import GrepTool
    from voidcode.sdk import QueryUnavailable, ToolCall
    from voidcode.sdk.testing import MemoryResourceReaderServices, make_tool_context

    class _BenchServices(MemoryResourceReaderServices):
        def ask(self, query: str, payload: object = None, *, timeout: float | None = None) -> object:
            del payload, timeout
            raise QueryUnavailable(query)

    src_root = REPO_ROOT / "src" / "voidcode"
    ctx = make_tool_context(workspace=REPO_ROOT)
    services = _BenchServices()

    t0 = time.perf_counter()
    GlobTool().invoke(ToolCall("glob", {"path": str(src_root), "pattern": "**/*.py", "limit": 200}), context=ctx, services=services)
    t1 = time.perf_counter()
    GrepTool().invoke(ToolCall("grep", {"path": str(src_root), "pattern": "class Plugin", "limit": 50}), context=ctx, services=services)
    t2 = time.perf_counter()
    return {
        "glob_src_ms": round((t1 - t0) * 1000.0, 2),
        "grep_src_ms": round((t2 - t1) * 1000.0, 2),
    }


def _measure_sqlite_and_tui() -> dict[str, float]:
    from voidcode.core.events import EventType
    from voidcode.core.storage._values import CheckpointKind, SessionStatus
    from voidcode.core.storage.store import EventDraft, SqliteStore
    from voidcode.tui.styles import Styles
    from voidcode.tui.tui_state import MarkdownStreamCache

    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "bench.db"
        store = SqliteStore(db, create=True)
        try:
            rev_id = store.put_revision({"schema_version": 1}, revision_id="rev-1")
            store.record_workspace_revision(tmp, rev_id)
            store.create_session("s1", workspace=tmp, revision_id=rev_id)
            t0 = time.perf_counter()
            drafts = tuple(
                EventDraft(
                    event_type=EventType.USER_MESSAGE,
                    source="client",
                    actor="user",
                    payload={"content": f"turn message #{i} with workspace context"},
                )
                for i in range(500)
            )
            store.commit(
                "s1",
                expected_sequence=0,
                expected_run_id=None,
                run_id="r1",
                revision_id=rev_id,
                events=drafts,
                status=SessionStatus.IDLE,
                checkpoint_kind=CheckpointKind.TERMINAL,
                checkpoint_payload={},
            )
            t1 = time.perf_counter()
            _ = store.tail_window("s1", tail_limit=200)
            t2 = time.perf_counter()
        finally:
            store.close()

    styles = Styles()
    cache = MarkdownStreamCache()
    chunks = [
        f"## Section {i}\n\nParagraph {i} with `code_{i}` and **bold** text.\n\n```python\ndef f_{i}():\n    return {i}\n```\n\n" for i in range(40)
    ]
    buf = ""
    t3 = time.perf_counter()
    now = 1.0
    for chunk in chunks:
        buf += chunk
        now += 0.15
        cache.render("disp-1", buf, 100, styles, now=now)
    t4 = time.perf_counter()

    return {
        "sqlite_append_500_ms": round((t1 - t0) * 1000.0, 2),
        "sqlite_tail_window_ms": round((t2 - t1) * 1000.0, 2),
        "tui_markdown_stream_40_chunks_ms": round((t4 - t3) * 1000.0, 2),
    }


def run_benchmarks() -> dict[str, Any]:
    return {
        "cold_boot": _measure_cold_boot(),
        "file_tools": _measure_file_tools(),
        "runtime": _measure_sqlite_and_tui(),
    }


def _flatten(metrics: dict[str, Any]) -> dict[str, float]:
    flat: dict[str, float] = {}
    for group, values in metrics.items():
        if isinstance(values, dict):
            for key, val in values.items():
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    flat[f"{group}.{key}"] = float(val)
    return flat


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run VoidCode cold-start and hot-path micro-benchmarks.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output only.")
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON file path to save results.")
    parser.add_argument("--baseline", type=Path, default=None, help="Optional saved baseline JSON to diff against.")
    args = parser.parse_args(argv)

    results = run_benchmarks()
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(results, indent=2))
        return 0

    baseline_flat = _flatten(json.loads(args.baseline.read_text(encoding="utf-8"))) if args.baseline else {}
    current_flat = _flatten(results)
    print("VoidCode Perf Micro-Benchmark")
    print("=" * 64)
    for name, val in current_flat.items():
        if name in baseline_flat and baseline_flat[name] > 0:
            base = baseline_flat[name]
            delta_pct = ((val - base) / base) * 100.0
            print(f"{name:44s} {val:8.2f} ms ({delta_pct:+6.1f}% vs {base:.2f} ms)")
        else:
            print(f"{name:44s} {val:8.2f} ms")
    heavy = results["cold_boot"]["heavy_sdks_loaded"]
    print(f"cold_boot.heavy_sdks_loaded                  {heavy}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
