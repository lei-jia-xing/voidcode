"""Resource readers: typed scheme:// handlers for resource inspection and discovery."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import CancelledError
from dataclasses import KW_ONLY, dataclass, field
from fnmatch import fnmatchcase
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, Protocol, runtime_checkable

from .json_values import own_json_object
from .tools import TOOL_OUTPUT_BYTES, AttachmentOutput, CompositeOutput, OutputBounds, TextOutput, clip_utf8_bytes

if TYPE_CHECKING:
    from .commands import CommandDescriptor
    from .provider import ProviderAbortSignal
    from .services import (
        ActiveOverlayEntry,
        ArtifactPage,
        ChildSessionSnapshot,
        ConfigSummary,
        EvictedJob,
        HistoryPageView,
        HookCatalogEntry,
        ObserverCatalogEntry,
        ProcessOutput,
        SessionInfo,
    )
    from .tools import ToolDefinition
    from .views import ViewCatalogEntry


@dataclass(frozen=True, slots=True)
class ResourceProcessStatus:
    """Path-free status for one supervised process owned by this reader and caller session."""

    process_id: str
    running: bool
    exit_code: int | None

    def __post_init__(self) -> None:
        if not isinstance(self.process_id, str) or not self.process_id:
            raise ValueError("resource process status requires a non-empty process id")
        if type(self.running) is not bool:
            raise ValueError("resource process status running must be a boolean")
        if self.exit_code is not None and type(self.exit_code) is not int:
            raise ValueError("resource process status exit_code must be an integer or None")
        if self.running and self.exit_code is not None:
            raise ValueError("a running resource process cannot have an exit code")


_READER_SCHEME_PATTERN = re.compile(r"^[a-z][a-z0-9+.-]*$")
_URI_SCHEME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*$")

MAX_RESOURCE_PAGE_ITEMS: Final[int] = 200
MAX_RESOURCE_PAGE_BYTES: Final[int] = TOOL_OUTPUT_BYTES - 4096

#: Body ``type`` marker of the ``tool://`` documentation page. The reader that
#: serves tool documentation stamps this type (and the tool's name) into its page
#: body; consumers keying on "documentation was read" — deferred-tool loading in
#: the core — depend on this SDK-level contract, never on a producer's internals.
TOOL_DOCUMENTATION_BODY_TYPE: Final = "tool_documentation"


def documented_tool_name(body: object) -> str | None:
    """The tool a documentation page body documents, or None for any other body."""
    if not isinstance(body, Mapping) or body.get("type") != TOOL_DOCUMENTATION_BODY_TYPE:
        return None
    name = body.get("tool_name")
    return name if isinstance(name, str) and name else None


def _validate_resource_uri(uri: str) -> None:
    if not isinstance(uri, str) or not uri.strip():
        raise ValueError("resource URI must be a non-empty string")
    scheme, sep, _ = uri.partition("://")
    if not sep or _URI_SCHEME_PATTERN.fullmatch(scheme) is None:
        raise ValueError(f"unsupported resource URI: {uri}")


def _bounded_resource_items[T](items: Iterable[T], *, name: str) -> tuple[T, ...]:
    bounded = tuple(islice(items, MAX_RESOURCE_PAGE_ITEMS + 1))
    if len(bounded) > MAX_RESOURCE_PAGE_ITEMS:
        raise ValueError(f"{name} exceeds the {MAX_RESOURCE_PAGE_ITEMS}-item resource page limit")
    return bounded


def _validate_resource_text_payload(values: Iterable[str], *, name: str) -> None:
    byte_count = 0
    for value in values:
        byte_count += len(value.encode("utf-8"))
        if byte_count > MAX_RESOURCE_PAGE_BYTES:
            raise ValueError(f"{name} exceeds the {MAX_RESOURCE_PAGE_BYTES}-byte UTF-8 resource payload limit")


def _check_partial_reason(reason: str | None) -> None:
    if reason is not None and (not isinstance(reason, str) or not reason.strip() or len(reason.encode("utf-8")) > 512):
        raise ValueError("partial_reason must be nonempty text of at most 512 UTF-8 bytes")


class ResourceContractError(ValueError):
    """A reader answered, but its page violated the resource contract.

    Raised by the runtime dispatcher when a handler returns the wrong page
    shape, or when enumeration/search returns a URI outside the requested
    scheme. Handler bugs and backend failures surface as their own exceptions;
    ``None`` means "no such resource or scope", never malformed.
    """


class ResourceUnavailable(ValueError):
    """The scheme has no admitted reader or its backend is unavailable."""


class ResourceDependencyUnavailable(ResourceUnavailable):
    """An admitted reader lacks a required package, executable, or local data."""


@dataclass(frozen=True, slots=True)
class ResourceReadRequest:
    """One typed resource read: the URI plus generic paging cursors."""

    uri: str
    offset: int = 1
    #: Absent when the caller sets no limit; each reader applies its own default.
    limit: int | None = None
    byte_offset: int | None = None
    byte_limit: int | None = None

    def __post_init__(self) -> None:
        _validate_resource_uri(self.uri)
        if type(self.offset) is not int or self.offset < 1:
            raise ValueError("resource read offset must be a positive integer")
        if self.limit is not None and (type(self.limit) is not int or self.limit < 1):
            raise ValueError("resource read limit must be a positive integer or None")
        if self.byte_offset is not None and (type(self.byte_offset) is not int or self.byte_offset < 0):
            raise ValueError("resource read byte_offset must be a non-negative integer or None")
        if self.byte_limit is not None and (type(self.byte_limit) is not int or self.byte_limit < 1):
            raise ValueError("resource read byte_limit must be a positive integer or None")
        if self.byte_limit is not None and self.byte_offset is None:
            raise ValueError("byte_limit requires byte_offset")

    @property
    def scheme(self) -> str:
        """The lowercased URI scheme used for runtime lookup."""
        scheme, _, _ = self.uri.partition("://")
        return scheme.lower()


@dataclass(frozen=True, slots=True)
class ResourceReadCaller:
    """The lease facts the runtime injects into a reader."""

    session_id: str
    workspace: Path
    revision_id: str
    run_id: str
    abort_signal: ProviderAbortSignal | None = None

    def __post_init__(self) -> None:
        if isinstance(self.workspace, str):
            object.__setattr__(self, "workspace", Path(self.workspace))
        if not isinstance(self.session_id, str) or not self.session_id:
            raise ValueError("resource caller requires a non-empty session id")
        if not isinstance(self.workspace, Path) or not str(self.workspace):
            raise ValueError("resource caller requires an explicit workspace")
        if not isinstance(self.revision_id, str) or not self.revision_id:
            raise ValueError("resource caller requires an explicit revision id")
        if not isinstance(self.run_id, str) or not self.run_id:
            raise ValueError("resource caller requires a non-empty run id")


@dataclass(frozen=True, slots=True)
class ResourcePage:
    """One bounded resource page reusing the tool output shapes."""

    output: TextOutput | AttachmentOutput | CompositeOutput
    body: Mapping[str, object]

    def __post_init__(self) -> None:
        if not isinstance(self.output, (TextOutput, AttachmentOutput, CompositeOutput)):
            raise ValueError("resource page output must be TextOutput, AttachmentOutput, or CompositeOutput")
        if not isinstance(self.body, Mapping):
            raise ValueError("resource page body must be a JSON object")
        object.__setattr__(self, "body", own_json_object(self.body))


@dataclass(frozen=True, slots=True)
class ResourceSchemeCaps:
    """Declared capabilities of one ``scheme://`` namespace: what readers may route to it."""

    scheme: str
    enumerable: bool
    searchable: bool
    line_paging: bool
    byte_paging: bool
    detail: str
    inventory_uri: str | None = None
    pattern_filter: bool = False
    search_path_filter: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.scheme, str) or _READER_SCHEME_PATTERN.fullmatch(self.scheme) is None:
            raise ValueError(f"invalid resource scheme: {self.scheme!r}")
        for name in ("enumerable", "searchable", "line_paging", "byte_paging", "pattern_filter", "search_path_filter"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"resource scheme capabilities {name} must be a boolean")
        if self.pattern_filter and not self.enumerable:
            raise ValueError("resource scheme capabilities pattern_filter requires enumerable=True")
        if self.search_path_filter and not self.searchable:
            raise ValueError("resource scheme capabilities search_path_filter requires searchable=True")
        if self.inventory_uri is not None and (not isinstance(self.inventory_uri, str) or not self.inventory_uri.startswith(f"{self.scheme}://")):
            raise ValueError("resource capabilities inventory_uri must be None or a URI in this scheme")
        if not isinstance(self.detail, str) or not self.detail.strip():
            raise ValueError("resource scheme capabilities require a non-empty detail note")


