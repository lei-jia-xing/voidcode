"""Shared search tools validate once and preserve real file-search behavior."""

import io
import os
from pathlib import Path

import pytest

from tests.fixtures.fake_services import FakeServices
from tests.fixtures.narrowing import as_mapping, as_sequence
from voidcode.capabilities.files.glob_tool import GlobTool
from voidcode.capabilities.files.grep_tool import GrepTool
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import AbortSignal
from voidcode.sdk.testing import make_tool_context
from voidcode.sdk.tools import ToolCall, ToolFailure


def invoke(tool, workspace, arguments):
    context = ToolContext(workspace=workspace, session_id="session", run_id="run", invocation_id="inv", revision_id="rev", actor="model")
    return tool.invoke(ToolCall(tool.definition.name, arguments), context=context, services=None)


@pytest.mark.parametrize("tool", [GlobTool(), GrepTool()])
def test_search_invalid_path_is_typed(tmp_path: Path, tool) -> None:
    result = invoke(tool, tmp_path, {"pattern": "example", "path": "bad\x00path"})
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.details["reason"] == "invalid_path"


@pytest.mark.parametrize("tool", [GlobTool(), GrepTool()])
@pytest.mark.parametrize(
    "extra",
    [
        {"limit": 5001},
        {"limit": 0},
        {"limit": True},
        {"limit": "5"},
        {"path": 1},
        {"unknown": True},
        {"respect_gitignore": "false"},
    ],
)
def test_search_rejects_invalid_arguments(tmp_path: Path, tool, extra):
    result = invoke(tool, tmp_path, {"pattern": "example", **extra})
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.kind == "tool_input_validation"


def test_glob_defaults_to_workspace_and_returns_nested_matches(tmp_path: Path):
    (tmp_path / "root.txt").write_text("root")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "nested.txt").write_text("nested")
    result = invoke(GlobTool(), tmp_path, {"pattern": "**/*.txt"})
    assert result.status == "ok"
    payload = result.body.as_payload()
    assert set(payload["matches"]) == {"root.txt", "src/nested.txt"}
    assert payload["path"] == "."
    assert payload["truncated"] is False


@pytest.mark.parametrize("external", [False, True])
def test_glob_requires_directory_search_path(tmp_path: Path, external: bool):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = (tmp_path if external else workspace) / "file.txt"
    target.write_text("text")
    result = invoke(GlobTool(), workspace, {"pattern": "*", "path": str(target)})
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.details["reason"] == "search_path_not_directory"
    assert "path must be a directory" in result.error


def test_glob_external_directory_returns_absolute_matches(tmp_path: Path):
    workspace = tmp_path / "workspace"
    external = tmp_path / "external"
    workspace.mkdir()
    external.mkdir()
    target = external / "file.txt"
    target.write_text("text")
    result = invoke(GlobTool(), workspace, {"pattern": "*", "path": str(external)})
    assert result.status == "ok"
    assert result.body.as_payload()["matches"] == [str(target)]


