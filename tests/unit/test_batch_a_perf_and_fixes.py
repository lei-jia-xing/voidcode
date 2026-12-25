"""Regression tests for cold-start lazy imports, file-tool edge cases, SQLite pragmas/indexes, and compaction fast-gate."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from tests.fixtures.fake_services import FakeServices
from voidcode.capabilities.files.glob_tool import glob as GLOB_TOOL
from voidcode.capabilities.files.grep_tool import grep as GREP_TOOL
from voidcode.core.storage.store import SqliteStore
from voidcode.plugins.compaction.compaction_plugin import CompactionConfig, compaction_observer
from voidcode.sdk import ProviderTokenUsage, TextOutput, ToolCall, ToolFailure, ToolSuccess, UsageFact
from voidcode.sdk.testing import make_tool_context


def test_open_core_keeps_heavy_optional_sdks_unloaded(tmp_path: Path) -> None:
    script = f"""\
import sys
from pathlib import Path
from voidcode.bootstrap import open_core

ws = Path({str(tmp_path / "ws")!r})
ws.mkdir(parents=True, exist_ok=True)
with open_core(ws, state_dir=Path({str(tmp_path / "state")!r})) as core:
    limits = core.plugin_runtime.provider_model_limits("openai", "gpt-4o")
    assert limits is not None and limits.context_window is not None

for heavy in ("openai", "anthropic", "google.genai", "PIL", "markdownify", "httpx", "httpcore", "voidcode.capabilities.providers.native.oauth_flows"):
    assert heavy not in sys.modules, f"{{heavy}} was eagerly imported during open_core"
"""
    env = {**os.environ, "XDG_STATE_HOME": str(tmp_path / "xdg")}
    subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=30, check=True)


def test_grep_skips_oversized_lines_in_directory_search_but_errors_on_direct_file(tmp_path: Path) -> None:
    (tmp_path / "minified.js").write_text("x" * 70_000 + "NEEDLE\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("value = 'NEEDLE'\n", encoding="utf-8")

    tool = GREP_TOOL
    ctx = make_tool_context(workspace=tmp_path)
    services = FakeServices(workspace_root=tmp_path)

    dir_res = tool.invoke(ToolCall("grep", {"path": ".", "pattern": "NEEDLE"}), context=ctx, services=services)
    assert isinstance(dir_res, ToolSuccess)
    assert dir_res.body is not None
    payload = dir_res.body.as_payload()
    assert payload["match_count"] == 1
    assert payload["skipped_long_lines"] == 1
    assert isinstance(dir_res.output, TextOutput)
    assert "Skipped 1 file(s) containing lines longer" in dir_res.output.text

    file_res = tool.invoke(ToolCall("grep", {"path": "minified.js", "pattern": "NEEDLE"}), context=ctx, services=services)
    assert isinstance(file_res, ToolFailure)
    assert file_res.diagnostics is not None
    assert file_res.diagnostics.details["reason"] == "line_too_long"


def test_glob_equal_mtime_keeps_lexicographically_first_paths_and_narrows_prefix(tmp_path: Path) -> None:
    sub = tmp_path / "sub" / "nested"
    sub.mkdir(parents=True)
    fixed_mtime = 1_700_000_000.0
    for name in ("z.py", "m.py", "a.py", "b.py"):
        p = sub / name
        p.write_text("# py\n", encoding="utf-8")
        os.utime(p, (fixed_mtime, fixed_mtime))

    tool = GLOB_TOOL
    ctx = make_tool_context(workspace=tmp_path)
    services = FakeServices(workspace_root=tmp_path)

    res = tool.invoke(ToolCall("glob", {"pattern": "sub/nested/*.py", "limit": 2}), context=ctx, services=services)
    assert isinstance(res, ToolSuccess)
    assert res.body is not None
    assert list(res.body.as_payload()["matches"]) == ["sub/nested/a.py", "sub/nested/b.py"]


def test_compaction_observer_fast_gate_skips_full_history_read_below_threshold(tmp_path: Path) -> None:
    class _CountingServices(FakeServices):
        def __init__(self) -> None:
            super().__init__(workspace_root=tmp_path)
            self.history_reads = 0

        def read_context_history(self, *, after_sequence: int = 0, limit: int = 600):  # type: ignore[override]
            self.history_reads += 1
            return super().read_context_history(after_sequence=after_sequence, limit=limit)

    services = _CountingServices()
    fact = UsageFact(
        session_id="s1",
        run_id="r1",
        revision_id="rev1",
        logical_turn="1",
        event_sequence=5,
        dispatch_sequence=4,
        provider_name="openai",
        model_name="gpt-4o",
        usage=ProviderTokenUsage(input_tokens=5_000, output_tokens=200),
        context_window=128_000,
        stored_estimate_tokens=6_000,
    )
    compaction_observer(
        fact,
        make_tool_context(workspace=tmp_path),
        services,
        config=CompactionConfig(enabled=True, threshold_tokens=100_000),
    )
    assert services.history_reads == 0


def test_sqlite_store_sets_synchronous_normal_and_creates_lookup_indexes(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "voidcode.db", create=True)
    try:
        sync_mode = store._connection.execute("PRAGMA synchronous").fetchone()[0]
        assert sync_mode == 1  # NORMAL

        plan_parent = store._connection.execute(
            "EXPLAIN QUERY PLAN SELECT session_id FROM sessions WHERE parent_session_id = ?",
            ("s-parent",),
        ).fetchall()
        assert any("sessions_parent_idx" in str(row) for row in plan_parent)

        plan_conf = store._connection.execute(
            "EXPLAIN QUERY PLAN SELECT request_id FROM action_confirmations WHERE session_id = ? AND status = ?",
            ("s1", "pending"),
        ).fetchall()
        assert any("action_confirmations_session_status_idx" in str(row) for row in plan_conf)
    finally:
        store.close()