@dataclass(frozen=True, slots=True)
class ResourceEnumRequest:
    """One bounded enumeration of a scope URI plus optional glob pattern and 1-based cursor."""

    uri: str
    offset: int = 1
    limit: int | None = None
    pattern: str | None = None

    def __post_init__(self) -> None:
        _validate_resource_uri(self.uri)
        if type(self.offset) is not int or self.offset < 1:
            raise ValueError("resource enumerate offset must be a positive integer")
        if self.limit is not None and (type(self.limit) is not int or not 1 <= self.limit <= MAX_RESOURCE_PAGE_ITEMS):
            raise ValueError(f"resource enumerate limit must be between 1 and {MAX_RESOURCE_PAGE_ITEMS} or None")
        if self.pattern is not None and (not isinstance(self.pattern, str) or not self.pattern):
            raise ValueError("resource enumerate pattern must be a non-empty string or None")
        values = (self.uri,) if self.pattern is None else (self.uri, self.pattern)
        _validate_resource_text_payload(values, name="resource enum request")

    def matches(self, uri: str) -> bool:
        """Match a candidate URI's suffix before expensive discovery or paging."""
        return self.pattern is None or fnmatchcase(uri.partition("://")[2], self.pattern)

    @property
    def scheme(self) -> str:
        """The lowercased URI scheme used for runtime lookup."""
        scheme, _, _rest = self.uri.partition("://")
        return scheme.lower()