def test_grep_default_path_and_immutable_filters_work(tmp_path: Path):
    (tmp_path / "root.txt").write_text("needle\n")
    (tmp_path / "other.py").write_text("needle\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "skip.txt").write_text("needle\n")
    result = invoke(GrepTool(), tmp_path, {"pattern": "needle", "include": ["*.txt"], "exclude": ["src/*"]})
    assert result.status == "ok"
    payload = result.body.as_payload()
    assert [match["file"] for match in payload["matches"]] == ["root.txt"]
    assert payload["path"] == "."
    input_schema = as_mapping(GrepTool.definition.input_schema, what="grep input_schema")
    required = as_sequence(input_schema["required"], what="required")
    assert "path" not in required


def test_grep_offset_pages_matching_lines(tmp_path: Path) -> None:
    (tmp_path / "matches.txt").write_text("needle first\nskip\nneedle second\nneedle third\n", encoding="utf-8")
    result = invoke(GrepTool(), tmp_path, {"pattern": "needle", "offset": 2, "limit": 1})
    assert result.status == "ok"
    payload = result.body.as_payload()
    assert payload["matches"][0]["line"] == 3
    assert payload["matches"][0]["text"] == "needle second"
    assert payload["next_offset"] == 3
    assert payload["truncated"] is True


@pytest.mark.parametrize("context", [0, 2])
def test_grep_zero_width_columns_and_overlapping_context(tmp_path: Path, context: int) -> None:
    (tmp_path / "lines.txt").write_bytes("one\r\n文aa\ra\nlast".encode())
    result = invoke(GrepTool(), tmp_path, {"pattern": "(?=a)|a", "regex": True, "context": context})
    assert result.status == "ok"
    first, second, last = result.body.matches
    assert [(m.line, m.columns) for m in result.body.matches] == [(2, (2, 2, 3, 3)), (3, (1, 1)), (4, (2, 2))]
    if context:
        assert first.after == ((3, "a"), (4, "last"))
        assert second.before == ((1, "one"), (2, "文aa"))
        assert last.before == ((2, "文aa"), (3, "a"))
        assert last.after == ()
    else:
        assert all(not m.before and not m.after for m in result.body.matches)


def test_grep_cancel_during_lookahead_does_not_return_partial_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    signal = AbortSignal()
    path = tmp_path / "target.txt"
    path.touch()
    original = Path.open

    class CancellingFile(io.StringIO):
        def readline(self, size: int = -1) -> str:
            if self.tell():
                signal.set_cancelled(True)
            return super().readline(size)

    def open_file(self: Path, *args, **kwargs):
        return CancellingFile("hit\nafter\n") if self == path else original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_file)
    ctx = make_tool_context(workspace=tmp_path, abort_signal=signal)
    call = ToolCall("grep", {"pattern": "hit", "context": 2})
    result = GrepTool().invoke(call, context=ctx, services=None)
    assert isinstance(result, ToolFailure) and result.execution is not None
    assert result.output.bounds.partial


@pytest.mark.parametrize("tool,pattern", [(GlobTool(), "*.txt"), (GrepTool(), "needle")])
def test_search_limit_reports_an_incomplete_page(tmp_path: Path, tool, pattern):
    for name in ("first.txt", "second.txt"):
        (tmp_path / name).write_text("needle\n")
    result = invoke(tool, tmp_path, {"pattern": pattern, "limit": 1})
    assert result.status == "ok"
    assert result.output.bounds.truncated is True
    assert result.output.bounds.partial is True
    assert "[TRUNCATED]" not in result.output.text


