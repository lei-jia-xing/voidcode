"""Optional, workspace-confined tree-sitter symbol maps."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from itertools import islice
from pathlib import Path
from urllib.parse import unquote

from pydantic import BaseModel, ConfigDict, Field

from voidcode.capabilities.files.paths import resolve_workspace_path
from voidcode.sdk.plugin import Plugin, parse_plugin_config
from voidcode.sdk.resources import (
    ResourceEnumEntry,
    ResourceEnumPage,
    ResourceEnumRequest,
    ResourcePage,
    ResourceReadCaller,
    ResourceReader,
    ResourceReaderServices,
    ResourceReadRequest,
    ResourceSearchMatch,
    ResourceSearchPage,
    ResourceSearchRequest,
    ResourceUnsupported,
    enumeration_page,
    raise_if_cancelled,
    render_text_window_page,
    search_page,
)

from .extractor import Source, outline, sources


class RepoMapConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    respect_gitignore: bool = True
    max_files: int = Field(default=200, ge=1, le=2000)


def _target(uri: str, caller: ResourceReadCaller) -> Path | None:
    raise_if_cancelled(caller)
    suffix = uri.partition("://")[2]
    path = unquote(suffix, errors="strict")
    if "?" in suffix or "#" in suffix or Path(path).is_absolute() or ".." in Path(path).parts:
        raise ValueError("sym:// expects a workspace-relative path without queries or fragments")
    root, _ = resolve_workspace_path(caller.workspace, path, allow_outside_workspace=False)
    return root if root.exists() else None


def _partial_reason(missing: tuple[str, ...], *, limit: int | None = None, skipped: int = 0) -> str | None:
    notes: list[str] = []
    if limit is not None:
        notes.append(f"File limit reached ({limit}). Results are incomplete. Narrow the directory or use grep with include/exclude.")
    if missing:
        languages = ", ".join(missing[:6]) + (" and others" if len(missing) > 6 else "")
        notes.append(f"Skipped files without local grammars ({languages}).")
    if skipped:
        notes.append(f"Skipped {skipped} unsupported file(s). Read the directory outline for details.")
    return " ".join(notes) or None


@dataclass(frozen=True, slots=True)
class _Scope:
    files: tuple[Source, ...]
    missing: tuple[str, ...]
    limited: bool
    single: bool

    def lines(self, caller: ResourceReadCaller) -> Iterator[str]:
        if not self.single:
            yield f"# Repository symbol map ({len(self.files)} files)"
        for source in self.files:
            yield f"## {source.uri} ({source.language})"
            try:
                yield from outline(source, caller)
            except ResourceUnsupported as exc:
                if self.single:
                    raise
                yield f"Skipped: {exc}"


def _make_sym_reader(cfg: RepoMapConfig) -> ResourceReader:
    def scope(request: ResourceReadRequest | ResourceSearchRequest, caller: ResourceReadCaller) -> _Scope | None:
        root = _target(request.uri, caller)
        if root is None:
            return None
        missing: set[str] = set()
        filters = request if isinstance(request, ResourceSearchRequest) else None
        candidates = sources(root, caller, respect_gitignore=cfg.respect_gitignore, missing=missing, request=filters)
        files = tuple(islice(candidates, cfg.max_files + 1))
        return _Scope(files[: cfg.max_files], tuple(sorted(missing)), len(files) > cfg.max_files, root.is_file())

    def read_sym(request: ResourceReadRequest, caller: ResourceReadCaller, _services: ResourceReaderServices) -> ResourcePage | None:
        target = scope(request, caller)
        if target is None:
            return None
        limit = min(request.limit or 2000, 2000)
        window = islice(target.lines(caller), request.offset - 1, request.offset + limit)
        return render_text_window_page(
            uri=request.uri,
            text="".join(f"{line}\n" for line in window),
            resource_type="repo_map_file" if target.single else "repo_map",
            offset=request.offset,
            limit=limit,
            partial_reason=_partial_reason(target.missing, limit=cfg.max_files if target.limited else None),
            extra_body={"file_count": len(target.files), "file_limit_reached": target.limited, "missing_grammars": target.missing},
        )

    def enumerate_sym(request: ResourceEnumRequest, caller: ResourceReadCaller, _services: ResourceReaderServices) -> ResourceEnumPage | None:
        root = _target(request.uri, caller)
        if root is None:
            return None
        missing: set[str] = set()
        files = sources(root, caller, respect_gitignore=cfg.respect_gitignore, missing=missing, request=request)
        page = enumeration_page(request, (ResourceEnumEntry(file.uri, file.language) for file in files))
        return replace(page, partial_reason=_partial_reason(tuple(sorted(missing)))) if missing else page

    def search_sym(request: ResourceSearchRequest, caller: ResourceReadCaller, _services: ResourceReaderServices) -> ResourceSearchPage | None:
        target = scope(request, caller)
        if target is None:
            return None
        skipped = 0

        def matches() -> Iterator[ResourceSearchMatch]:
            nonlocal skipped
            for source in target.files:
                try:
                    # Offset 1 of every file outline is its heading. L<n> addresses the source.
                    yield from request.matching_lines(outline(source, caller), caller, uri=source.uri, start=2)
                except ResourceUnsupported:
                    if target.single:
                        raise
                    skipped += 1

        page = search_page(request, matches())
        reason = _partial_reason(target.missing, limit=cfg.max_files if target.limited else None, skipped=skipped)
        return replace(page, truncated=True, partial_reason=reason) if reason else page

    return ResourceReader(
        scheme="sym",
        handler=read_sym,
        line_paging=True,
        inventory_uri="sym://",
        detail="Local tree-sitter outlines. Read sym://[path] for definitions and source line ranges. Use glob for files and grep for signatures.",
        enumerate=enumerate_sym,
        search=search_sym,
        pattern_filter=True,
        search_path_filter=True,
    )


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    return Plugin(resource_readers=(_make_sym_reader(parse_plugin_config(config, "repo_map", RepoMapConfig)),))