@dataclass(frozen=True, slots=True)
class ResourceEnumEntry:
    """One enumerated scope member: its URI plus an optional display label."""

    uri: str
    label: str | None = None

    def __post_init__(self) -> None:
        _validate_resource_uri(self.uri)
        if self.label is not None and not isinstance(self.label, str):
            raise ValueError("resource enum entry label must be text or null")
        values = (self.uri,) if self.label is None else (self.uri, self.label)
        _validate_resource_text_payload(values, name="resource enum entry")


@dataclass(frozen=True, slots=True)
class ResourceEnumPage:
    """One bounded enumeration page: entries plus the continuation cursor (None = end)."""

    entries: tuple[ResourceEnumEntry, ...]
    next_offset: int | None
    total_count: int | None = None
    partial_reason: str | None = None

    def __post_init__(self) -> None:
        _check_partial_reason(self.partial_reason)
        entries = _bounded_resource_items(self.entries, name="resource enum page")
        object.__setattr__(self, "entries", entries)
        if any(not isinstance(entry, ResourceEnumEntry) for entry in entries):
            raise ValueError("resource enum page entries must be ResourceEnumEntry values")
        if self.next_offset is not None and (type(self.next_offset) is not int or self.next_offset < 1):
            raise ValueError("resource enum page next_offset must be a positive integer or None")
        if self.total_count is not None and (type(self.total_count) is not int or self.total_count < 0):
            raise ValueError("resource enum page total_count must be a non-negative integer or None")
        _validate_resource_text_payload(
            (value for entry in entries for value in ((entry.uri,) if entry.label is None else (entry.uri, entry.label))),
            name="resource enum page",
        )


@dataclass(frozen=True, slots=True)
class ResourceSearchRequest:
    """One scoped pattern search plus a bounded 1-based match cursor."""

    uri: str
    pattern: str
    regex: bool = False
    ignore_case: bool = False
    offset: int = 1
    limit: int | None = None
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_resource_uri(self.uri)
        if not isinstance(self.pattern, str) or not self.pattern:
            raise ValueError("resource search pattern must be a non-empty string")
        for name in ("regex", "ignore_case"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"resource search {name} must be a boolean")
        if type(self.offset) is not int or self.offset < 1:
            raise ValueError("resource search offset must be a positive integer")
        if self.limit is not None and (type(self.limit) is not int or not 1 <= self.limit <= MAX_RESOURCE_PAGE_ITEMS):
            raise ValueError(f"resource search limit must be between 1 and {MAX_RESOURCE_PAGE_ITEMS} or None")
        for name, patterns in (("include", self.include), ("exclude", self.exclude)):
            if not isinstance(patterns, tuple) or not all(isinstance(item, str) and item.strip() for item in patterns):
                raise ValueError(f"resource search {name} must be a tuple of non-empty path patterns")
        _validate_resource_text_payload((self.uri, self.pattern, *self.include, *self.exclude), name="resource search request")

    @property
    def scheme(self) -> str:
        """The lowercased URI scheme used for runtime lookup."""
        scheme, _, _ = self.uri.partition("://")
        return scheme.lower()

    def compile_pattern(self) -> re.Pattern[str]:
        """Compile the requested literal or regular expression for local matching."""
        try:
            return re.compile(self.pattern if self.regex else re.escape(self.pattern), re.IGNORECASE if self.ignore_case else 0)
        except re.PatternError as exc:
            raise ValueError(f"invalid resource search pattern: {exc.msg}") from exc

    def matching_lines(
        self, text: str | Iterable[str], caller: ResourceReadCaller, *, uri: str | None = None, start: int = 1
    ) -> Iterator[ResourceSearchMatch]:
        """Search a document or an iterable of lines without terminators. Line numbers are 1-based."""
        raise_if_cancelled(caller)
        if type(start) is not int or start < 1:
            raise ValueError("resource search start must be a positive line number")
        expression = self.compile_pattern()
        target = self.uri if uri is None else uri
        max_text = MAX_RESOURCE_PAGE_BYTES - len(target.encode("utf-8"))
        lines = text.splitlines() if isinstance(text, str) else text
        for number, line in enumerate(lines, start=start):
            raise_if_cancelled(caller)
            if expression.search(line):
                if len(line.encode("utf-8")) > max_text:
                    raise ResourceUnsupported(f"search match on line {number} exceeds the resource page byte limit")
                yield ResourceSearchMatch(target, line, line=number)


