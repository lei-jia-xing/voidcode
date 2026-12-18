"""Offline sym:// discovery, parser boundaries and round trips through the files tools."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from voidcode.core.plugins import PluginRuntime, PluginSource
from voidcode.plugins.repo_map import create_plugin, extractor
from voidcode.sdk import ResourceDependencyUnavailable, ResourceEnumRequest, ResourceReadRequest, ResourceSearchRequest, ResourceUnsupported
from voidcode.sdk.testing import MemoryArtifactStore, make_resource_caller, make_tool_context
from voidcode.sdk.tools import ToolCall, ToolFailure


def _resources(workspace: Path, **config: object) -> MemoryArtifactStore:
    return MemoryArtifactStore(readers=create_plugin(config).resource_readers, caller=make_resource_caller(workspace=workspace))


@pytest.fixture
def syntax(monkeypatch: pytest.MonkeyPatch):
    def process(text, config):
        # The pack reports byte-based, zero-origin, end-exclusive spans.
        assert config["language"] == "python"
        item = SimpleNamespace(name=text, signature=f"def {text}():", span=SimpleNamespace(start_line=6, end_line=8, end_column=0), children=[])
        return SimpleNamespace(structure=[item])

    pack = SimpleNamespace(
        available_languages=lambda: ["python"],
        detect_language_from_path=lambda name: {".py": "python", ".ts": "typescript"}.get(Path(name).suffix),
        ProcessConfig=dict,
        process=process,
    )
    monkeypatch.setattr(extractor, "pack", pack)
    return pack


def test_sym_scope_filters_before_paging_and_does_not_parse_on_glob(tmp_path: Path, syntax: object) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / ".gitignore").write_text("generated/\n")
    (tmp_path / "src/.gitignore").write_text("ignore*.py\n")
    for path in ("src/ignored.py", "src/b.py", "src/a.py", ".hidden.py", "generated/gen.py", "node_modules/deps.py", "src/missing.ts"):
        file = tmp_path / path
        file.parent.mkdir(exist_ok=True)
        file.write_text("example")
    service = _resources(tmp_path, max_files=1)
    page = service.enumerate_resource(ResourceEnumRequest("sym://", pattern="*.py", limit=1))
    assert page.entries[0].uri == "sym://src/a.py"
    assert page.next_offset == 2
    page = service.enumerate_resource(ResourceEnumRequest("sym://", offset=2))
    assert [e.uri for e in page.entries] == ["sym://src/b.py"]
    assert page.next_offset is None
    assert service.read_resource(ResourceReadRequest("sym://src")).body["file_limit_reached"] is True
    assert service.search_resource(ResourceSearchRequest("sym://src", "other")).truncated
    all_files = _resources(tmp_path, respect_gitignore=False).enumerate_resource(ResourceEnumRequest("sym://"))
    assert [e.uri for e in all_files.entries] == ["sym://generated/gen.py", "sym://src/a.py", "sym://src/b.py", "sym://src/ignored.py"]
    page = _resources(tmp_path).read_resource(ResourceReadRequest("sym://"))
    assert "typescript" in page.output.text
    with pytest.raises(ResourceDependencyUnavailable, match="typescript"):
        service.read_resource(ResourceReadRequest("sym://src/missing.ts"))


def test_sym_search_offsets_reopen_the_definition_and_paths_stay_confined(tmp_path: Path, syntax: object) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "a#1.py").write_text("Alpha")
    (root / "b.py").write_text("Beta")
    external = tmp_path / "external.py"
    external.write_text("outside")
    (root / "link.py").symlink_to(external)
    service = _resources(root)
    page = service.search_resource(ResourceSearchRequest("sym://", "^def [ab]", regex=True, ignore_case=True, limit=1))
    assert page.next_offset == 2
    match = page.matches[0]
    assert (match.uri, match.line) == ("sym://a%231.py", 2)
    assert "Alpha" in match.text and "[L7-L8]" in match.text
    reopened = service.read_resource(ResourceReadRequest(match.uri, offset=match.line, limit=1))
    assert reopened.body["raw_content"].rstrip() == match.text
    assert service.search_resource(ResourceSearchRequest("sym://", "outside")).matches == ()
    assert service.read_resource(ResourceReadRequest("sym://absent.py")) is None
    for uri in ("sym://../external.py", "sym://%2e%2e/external.py", "sym://link.py", "sym://a?query"):
        with pytest.raises(ValueError):
            service.read_resource(ResourceReadRequest(uri))


def test_sym_unsupported_and_missing_dependencies_are_visible(tmp_path: Path, syntax: object, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "test.py"
    service = _resources(tmp_path)
    for data in (b"\x00", b"\xff", b"x" * (512 * 1024 + 1)):
        path.write_bytes(data)
        with pytest.raises(ResourceUnsupported):
            service.read_resource(ResourceReadRequest("sym://test.py"))
        assert "Skipped" in service.read_resource(ResourceReadRequest("sym://")).output.text
        assert service.search_resource(ResourceSearchRequest("sym://", "x")).truncated
    monkeypatch.setattr(extractor, "pack", None)
    with pytest.raises(ResourceDependencyUnavailable, match="extra syntax"):
        service.enumerate_resource(ResourceEnumRequest("sym://"))
    monkeypatch.setitem(sys.modules, "tree_sitter_language_pack", None)
    plugins = tuple(PluginSource(plugin_id=name, root=Path("src/voidcode/plugins", name).resolve(), config={}) for name in ("files", "repo_map"))
    ctx = make_tool_context(workspace=tmp_path)
    with PluginRuntime(plugins, workspace=tmp_path, revision_id=ctx.revision_id) as runtime:
        for tool, args in (("read", {}), ("glob", {"pattern": "*"}), ("grep", {"pattern": "x"})):
            result = runtime.invoke(ToolCall(tool, {"path": "sym://", **args}), context=ctx, readonly=True).result
            assert isinstance(result, ToolFailure)
            assert result.diagnostics.details["reason"] == "resource_dependency_unavailable"
            assert "uv sync --extra syntax" in result.error


def test_real_python_and_typescript_outlines_when_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    syntax = pytest.importorskip("tree_sitter_language_pack")
    if not {"python", "typescript"}.issubset(syntax.available_languages()):
        pytest.skip("requires preinstalled Python and TypeScript grammars")
    (tmp_path / "p.py").write_text("class First:\n    @staticmethod\n    def second():\n        return 42\n")
    (tmp_path / "t.ts").write_text("export const other = () => 42;\n")
    service = _resources(tmp_path)
    text = service.read_resource(ResourceReadRequest("sym://")).output.text
    assert "class First:" in text and "  def second():  [L3-L4]" in text
    assert "return 42" not in text
    assert service.search_resource(ResourceSearchRequest("sym://", "other")).matches[0].uri == "sym://t.ts"


def test_sym_config_is_strict() -> None:
    for config in ({"max_files": 0}, {"respect_gitignore": 1}, {"extra": True}):
        with pytest.raises(ValueError):
            create_plugin(config)


def test_filtered_search_finds_and_reopens_a_symbol_beyond_the_first_200_files(
    tmp_path: Path, syntax: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "src"
    root.mkdir()
    for n in range(201):
        (root / f"file-{n:03d}.py").write_text("Skipped")
    (root / "not-cached.ts").write_text("MissingGrammar")
    target = root / "lib"
    target.mkdir()
    (target / "entry#1.py").write_text("Needle")
    (target / "new.py").write_text("NeedleToo")
    monkeypatch.setitem(sys.modules, "tree_sitter_language_pack", syntax)
    plugins = tuple(PluginSource(plugin_id=name, root=Path("src/voidcode/plugins", name).resolve(), config={}) for name in ("files", "repo_map"))
    ctx = make_tool_context(workspace=tmp_path)
    with PluginRuntime(plugins, workspace=tmp_path, revision_id=ctx.revision_id) as runtime:

        def invoke(tool: str, **args: object):
            return runtime.invoke(ToolCall(tool, args), context=ctx, readonly=True).result

        search = {"path": "sym://src", "pattern": "Needle"}
        capped = invoke("grep", **search)
        assert capped.body.match_count == 0 and capped.output.bounds.partial
        assert "limit reached (200)" in capped.output.text and capped.body.next_offset is None
        found = invoke("grep", **search, include=["*.py"], exclude=["src/file-*.py", "new.py"])
        assert not found.output.bounds.partial
        (hit,) = found.body.as_payload()["matches"]
        assert (hit["file"], hit["line"]) == ("sym://src/lib/entry%231.py", 2)
        reopened = invoke("read", path=hit["file"], offset=hit["line"], limit=1)
        assert "def Needle():" in reopened.output.text
        selected = invoke("grep", **search, include=["src/lib/entry#?.py"])
        assert selected.body.as_payload()["matches"] == [hit]
        first = invoke("grep", **search, include=["src/lib/*.py"], limit=1)
        assert first.body.next_offset == 2
        second = invoke("grep", **search, include=["src/lib/*.py"], limit=1, offset=first.body.next_offset)
        assert second.body.next_offset is None and "NeedleToo" in second.output.text


def test_incomplete_sym_search_is_visible_even_without_matches(tmp_path: Path, syntax: object, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.py").write_text("alpha")
    (tmp_path / "b.ts").write_text("beta")
    (tmp_path / "c.py").write_text("gamma")
    monkeypatch.setitem(sys.modules, "tree_sitter_language_pack", syntax)
    plugins = (
        PluginSource(plugin_id="files", root=Path("src/voidcode/plugins/files").resolve(), config={}),
        PluginSource(plugin_id="repo_map", root=Path("src/voidcode/plugins/repo_map").resolve(), config={"max_files": 1}),
    )
    ctx = make_tool_context(workspace=tmp_path)
    with PluginRuntime(plugins, workspace=tmp_path, revision_id=ctx.revision_id) as runtime:

        def search(tool, pattern):
            return runtime.invoke(ToolCall(tool, {"path": "sym://", "pattern": pattern}), context=ctx, readonly=True).result

        result = search("grep", "gamma")
        assert result.body.match_count == 0 and result.body.truncated
        assert "limit reached (1)" in result.output.text and "typescript" in result.output.presentation
        assert "typescript" in result.body.as_payload()["partial_reason"]
        assert result.body.next_offset is None
        listing = search("glob", "*")
        assert listing.output.bounds.partial and "typescript" in listing.output.text
        python_only = search("glob", "*.py")
        assert not python_only.output.bounds.partial
        assert python_only.body.matches == ("sym://a.py", "sym://c.py")
