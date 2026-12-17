"""One isolated sample. Import the product only inside the workload being measured."""

from __future__ import annotations

import importlib
import json
import shutil
import sys
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def _measure(times: dict[str, float], name: str) -> Generator[None]:
    start = time.perf_counter_ns()
    yield
    times[name] = (time.perf_counter_ns() - start) / 1_000_000


def core(root: Path) -> dict[str, float]:
    ws, state = root / "workspace", root / "state"
    provider = ws / ".voidcode" / "plugins" / "perf"
    provider.mkdir(parents=True)
    shutil.copyfile(Path(__file__).with_name("perf_provider.py"), provider / "__init__.py")
    (ws / "voidcode.toml").write_text(
        'schema_version = 1\n[model]\nmodel = "perf/offline"\n[providers.perf]\napi_key = "fixture"\nbase_url = "http://127.0.0.1:1"\n',
        encoding="utf-8",
    )
    for i in (1, 2):
        (ws / f"input-{i}.txt").write_text(f"verified-{i}\n", encoding="utf-8")

    times: dict[str, float] = {}
    with _measure(times, "import_cli"):
        importlib.import_module("voidcode.cli")
    with _measure(times, "import_bootstrap"):
        from voidcode.bootstrap import open_core

    start = time.perf_counter_ns()
    with open_core(ws, state_dir=state) as app:
        times["open_fresh"] = (time.perf_counter_ns() - start) / 1_000_000
        with _measure(times, "command_catalog"):
            catalog = app.command_catalog()
        if not catalog.commands:
            raise RuntimeError("Empty command catalog")
        with _measure(times, "create_session"):
            session = app.create_session()
        for i, label in enumerate(("first_read_turn", "next_read_turn"), start=1):
            with _measure(times, label):
                result = app.run(f"Read input-{i}.txt", session_id=session.session_id, max_steps=2)
            if result.status != "completed" or result.output != f"verified-{i}":
                raise RuntimeError(f"{label} failed ({result.status}): {result.error or result.output}")
        closing = time.perf_counter_ns()
    times["close"] = (time.perf_counter_ns() - closing) / 1_000_000
    start = time.perf_counter_ns()
    with open_core(ws, state_dir=state) as reopened:
        times["reopen"] = (time.perf_counter_ns() - start) / 1_000_000
        if reopened.command_catalog().revision_id != catalog.revision_id:
            raise RuntimeError("Reopening the fixture changed its revision")
    return times


def files(root: Path) -> dict[str, float]:
    from voidcode.bootstrap import bundled_sources
    from voidcode.core.plugins import PluginRuntime, PluginSource
    from voidcode.sdk import ToolCall, ToolSuccess
    from voidcode.sdk.testing import make_tool_context

    # Fixed 256 files, 98,304 lines. Sparse hits force a full scan even when the checkout changes.
    ws = root / "workspace"
    for i in range(256):
        path = ws / f"package_{i // 16:02}" / f"module_{i:03}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        name = "needle" if i % 16 == 0 else "helper"
        path.write_text(
            "".join(f"def {name if j == 192 else 'helper'}_{i}_{j}(value): return value + {j}\n" for j in range(384)),
            encoding="utf-8",
            newline="\n",
        )
    source = PluginSource(root=bundled_sources()["files"], plugin_id="files")
    ctx = make_tool_context(workspace=ws)
    cases = (
        ("glob", ToolCall("glob", {"pattern": "**/*.py", "limit": 200}), "count", 200, True),
        ("grep_literal", ToolCall("grep", {"pattern": "def needle_"}), "match_count", 16, False),
        ("grep_regex_context", ToolCall("grep", {"pattern": "^def needle_[0-9]+_", "regex": True, "context": 2}), "match_count", 16, False),
    )
    times: dict[str, float] = {}
    with PluginRuntime((source,), workspace=ws, revision_id=ctx.revision_id, artifacts_dir=root / "artifacts") as runtime:
        for name, call, field, expected, truncated in cases:
            with _measure(times, name):
                result = runtime.invoke(call, context=ctx).result
            if not isinstance(result, ToolSuccess) or result.body is None:
                raise RuntimeError(f"{name} failed: {result}")
            body = result.body.as_payload()
            if body.get(field) != expected or body.get("truncated") is not truncated:
                raise RuntimeError(f"{name} returned an unexpected result")
    return times


def runtime(root: Path) -> dict[str, float]:
    from voidcode.core.events import EventType
    from voidcode.core.storage._values import CheckpointKind, SessionStatus
    from voidcode.core.storage.store import EventDraft, SqliteStore
    from voidcode.tui.styles import Styles
    from voidcode.tui.tui_state import MarkdownStreamCache

    times: dict[str, float] = {}
    store = SqliteStore(root / "bench.db", create=True)
    try:
        revision = store.put_revision({"schema_version": 1}, revision_id="rev-1")
        store.record_workspace_revision(str(root), revision)
        store.create_session("s1", workspace=str(root), revision_id=revision)
        drafts = tuple(
            EventDraft(event_type=EventType.USER_MESSAGE, source="client", actor="user", payload={"content": f"turn message #{i}"})
            for i in range(500)
        )
        with _measure(times, "sqlite_append_500"):
            store.commit(
                "s1",
                expected_sequence=0,
                expected_run_id=None,
                run_id="r1",
                revision_id=revision,
                events=drafts,
                status=SessionStatus.IDLE,
                checkpoint_kind=CheckpointKind.TERMINAL,
                checkpoint_payload={},
            )
        with _measure(times, "sqlite_read_tail_200"):
            start, skipped = store.tail_window("s1", tail_limit=200)
            events = store.events("s1", after_sequence=start, limit=200)
        if skipped != 300 or len(events) != 200 or events[-1].sequence != 500:
            raise RuntimeError("SQLite tail did not contain the last 200 of 500 events")
    finally:
        store.close()

    styles = Styles()
    MarkdownStreamCache().render("prime", "hello", 100, styles, now=0.0)
    cache = MarkdownStreamCache()
    chunks = [
        f"## Section {i}\n\nParagraph {i} with `code_{i}` and **bold** text.\n\n```python\ndef f_{i}():\n    return {i}\n```\n\n" for i in range(40)
    ]
    text = ""
    with _measure(times, "tui_markdown_40"):
        for i, chunk in enumerate(chunks, start=1):
            text += chunk
            rendered = cache.render("disp-1", text, 100, styles, now=1 + i * 0.15)
    if not any("f_39" in line for line in rendered):
        raise RuntimeError("TUI did not render the last chunk")
    return times


if __name__ == "__main__":
    workload = {"core": core, "files": files, "runtime": runtime}[sys.argv[1]]
    with tempfile.TemporaryDirectory() as directory:
        print(json.dumps(workload(Path(directory)), allow_nan=False))