@dataclass(frozen=True, slots=True)
class ResourceSearchMatch:
    """One bounded match line plus whichever address its scope uses."""

    uri: str
    text: str
    line: int | None = None
    byte_offset: int | None = None

    def __post_init__(self) -> None:
        _validate_resource_uri(self.uri)
        if not isinstance(self.text, str):
            raise ValueError("resource search match text must be a string")
        if self.line is not None and (type(self.line) is not int or self.line < 1):
            raise ValueError("resource search match line must be a positive integer or None")
        if self.byte_offset is not None and (type(self.byte_offset) is not int or self.byte_offset < 0):
            raise ValueError("resource search match byte_offset must be a non-negative integer or None")
        _validate_resource_text_payload((self.uri, self.text), name="resource search match")


@dataclass(frozen=True, slots=True)
class ResourceSearchPage:
    """One bounded search page: matches plus the continuation cursor (None = end)."""

    matches: tuple[ResourceSearchMatch, ...]
    next_offset: int | None
    truncated: bool = False
    partial_reason: str | None = None

    def __post_init__(self) -> None:
        _check_partial_reason(self.partial_reason)
        if self.partial_reason is not None and not self.truncated:
            raise ValueError("a search with a partial_reason must be marked truncated")
        matches = _bounded_resource_items(self.matches, name="resource search page")
        object.__setattr__(self, "matches", matches)
        if any(not isinstance(match, ResourceSearchMatch) for match in matches):
            raise ValueError("resource search page matches must be ResourceSearchMatch values")
        if self.next_offset is not None and (type(self.next_offset) is not int or self.next_offset < 1):
            raise ValueError("resource search page next_offset must be a positive integer or None")
        if type(self.truncated) is not bool:
            raise ValueError("resource search page truncated must be a boolean")
        _validate_resource_text_payload(
            (value for match in matches for value in (match.uri, match.text)),
            name="resource search page",
        )


class ResourceUnsupported(ValueError):
    """A known scheme does not offer the requested capability."""


@runtime_checkable
class ResourceReaderServices(Protocol):
    """The narrow read surface a resource handler may use.

    Owner-scoped (the registering provider), session-bound (the caller):
    ``get_state`` reads the provider's own state, while catalog, child-result,
    history, and process reads see only the caller-scoped data. Artifact reads
    are content-addressed workspace state: a digest is readable by any session
    in the workspace that knows it, and artifact bytes are never caller-scoped.
    There are no staging, spawn, process-control, or network methods to misuse.
    """

    @property
    def owner(self) -> str:
        """The registering provider bound to this reader sub-lease."""
        ...

    def get_state(self, scope: Literal["session", "workspace"] = "session") -> tuple[Mapping[str, object] | None, int]:
        """Fetch current state and version for the bound owner in the given scope."""
        ...

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        """Read one byte page of content-addressed workspace state; ``FileNotFoundError`` means not stored."""
        ...

    def session_local_dir(self) -> Path | None:
        """Read-only path to this session's ``local://`` directory, or None when unavailable."""
        ...

    def tool_definition(self, name: str) -> ToolDefinition | None:
        """The definition of ``name`` with this session's visibility applied."""
        ...

    def list_tools(self) -> tuple[ToolDefinition, ...]:
        """Every admitted tool definition visible to the bound session, in catalog order."""
        ...

    def tool_owner(self, name: str) -> str | None:
        """The visible binding's owner, or None for an unknown or hidden tool."""
        ...

    def list_commands(self) -> tuple[CommandDescriptor, ...]:
        """Every admitted command descriptor in catalog order (reserved core included)."""
        ...

    def list_providers(self) -> tuple[str, ...]:
        """Provider ids admitted in the active revision, in registration order."""
        ...

    def list_views(self) -> tuple[ViewCatalogEntry, ...]:
        """Every admitted view's catalog identity (name + owner), without rendering any."""
        ...

    def list_queries(self) -> tuple[str, ...]:
        """Names of read-only plugin queries admitted in the active revision."""
        ...

    def list_observers(self) -> tuple[ObserverCatalogEntry, ...]:
        """Every admitted fact subscription in this generation, by owner."""
        ...

    def list_hooks(self) -> tuple[HookCatalogEntry, ...]:
        """Every admitted hook declaration in this generation, by owner."""
        ...

    def list_overlays(self) -> tuple[ActiveOverlayEntry, ...]:
        """Every active restrictive overlay on the bound session, ordered by owner."""
        ...

    def session_read_only(self) -> bool:
        """Effective read-only stance for the bound session (core policy or any overlay)."""
        ...

    def session_info(self) -> SessionInfo:
        """Current session metadata (id, status, turn, parent, revision)."""
        ...

    def config_summary(self) -> ConfigSummary:
        """The active revision's effective execution configuration (secrets excluded)."""
        ...

    def resource_capabilities(self) -> tuple[ResourceSchemeCaps, ...]:
        """Capabilities of every admitted reader, in stable scheme order."""
        ...

    def read_session_history(self, session_id: str, *, after_sequence: int = 0, offset: int = 0, limit: int = 100) -> HistoryPageView:
        """Render one bounded Markdown transcript page for the bound session or an owned child."""
        ...

    def read_child_snapshot(self, child_session_id: str) -> ChildSessionSnapshot | None:
        """Read one visible descendant's current status, latest eligible output, and exact terminal capture.

        ``latest_outcome`` skips failed, interrupted, cancelled, empty, and preview-only
        publications; ``terminal_run`` projects the newest committed terminal fact with its
        exact run identity and capture classification, even when that fact is not eligible.
        The two may name different runs and are never conflated. Current status/run identity
        stays separate. ``None`` covers both nonexistent and out-of-scope ids, so this read is
        not an existence oracle.
        """
        ...

    def list_processes(self) -> tuple[ResourceProcessStatus, ...]:
        """List only this reader owner's supervised processes in the caller session; paths are omitted."""
        ...

    def list_evicted_processes(self) -> tuple[EvictedJob, ...]:
        """List bounded LRU tombstones for exited processes evicted from host buffers."""
        ...

    def read_process_output(
        self,
        process_id: str,
        *,
        stream: Literal["stdout", "stderr"] = "stdout",
        offset: int = 0,
        limit: int = 65536,
    ) -> ProcessOutput:
        """Read one owner- and caller-session-scoped page without binding service cancellation or staging effects."""
        ...


