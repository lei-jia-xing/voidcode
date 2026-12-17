"""Offline source discovery and tree-sitter outlines for sym://."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from voidcode.capabilities.files.gitignore import GitIgnoreMatcher
from voidcode.capabilities.files.paths import is_default_ignored
from voidcode.sdk.resources import ResourceDependencyUnavailable, ResourceEnumRequest, ResourceReadCaller, ResourceUnsupported, raise_if_cancelled

try:
    import tree_sitter_language_pack as pack
except ImportError:
    pack = None

_MAX_FILE_BYTES = 512 * 1024
_MAX_SIGNATURE_CHARS = 160


@dataclass(frozen=True, slots=True)
class Source:
    path: Path
    relative: str
    language: str

    @property
    def uri(self) -> str:
        return f"sym://{quote(self.relative)}"


def _syntax():
    if pack is None:
        raise ResourceDependencyUnavailable("sym:// requires tree-sitter-language-pack. Install the syntax extra with uv sync --extra syntax.")
    return pack


def _walk(root: Path, caller: ResourceReadCaller, *, respect_gitignore: bool) -> Iterator[Path]:
    if root.is_file():
        yield root
        return
    if not root.is_dir():
        raise ResourceUnsupported("sym:// requires a regular file or directory")
    workspace = caller.workspace.resolve()
    matcher = GitIgnoreMatcher.load(workspace) if respect_gitignore else None

    def included(path: Path, *, directory: bool) -> bool:
        return (
            not path.name.startswith(".")
            and not path.is_symlink()
            and not is_default_ignored(path.relative_to(root), is_directory=directory)
            and (matcher is None or not matcher.is_ignored(path.relative_to(workspace).as_posix(), is_directory=directory))
        )

    def fail(error: OSError) -> None:
        raise error

    for directory, dirs, files in root.walk(on_error=fail):
        raise_if_cancelled(caller)
        dirs[:] = sorted(name for name in dirs if included(directory / name, directory=True))
        for name in sorted(files):
            raise_if_cancelled(caller)
            path = directory / name
            if included(path, directory=False) and path.is_file():
                yield path


def sources(
    root: Path, caller: ResourceReadCaller, *, respect_gitignore: bool, missing: set[str], request: ResourceEnumRequest | None = None
) -> Iterator[Source]:
    """Only request locally available parsers. The pack can otherwise download on first use."""
    syntax = _syntax()
    available = frozenset(syntax.available_languages())
    workspace = caller.workspace.resolve()
    found = False
    for path in _walk(root, caller, respect_gitignore=respect_gitignore):
        language = syntax.detect_language_from_path(path.name)
        if language is None:
            if path == root:
                raise ResourceUnsupported(f"sym:// cannot determine the language of {path.name}")
            continue
        source = Source(path, path.relative_to(workspace).as_posix(), language)
        if request is not None and not request.matches(source.uri):
            continue
        if language not in available:
            missing.add(language)
            continue
        found = True
        yield source
    if missing and not found:
        raise ResourceDependencyUnavailable(f"sym:// needs local grammars. Run tree_sitter_language_pack.download({sorted(missing)!r}) in Python.")


def outline(source: Source, caller: ResourceReadCaller) -> Iterator[str]:
    """Render an outline with inclusive source lines, excluding function bodies."""
    syntax = _syntax()
    with source.path.open("rb") as stream:
        data = stream.read(_MAX_FILE_BYTES + 1)
    if len(data) > _MAX_FILE_BYTES:
        raise ResourceUnsupported(f"{source.relative} exceeds the 512 KiB symbol index limit")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ResourceUnsupported(f"{source.relative} is not UTF-8") from None
    if "\0" in text:
        raise ResourceUnsupported(f"{source.relative} contains binary data")
    raise_if_cancelled(caller)
    config = syntax.ProcessConfig(language=source.language, imports=False, exports=False)
    try:
        items = syntax.process(text, config).structure
    except syntax.Error as exc:
        raise ResourceDependencyUnavailable(f"sym:// could not parse {source.relative} with the {source.language} grammar: {exc}") from exc
    stack = [(item, 0) for item in reversed(items)]
    while stack:
        raise_if_cancelled(caller)
        item, depth = stack.pop()
        stack.extend((child, depth + 1) for child in reversed(item.children))
        if item.span is None or not item.name:
            continue
        start = item.span.start_line + 1
        end = max(start, item.span.end_line + int(item.span.end_column > 0))
        span = f"L{start}" if start == end else f"L{start}-L{end}"
        signature = " ".join((item.signature or item.name).split())
        if item.name not in signature:
            signature = f"{item.name} {signature}"
        if len(signature) > _MAX_SIGNATURE_CHARS:
            signature = signature[: _MAX_SIGNATURE_CHARS - 1] + "…"
        yield f"{'  ' * min(depth, 8)}{signature}  [{span}]"
