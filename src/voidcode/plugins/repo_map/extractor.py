"""Offline source discovery and tree-sitter outlines for sym://."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from voidcode.capabilities.files.gitignore import GitIgnoreMatcher
from voidcode.capabilities.files.paths import DEFAULT_IGNORE_PATTERNS, matches_path_filters
from voidcode.sdk.resources import (
    ResourceDependencyUnavailable,
    ResourceEnumRequest,
    ResourceReadCaller,
    ResourceSearchRequest,
    ResourceUnsupported,
    raise_if_cancelled,
)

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
    try:
        import tree_sitter_language_pack as pack
    except ImportError:
        raise ResourceDependencyUnavailable(
            "sym:// requires tree-sitter-language-pack. Install the syntax extra with uv sync --extra syntax."
        ) from None
    return pack


def _walk(root: Path, caller: ResourceReadCaller, *, respect_gitignore: bool, search: ResourceSearchRequest | None) -> Iterator[tuple[Path, str]]:
    workspace = caller.workspace.resolve()

    def selected(relative: str) -> bool:
        return search is None or matches_path_filters(relative, include=search.include, exclude=search.exclude)

    if root.is_file():
        relative = root.relative_to(workspace).as_posix()
        if selected(relative):
            yield root, relative
        return
    if not root.is_dir():
        raise ResourceUnsupported("sym:// requires a regular file or directory")
    matcher = GitIgnoreMatcher.load(workspace) if respect_gitignore else None

    def fail(error: OSError) -> None:
        raise error

    for directory, dirs, files in root.walk(on_error=fail):
        raise_if_cancelled(caller)
        prefix = directory.relative_to(workspace)
        dirs[:] = sorted(
            name
            for name in dirs
            if not name.startswith(".")
            and name not in DEFAULT_IGNORE_PATTERNS
            and not (directory / name).is_symlink()
            and (matcher is None or not matcher.is_ignored((prefix / name).as_posix(), is_directory=True))
        )
        for name in sorted(files):
            raise_if_cancelled(caller)
            relative = (prefix / name).as_posix()
            if name.startswith(".") or not selected(relative):
                continue
            if matcher is not None and matcher.is_ignored(relative, is_directory=False):
                continue
            path = directory / name
            if path.is_file(follow_symlinks=False):
                yield path, relative


def sources(
    root: Path,
    caller: ResourceReadCaller,
    *,
    respect_gitignore: bool,
    missing: set[str],
    request: ResourceEnumRequest | ResourceSearchRequest | None = None,
) -> Iterator[Source]:
    """Only request locally available parsers. The pack can otherwise download on first use."""
    syntax = _syntax()
    available = frozenset(syntax.available_languages())
    search = request if isinstance(request, ResourceSearchRequest) else None
    found = False
    for path, relative in _walk(root, caller, respect_gitignore=respect_gitignore, search=search):
        language = syntax.detect_language_from_path(path.name)
        if language is None:
            if path == root:
                raise ResourceUnsupported(f"sym:// cannot determine the language of {path.name}")
            continue
        source = Source(path, relative, language)
        if isinstance(request, ResourceEnumRequest) and not request.matches(source.uri):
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