@dataclass(frozen=True, slots=True)
class ResourceReader:
    """One ``scheme://`` namespace an admitted plugin serves.

    The handler runs synchronously inside the caller's invocation under a
    provider-owner, read-only sub-lease. Enumeration and search are advertised
    whenever their handlers are present.
    Keep their pages to at most ``MAX_RESOURCE_PAGE_ITEMS`` results and
    ``MAX_RESOURCE_PAGE_BYTES`` aggregate UTF-8 bytes across URI/label/text
    fields. Honor a request's smaller ``limit`` and advance ``next_offset``
    beyond the requested cursor whenever more results remain.

    A handler returns a bounded page, or ``None`` when the requested scope
    does not exist. Unknown schemes raise ``ResourceUnavailable``; known
    schemes without an optional capability raise ``ResourceUnsupported``.
    """

    scheme: str
    handler: Callable[[ResourceReadRequest, ResourceReadCaller, ResourceReaderServices], ResourcePage | None]
    _: KW_ONLY
    detail: str
    line_paging: bool = False
    byte_paging: bool = False
    inventory_uri: str | None = None
    enumerate: Callable[[ResourceEnumRequest, ResourceReadCaller, ResourceReaderServices], ResourceEnumPage | None] | None = None
    search: Callable[[ResourceSearchRequest, ResourceReadCaller, ResourceReaderServices], ResourceSearchPage | None] | None = None
    pattern_filter: bool = False
    search_path_filter: bool = False

    capabilities: ResourceSchemeCaps = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not callable(self.handler):
            raise ValueError(f"resource reader {self.scheme!r} handler must be callable")
        for name, handler in (("enumerate", self.enumerate), ("search", self.search)):
            if handler is not None and not callable(handler):
                raise ValueError(f"resource reader {self.scheme!r} {name} must be callable or None")
        caps = ResourceSchemeCaps(
            scheme=self.scheme,
            detail=self.detail,
            line_paging=self.line_paging,
            byte_paging=self.byte_paging,
            inventory_uri=self.inventory_uri,
            enumerable=self.enumerate is not None,
            searchable=self.search is not None,
            pattern_filter=self.pattern_filter,
            search_path_filter=self.search_path_filter,
        )
        object.__setattr__(self, "capabilities", caps)

    def require_search(
        self, request: ResourceSearchRequest
    ) -> Callable[[ResourceSearchRequest, ResourceReadCaller, ResourceReaderServices], ResourceSearchPage | None]:
        if self.search is None:
            raise ResourceUnsupported(f"resource scheme {self.scheme!r} does not support search")
        if (request.include or request.exclude) and not self.search_path_filter:
            raise ResourceUnsupported(f"resource scheme {self.scheme!r} does not support include/exclude path filters")
        return self.search