@pytest.mark.parametrize("failure", ["walk", "read"])
def test_grep_reports_io_failure_instead_of_empty_search(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    target = tmp_path / "input.txt"
    target.write_text("needle\n", encoding="utf-8")
    if failure == "walk":

        def failed_walk(self, *, on_error, **kwargs):
            on_error(PermissionError("unreadable directory"))
            return iter(())

        monkeypatch.setattr(Path, "walk", failed_walk)
    else:
        original_open = Path.open

        def failed_open(self, *args, **kwargs):
            if self == target:
                raise PermissionError("unreadable file")
            return original_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", failed_open)
    result = invoke(GrepTool(), tmp_path, {"pattern": "needle"})
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.details["reason"] == "search_io_error"
    assert "grep search failed" in result.error


@pytest.mark.parametrize("pattern,expected", [("*.py", {"a.py"}), ("**/*.py", {"a.py", "sub/b.py"}), ("sub/*.py", {"sub/b.py"})])
def test_glob_standard_path_patterns_and_ignored_directories(tmp_path: Path, pattern: str, expected: set[str]) -> None:
    for name in ["a.py", "sub/b.py", "node_modules/ignored.py", ".git/ignored.py"]:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("content", encoding="utf-8")
    result = invoke(GlobTool(), tmp_path, {"pattern": pattern})
    assert set(result.body.matches) == expected


def test_glob_reports_directory_scan_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def failed_walk(self, *, on_error, **kwargs):
        on_error(PermissionError("unreadable directory"))
        return iter(())

    monkeypatch.setattr(Path, "walk", failed_walk)
    result = invoke(GlobTool(), tmp_path, {"pattern": "**/*.py"})
    assert isinstance(result, ToolFailure)
    assert "unreadable directory" in result.error
    assert result.output.bounds.partial is True


def test_glob_preserves_best_partial_matches_on_walk_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "src"
    (root / "a").mkdir(parents=True)
    for path in (root / "z.py", root / "y.py", root / "a" / "x.py"):
        path.touch()
        os.utime(path, (1_700_000_000, 1_700_000_000))

    def partial_walk(self, *, on_error):
        yield self, ["a"], ["z.py", "y.py"]
        yield self / "a", [], ["x.py"]
        on_error(PermissionError("unreadable subdirectory"))

    monkeypatch.setattr(Path, "walk", partial_walk)
    result = invoke(GlobTool(), tmp_path, {"pattern": "**/*.py", "path": "src", "limit": 2})
    assert isinstance(result, ToolFailure)
    assert result.output.bounds.partial and result.output.bounds.truncated
    assert result.body.matches == ("src/a/x.py", "src/y.py")
    assert result.body.search_error == "unreadable subdirectory"


def test_glob_cancellation_during_scan_stops_before_the_next_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    signal = AbortSignal()
    first = tmp_path.resolve() / "a.py"
    second = first.with_name("b.py")
    first.touch()
    second.touch()
    original_stat = Path.stat

    def cancel_on_stat(self: Path, **kwargs) -> os.stat_result:
        if self == first:
            signal.set_cancelled(True)
        assert self != second
        return original_stat(self, **kwargs)

    monkeypatch.setattr(Path, "stat", cancel_on_stat)
    context = make_tool_context(workspace=tmp_path, abort_signal=signal)
    result = GlobTool().invoke(ToolCall("glob", {"pattern": "*.py"}), context=context, services=FakeServices(workspace_root=tmp_path))
    assert isinstance(result, ToolFailure) and result.execution is not None
    assert result.output.bounds.partial and "cancelled" in result.error


@pytest.mark.parametrize("pattern", ["../*.py", "/tmp/*.py"])
def test_glob_requires_patterns_relative_to_search_directory(tmp_path: Path, pattern: str) -> None:
    result = invoke(GlobTool(), tmp_path, {"pattern": pattern})
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.kind == "tool_input_validation"
    assert "must be relative" in result.error


def test_grep_and_glob_do_not_prematurely_truncate_on_output_bytes(tmp_path: Path) -> None:
    long_line = "needle " + ("x" * 1000)
    lines = [f"{long_line} line {i}" for i in range(80)]
    (tmp_path / "large.txt").write_text("\n".join(lines), encoding="utf-8")

    grep_result = invoke(GrepTool(), tmp_path, {"pattern": "needle", "limit": 80})
    assert grep_result.status == "ok"
    assert len(grep_result.body.matches) == 80
    assert grep_result.output.bounds.truncated is False
    assert grep_result.body.truncated is False
    assert "[TRUNCATED]" not in grep_result.output.text

    glob_dir = tmp_path / "glob_dir"
    glob_dir.mkdir()
    nested_dir = glob_dir / ("d1_" + "a" * 100) / ("d2_" + "b" * 100) / ("d3_" + "c" * 100) / ("d4_" + "d" * 100)
    nested_dir.mkdir(parents=True)
    for i in range(100):
        (nested_dir / f"file_{i:03d}.txt").write_text("data")

    glob_result = invoke(GlobTool(), glob_dir, {"pattern": "**/*.txt", "limit": 100})
    assert glob_result.status == "ok"
    assert len(glob_result.body.matches) == 100
    assert glob_result.output.bounds.truncated is False
    assert glob_result.body.truncated is False

    # When limit is smaller than total results, both truncate at limit:
    grep_limited = invoke(GrepTool(), tmp_path, {"pattern": "needle", "limit": 79})
    assert grep_limited.status == "ok"
    assert len(grep_limited.body.matches) == 79
    assert grep_limited.output.bounds.truncated is True
    assert grep_limited.body.truncated is True
    assert "[TRUNCATED]" not in grep_limited.output.text

    glob_limited = invoke(GlobTool(), glob_dir, {"pattern": "**/*.txt", "limit": 99})
    assert glob_limited.status == "ok"
    assert len(glob_limited.body.matches) == 99
    assert glob_limited.output.bounds.truncated is True
    assert glob_limited.body.truncated is True
    assert "[TRUNCATED]" not in glob_limited.output.text


_IGNORED_SEARCH_DIRS = ("target", ".venv", "vendor", "node_modules", "build", "dist", "__pycache__", ".git")


def test_glob_and_grep_skip_the_same_default_directories(tmp_path: Path) -> None:
    for directory in _IGNORED_SEARCH_DIRS:
        (tmp_path / directory).mkdir(parents=True, exist_ok=True)
        (tmp_path / directory / "skip.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "keep.txt").write_text("needle\n", encoding="utf-8")

    glob_payload = invoke(GlobTool(), tmp_path, {"pattern": "**/*.txt"}).body.as_payload()
    grep_payload = invoke(GrepTool(), tmp_path, {"pattern": "needle"}).body.as_payload()

    assert glob_payload["matches"] == ["src/keep.txt"]
    assert [match["file"] for match in grep_payload["matches"]] == ["src/keep.txt"]


@pytest.mark.parametrize("directory", ["vendor", "target"])
def test_explicit_path_searches_a_default_ignored_directory(tmp_path: Path, directory: str) -> None:
    (tmp_path / directory / "sub").mkdir(parents=True)
    (tmp_path / directory / "sub" / "kept.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / directory / "top.txt").write_text("needle\n", encoding="utf-8")

    glob_payload = invoke(GlobTool(), tmp_path, {"pattern": "**/*.txt", "path": directory}).body.as_payload()
    grep_payload = invoke(GrepTool(), tmp_path, {"pattern": "needle", "path": directory}).body.as_payload()

    expected = {f"{directory}/sub/kept.txt", f"{directory}/top.txt"}
    assert set(glob_payload["matches"]) == expected
    assert {match["file"] for match in grep_payload["matches"]} == expected


def test_glob_limit_keeps_the_newest_matches(tmp_path: Path) -> None:
    for name, modified in (("a_old.txt", 1_000_000), ("b_mid.txt", 2_000_000), ("c_new.txt", 3_000_000)):
        target = tmp_path / name
        target.write_text("data", encoding="utf-8")
        os.utime(target, (modified, modified))

    result = invoke(GlobTool(), tmp_path, {"pattern": "*.txt", "limit": 2})
    assert result.status == "ok"
    payload = result.body.as_payload()
    assert payload["matches"] == ["c_new.txt", "b_mid.txt"]
    assert payload["truncated"] is True


def test_glob_and_grep_share_matcher_and_hidden_defaults(tmp_path: Path) -> None:
    (tmp_path / "visible.py").write_text("needle\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "nested.py").write_text("needle\n", encoding="utf-8")
    (tmp_path / ".hidden.py").write_text("needle\n", encoding="utf-8")

    glob_all = set(invoke(GlobTool(), tmp_path, {"pattern": "**/*.py"}).body.matches)
    grep_all = {match.file for match in invoke(GrepTool(), tmp_path, {"pattern": "needle", "include": ["*.py"]}).body.matches}
    assert glob_all == {"visible.py", "sub/nested.py", ".hidden.py"}
    assert grep_all == glob_all

    glob_visible = set(invoke(GlobTool(), tmp_path, {"pattern": "**/*.py", "include_hidden": False}).body.matches)
    grep_visible = {
        match.file for match in invoke(GrepTool(), tmp_path, {"pattern": "needle", "include": ["*.py"], "include_hidden": False}).body.matches
    }
    assert glob_visible == {"visible.py", "sub/nested.py"}
    assert grep_visible == glob_visible

    # One dialect: an anchored pattern matches only the directory's direct children.
    anchored = invoke(GrepTool(), tmp_path, {"pattern": "needle", "include": ["sub/*.py"]})
    assert {match.file for match in anchored.body.matches} == {"sub/nested.py"}


def test_grep_reports_undecodable_files_instead_of_hiding_them(tmp_path: Path) -> None:
    (tmp_path / "a_good.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "b_binary.bin").write_bytes(b"needle \xff\xfe\n")

    result = invoke(GrepTool(), tmp_path, {"pattern": "needle"})
    assert result.status == "ok"
    payload = result.body.as_payload()
    assert [match["file"] for match in payload["matches"]] == ["a_good.txt"]
    assert payload["skipped_undecodable"] == 1
    assert "Skipped 1 file(s) that are not UTF-8 text." in result.output.text


def test_glob_and_grep_accept_explicit_null_path_as_workspace_root(tmp_path: Path) -> None:
    (tmp_path / "sample.txt").write_text("needle\n", encoding="utf-8")

    glob_res = invoke(GlobTool(), tmp_path, {"pattern": "*.txt", "path": None})
    assert glob_res.status == "ok"
    assert glob_res.body.matches == ("sample.txt",)

    grep_res = invoke(GrepTool(), tmp_path, {"pattern": "needle", "path": None})
    assert grep_res.status == "ok"
    assert [match.file for match in grep_res.body.matches] == ["sample.txt"]


def test_subdirectory_search_keeps_glob_and_grep_filter_roots_distinct(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "nested").mkdir(parents=True)
    (tmp_path / ".gitignore").write_text("/src/nested/drop.py\n")
    for name in ("keep.py", "drop.py", ".hidden.py"):
        (src / "nested" / name).write_text("needle\n")

    scope = {"path": "src", "respect_gitignore": True, "include_hidden": False}
    glob = invoke(GlobTool(), tmp_path, {**scope, "pattern": "nested/*.py"})
    grep = invoke(GrepTool(), tmp_path, {**scope, "pattern": "needle", "include": ["src/nested/*.py"]})
    assert glob.body.matches == ("src/nested/keep.py",)
    assert [match.file for match in grep.body.matches] == ["src/nested/keep.py"]
    assert invoke(GlobTool(), tmp_path, {**scope, "pattern": "src/nested/*.py"}).body.matches == ()
    assert invoke(GrepTool(), tmp_path, {**scope, "pattern": "needle", "include": ["nested/*.py"]}).body.matches == ()


def test_grep_explicit_file_bypasses_directory_rules_and_obeys_filters(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("*.py\n")
    (tmp_path / ".sample.py").write_text("needle\n")
    args = {"path": ".sample.py", "pattern": "needle", "respect_gitignore": True, "include_hidden": False}
    result = invoke(GrepTool(), tmp_path, args)
    assert [match.file for match in result.body.matches] == [".sample.py"]
    assert invoke(GrepTool(), tmp_path, {**args, "exclude": ["*.py"]}).body.matches == ()


def test_glob_pattern_with_explicit_ignored_directory_prefix_finds_matches(tmp_path: Path) -> None:
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "run1.jsonl").write_text("{}\n", encoding="utf-8")
    (tmp_path / "logs" / "node_modules").mkdir()
    (tmp_path / "logs" / "node_modules" / "skip.jsonl").write_text("{}\n", encoding="utf-8")

    # Generic recursive glob still skips default-ignored directories.
    generic = invoke(GlobTool(), tmp_path, {"pattern": "**/*.jsonl"})
    assert generic.body.matches == ()

    # Explicitly naming the directory prefix in pattern descends into it, while still skipping nested ignored dirs.
    direct = invoke(GlobTool(), tmp_path, {"pattern": "logs/run1.jsonl"})
    assert direct.body.matches == ("logs/run1.jsonl",)

    under_logs = invoke(GlobTool(), tmp_path, {"pattern": "logs/**/*.jsonl"})
    assert under_logs.body.matches == ("logs/run1.jsonl",)
