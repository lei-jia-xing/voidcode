"""Read, enumerate and search the same forge documents through the SDK."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice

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
    enumeration_page,
    raise_if_cancelled,
    render_text_window_page,
    search_page,
)

from .api import Discussion, Run, Scheme, comments, detail, diff, jobs, listing
from .backend import ForgeClient, NotFound, connect
from .config import ForgeConfig


@dataclass(frozen=True, slots=True)
class _Reader:
    config: ForgeConfig
    scheme: Scheme
    description: str
    child: str | None = None

    def _parse(self, uri: str) -> tuple[int | None, bool]:
        suffix = uri.partition("://")[2]
        if not suffix:
            return None, False
        number, sep, child = suffix.partition("/")
        if not re.fullmatch("[1-9][0-9]{0,19}", number) or (sep and child != self.child):
            raise ValueError(f"invalid {self.scheme}:// URI. {self.description}")
        return int(number), bool(sep)

    def _entry(self, api: ForgeClient, item: Discussion | Run) -> ResourceEnumEntry:
        if isinstance(item, Run):
            number, by = item.id, item.ref
        else:
            number, by = item.number, item.author.name if item.author else None
        label = f"[{item.state}] {item.title}"
        if by:
            label += f" ({by})"
        return ResourceEnumEntry(f"{self.scheme}://{number}", " ".join(api.redact(label).split())[:500])

    def _index(self, api: ForgeClient) -> Iterator[ResourceEnumEntry]:
        for item in listing(api, self.scheme):
            yield self._entry(api, item)

    def _document(self, api: ForgeClient, number: int | None, child: bool) -> Iterator[str]:
        if number is None:
            yield f"# {self.scheme} index for {api.repo}"
            for entry in self._index(api):
                yield f"- {entry.uri} {entry.label}"
            return
        if child:
            if self.scheme == "pr":
                yield diff(api, number)
            else:
                yield from jobs(api, number, logs=True)
            return
        item = detail(api, self.scheme, number)
        entry = self._entry(api, item)
        yield f"# {entry.uri} {entry.label}"
        if item.url:
            yield item.url
        if self.child:
            yield f"{entry.uri}/{self.child}"
        if isinstance(item, Run):
            if item.sha:
                yield f"Commit {item.sha}"
            try:
                yield from jobs(api, item.id, logs=False)
            except NotFound:
                yield "[Jobs unavailable (404)]"
        else:
            head = item.head.ref if item.head else item.source_branch
            base = item.base.ref if item.base else item.target_branch
            if head and base:
                yield f"{head} -> {base}"
            if item.body:
                yield item.body
            yield from comments(api, self.scheme, item)

    def _lines(self, api: ForgeClient, number: int | None, child: bool) -> Iterator[str]:
        for block in self._document(api, number, child):
            for line in block.splitlines():
                raise_if_cancelled(api.caller)
                yield api.redact(line)

    def read(self, request: ResourceReadRequest, caller: ResourceReadCaller, _services: ResourceReaderServices) -> ResourcePage | None:
        number, child = self._parse(request.uri)
        limit = min(request.limit or 2000, 2000)
        with connect(self.config, caller) as api:
            try:
                lines = islice(self._lines(api, number, child), request.offset - 1, request.offset + limit)
                text = "".join(f"{line}\n" for line in lines)
            except NotFound:
                return None
            return render_text_window_page(
                uri=request.uri,
                text=text,
                resource_type=f"forge_{self.scheme}" + ("_index" if number is None else f"_{self.child}" if child else ""),
                offset=request.offset,
                limit=limit,
                extra_body={"repo": api.repo, "number": number},
            )

    def enumerate(self, request: ResourceEnumRequest, caller: ResourceReadCaller, _services: ResourceReaderServices) -> ResourceEnumPage | None:
        number, child = self._parse(request.uri)
        if child:
            raise ValueError("enumerate the parent resource to list its documents")
        with connect(self.config, caller) as api:
            try:
                if number is None:
                    return enumeration_page(request, self._index(api), apply_pattern=True)
                entry = self._entry(api, detail(api, self.scheme, number))
            except NotFound:
                return None
            entries = [entry]
            if self.child:
                entries.append(ResourceEnumEntry(f"{entry.uri}/{self.child}", self.child))
            return enumeration_page(request, entries, apply_pattern=True)

    def search(self, request: ResourceSearchRequest, caller: ResourceReadCaller, _services: ResourceReaderServices) -> ResourceSearchPage | None:
        number, child = self._parse(request.uri)

        def matches(api: ForgeClient) -> Iterator[ResourceSearchMatch]:
            if number is None:
                pattern = request.compile_pattern()
                for entry in self._index(api):
                    text = f"{entry.uri} {entry.label}"
                    if pattern.search(text):
                        yield ResourceSearchMatch(entry.uri, text, line=1)
                return
            yield from request.matching_lines(self._lines(api, number, child), caller)

        with connect(self.config, caller) as api:
            try:
                return search_page(request, matches(api))
            except NotFound:
                return None

    def reader(self) -> ResourceReader:
        return ResourceReader(
            scheme=self.scheme,
            handler=self.read,
            line_paging=True,
            inventory_uri=f"{self.scheme}://",
            detail=self.description,
            enumerate=self.enumerate,
            search=self.search,
            pattern_filter=True,
        )


def make_forge_readers(cfg: ForgeConfig) -> tuple[ResourceReader, ...]:
    return (
        _Reader(cfg, "pr", "Open pull/merge requests, discussions and diffs. Use pr://[<number>[/diff]].", "diff").reader(),
        _Reader(cfg, "issue", "Open issues and discussions. Use issue://[<number>].").reader(),
        _Reader(cfg, "ci", "Workflow runs, jobs and failure logs. Use ci://[<run_id>[/logs]].", "logs").reader(),
    )