class _UnsetType:
    pass


_UNSET = _UnsetType()


def raise_if_cancelled(caller: ResourceReadCaller) -> None:
    """Shared cancellation guard for resource readers and page renderers."""
    if caller.abort_signal is not None and caller.abort_signal.cancelled:
        raise CancelledError("read cancelled")


def _page_items[Item: (ResourceEnumEntry, ResourceSearchMatch)](
    request: ResourceEnumRequest | ResourceSearchRequest,
    items: Iterable[Item],
) -> tuple[tuple[Item, ...], int | None]:
    remaining = MAX_RESOURCE_PAGE_BYTES
    limit = request.limit or MAX_RESOURCE_PAGE_ITEMS
    page: list[Item] = []
    for index, item in enumerate(items, 1):
        if index < request.offset:
            continue
        text = (item.label or "") if isinstance(item, ResourceEnumEntry) else item.text
        remaining -= len(item.uri.encode("utf-8")) + len(text.encode("utf-8"))
        if len(page) == limit or remaining < 0:
            return tuple(page), index
        page.append(item)
    return tuple(page), None


def enumeration_page(
    request: ResourceEnumRequest,
    entries: Iterable[ResourceEnumEntry],
    *,
    total_count: int | None | _UnsetType = _UNSET,
    apply_pattern: bool = False,
    partial_reason: str | None = None,
) -> ResourceEnumPage:
    """Slice ``entries`` into one bounded ``ResourceEnumPage`` honoring cursor and byte cap.

    Filter URI suffixes before paging when requested. Sequences report the exact
    total by default. Iterators consume at most one extra match and omit the total.
    """
    filtered = entries
    if apply_pattern and request.pattern is not None:
        filtered = (entry for entry in entries if request.matches(entry.uri))
        if isinstance(entries, Sequence) and isinstance(total_count, _UnsetType):
            filtered = tuple(filtered)
    page, cursor = _page_items(request, filtered)
    if isinstance(total_count, _UnsetType):
        total_count = len(filtered) if isinstance(filtered, Sequence) and partial_reason is None else None
    return ResourceEnumPage(page, cursor, total_count=total_count, partial_reason=partial_reason)


def search_page(
    request: ResourceSearchRequest,
    matches: Iterable[ResourceSearchMatch],
    *,
    force_truncated: bool = False,
    partial_reason: str | None = None,
) -> ResourceSearchPage:
    """Slice ``matches`` into one bounded ``ResourceSearchPage`` honoring cursor and byte cap."""
    page, cursor = _page_items(request, matches)
    return ResourceSearchPage(
        page, cursor, truncated=force_truncated or cursor is not None or partial_reason is not None, partial_reason=partial_reason
    )


def format_resource_text(
    content: str,
    *,
    raw_content: str | None = None,
    content_hash: str | None = None,
    next_offset: int | None = None,
    next_byte_offset: int | None = None,
    truncated: bool = False,
    partial: bool = False,
    bounds: OutputBounds | None = None,
) -> TextOutput:
    """Format one canonical resource summary plus optional hash, cursor, and content payload."""
    text = content
    if content_hash is not None:
        text = f"{text}\nSHA-256 content hash: {content_hash}"
    if next_offset is not None:
        text = f"{text}\nNext offset: {next_offset}"
    if next_byte_offset is not None:
        text = f"{text}\nNext byte offset: {next_byte_offset} (zero-based UTF-8 byte offset; continue with byte_offset={next_byte_offset})"
    if raw_content:
        text = f"{text}\n\n{raw_content}"
    if bounds is not None:
        return TextOutput(text, bounds=bounds)
    return TextOutput(text, bounds=OutputBounds(truncated=truncated, partial=partial))


def render_text_window_page(
    *,
    uri: str,
    text: str,
    resource_type: str,
    offset: int = 1,
    limit: int | None = None,
    has_more_remote: bool = False,
    total_lines: int | None = None,
    summary_prefix: str | None = None,
    extra_body: Mapping[str, object] | None = None,
    partial_reason: str | None = None,
) -> ResourcePage:
    """Render one bounded line page from a pre-sliced UTF-8 window starting at 1-based ``offset``."""
    if type(offset) is not int or offset < 1:
        raise ValueError("resource read offset must be a positive integer")
    page_limit = min(limit if limit is not None else 2000, 2000)
    if type(page_limit) is not int or page_limit < 1:
        raise ValueError("resource read limit must be a positive integer")

    _check_partial_reason(partial_reason)
    lines = text.splitlines(keepends=True)
    if not lines:
        if offset > 1:
            detail = f" ({total_lines} lines)" if total_lines is not None else ""
            raise ValueError(f"Offset {offset} is out of range for {uri}{detail}")
        summary_prefix = summary_prefix or f"Read 0 lines from {uri}."
        total_lines = 0
        has_more_remote = False

    window_has_more = has_more_remote or len(lines) > page_limit
    candidate_lines = lines[:page_limit]
    shown: list[str] = []
    bytes_used = 0
    clipped = False
    for line in candidate_lines:
        encoded = line.encode("utf-8")
        if bytes_used + len(encoded) > MAX_RESOURCE_PAGE_BYTES:
            if not shown:
                clipped = True
                prefix, _ = clip_utf8_bytes(line, MAX_RESOURCE_PAGE_BYTES)
                shown.append(prefix)
                bytes_used = len(prefix.encode("utf-8"))
            break
        shown.append(line)
        bytes_used += len(encoded)

    more_lines_remain = window_has_more or len(shown) < len(candidate_lines)
    truncated = more_lines_remain or clipped or partial_reason is not None
    next_offset = offset + len(shown) if more_lines_remain else None
    partial = offset > 1 or truncated
    raw_content = "".join(shown)
    label = summary_prefix or f"Read {len(shown)} line(s) from {uri}"
    if summary_prefix is None:
        label += f"; continue with offset={next_offset}." if next_offset is not None else (" (truncated)." if clipped else ".")
    body: dict[str, object] = {
        "path": uri,
        "type": resource_type,
        "offset": offset,
        "limit": page_limit,
        "next_offset": next_offset,
        "truncated": truncated,
        "partial": partial,
        "byte_count": bytes_used,
        "line_count": total_lines if total_lines is not None else len(shown),
        "raw_content": raw_content,
        **(dict(extra_body) if extra_body else {}),
    }
    if partial_reason is not None:
        label += f"\n{partial_reason}"
        body["partial_reason"] = partial_reason
    return ResourcePage(
        output=format_resource_text(
            label,
            raw_content=raw_content,
            next_offset=next_offset,
            bounds=OutputBounds(truncated=truncated, partial=partial, source=uri),
        ),
        body=body,
    )


def render_text_resource_page(
    *,
    uri: str,
    text: str,
    resource_type: str,
    offset: int = 1,
    limit: int | None = None,
    summary_prefix: str | None = None,
    extra_body: Mapping[str, object] | None = None,
    partial_reason: str | None = None,
) -> ResourcePage:
    """Render one bounded line page of an already-decoded full UTF-8 resource string."""
    if type(offset) is not int or offset < 1:
        raise ValueError("resource read offset must be a positive integer")
    page_limit = min(limit if limit is not None else 2000, 2000)
    if type(page_limit) is not int or page_limit < 1:
        raise ValueError("resource read limit must be a positive integer")

    lines = text.splitlines(keepends=True)
    if offset > max(1, len(lines)):
        raise ValueError(f"Offset {offset} is out of range for {uri} ({len(lines)} lines)")
    slice_end = offset - 1 + page_limit
    window_text = "".join(lines[offset - 1 : slice_end])
    return render_text_window_page(
        uri=uri,
        text=window_text,
        resource_type=resource_type,
        offset=offset,
        limit=page_limit,
        has_more_remote=slice_end < len(lines),
        total_lines=len(lines),
        summary_prefix=summary_prefix,
        extra_body=extra_body,
        partial_reason=partial_reason,
    )


RESOURCE_COMPLETION_SCHEMES: Final[tuple[str, ...]] = ("local", "artifact", "skill")
MAX_RESOURCE_PREVIEW_CHARS: Final[int] = 240
_MAX_RESOURCE_LABEL_CHARS: Final[int] = 160
_MAX_RESOURCE_URI_BYTES: Final[int] = 4096


def _validate_completion_uri(uri: str) -> str:
    if not isinstance(uri, str) or not uri or "\x00" in uri:
        raise ValueError("resource completion uri must be a non-empty string without NUL")
    if len(uri.encode("utf-8")) > _MAX_RESOURCE_URI_BYTES:
        raise ValueError("resource completion uri is too long")
    scheme, sep, _ = uri.partition("://")
    if not sep or scheme not in RESOURCE_COMPLETION_SCHEMES:
        raise ValueError(f"unsupported resource completion scheme in {uri!r}")
    return scheme


@dataclass(frozen=True, slots=True)
class ResourceCompletionEntry:
    """One bounded resource candidate for ``@local://``, ``@artifact://``, or ``@skill://``."""

    uri: str
    label: str | None = None

    def __post_init__(self) -> None:
        _validate_completion_uri(self.uri)
        if self.label is not None and (not isinstance(self.label, str) or "\x00" in self.label or len(self.label) > _MAX_RESOURCE_LABEL_CHARS):
            raise ValueError("resource completion label must be a bounded string without NUL or None")

    def as_payload(self) -> dict[str, object]:
        return {"uri": self.uri, "label": self.label}

    @classmethod
    def from_payload(cls, raw: Mapping[str, object]) -> ResourceCompletionEntry:
        if not isinstance(raw, Mapping) or set(raw) - {"uri", "label"} or "uri" not in raw:
            raise ResourceContractError("resource completion entry must contain only 'uri' and optional 'label'")
        uri = raw["uri"]
        label = raw.get("label")
        if not isinstance(uri, str) or (label is not None and not isinstance(label, str)):
            raise ResourceContractError("resource completion entry fields have invalid types")
        try:
            return cls(uri=uri, label=label)
        except ValueError as exc:
            raise ResourceContractError(str(exc)) from exc


@dataclass(frozen=True, slots=True)
class ResourceCompletionResult:
    """One bounded resource-completion answer echoed against its request query."""

    query: str
    entries: tuple[ResourceCompletionEntry, ...]
    truncated: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.query, str) or "\x00" in self.query:
            raise ValueError("resource completion query must be a string without NUL")
        if not isinstance(self.entries, tuple):
            object.__setattr__(self, "entries", tuple(self.entries))
        if len(self.entries) > MAX_RESOURCE_PAGE_ITEMS:
            raise ValueError(f"resource completion result exceeds {MAX_RESOURCE_PAGE_ITEMS} entries")
        if any(not isinstance(entry, ResourceCompletionEntry) for entry in self.entries):
            raise ValueError("resource completion entries must be ResourceCompletionEntry values")
        if type(self.truncated) is not bool:
            raise ValueError("resource completion truncated must be a boolean")

    def as_payload(self) -> dict[str, object]:
        return {
            "query": self.query,
            "entries": [entry.as_payload() for entry in self.entries],
            "truncated": self.truncated,
        }

    @classmethod
    def from_payload(
        cls,
        raw: Mapping[str, object],
        *,
        expected_query: str,
        limit: int,
    ) -> ResourceCompletionResult:
        if not isinstance(raw, Mapping) or set(raw) != {"query", "entries", "truncated"}:
            raise ResourceContractError("resource completion response must contain 'query', 'entries', and 'truncated'")
        if raw["query"] != expected_query:
            raise ResourceContractError("resource completion response query does not match request")
        raw_entries = raw["entries"]
        truncated = raw["truncated"]
        if not isinstance(raw_entries, Sequence) or isinstance(raw_entries, (str, bytes, bytearray)) or type(truncated) is not bool:
            raise ResourceContractError("resource completion response fields have invalid types")
        if len(raw_entries) > limit:
            raise ResourceContractError("resource completion response exceeded requested limit")
        entries = tuple(ResourceCompletionEntry.from_payload(item) for item in raw_entries)
        return cls(query=expected_query, entries=entries, truncated=truncated)


@dataclass(frozen=True, slots=True)
class ResourcePreview:
    """Compact bounded detail preview for one highlighted resource candidate."""

    uri: str
    summary: str
    excerpt: str | None = None

    def __post_init__(self) -> None:
        _validate_completion_uri(self.uri)
        if not isinstance(self.summary, str) or not self.summary or "\x00" in self.summary or len(self.summary) > MAX_RESOURCE_PREVIEW_CHARS:
            raise ValueError("resource preview summary must be a non-empty bounded string without NUL")
        if self.excerpt is not None and (
            not isinstance(self.excerpt, str) or "\x00" in self.excerpt or len(self.excerpt) > MAX_RESOURCE_PREVIEW_CHARS
        ):
            raise ValueError("resource preview excerpt must be a bounded string without NUL or None")

    def as_payload(self) -> dict[str, object]:
        return {"uri": self.uri, "summary": self.summary, "excerpt": self.excerpt}

    @classmethod
    def from_payload(cls, raw: Mapping[str, object], *, expected_uri: str) -> ResourcePreview:
        if not isinstance(raw, Mapping) or set(raw) - {"uri", "summary", "excerpt"} or "uri" not in raw or "summary" not in raw:
            raise ResourceContractError("resource preview response has invalid keys")
        if raw["uri"] != expected_uri:
            raise ResourceContractError("resource preview response uri does not match request")
        summary = raw["summary"]
        excerpt = raw.get("excerpt")
        if not isinstance(summary, str) or (excerpt is not None and not isinstance(excerpt, str)):
            raise ResourceContractError("resource preview response fields have invalid types")
        try:
            return cls(uri=expected_uri, summary=summary, excerpt=excerpt)
        except ValueError as exc:
            raise ResourceContractError(str(exc)) from exc
