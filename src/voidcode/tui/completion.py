"""Slash-command and ``@path`` completion controller.

The controller owns every popup/caret decision and the single in-flight
workspace path query.  ``CoreTuiApp`` supplies a snapshot of the displayed
catalog plus an ``ensure_catalog`` callback, so the controller never reaches
into app fields and the async/stale/draft/caret contract stays in one place.
"""

from __future__ import annotations

import queue
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from voidcode.capabilities.files.path_queries import PathCompletionRequest, PathCompletionResult
from voidcode.sdk._client_protocol import SessionClient
from voidcode.sdk.commands import PrefixEntry
from voidcode.sdk.resources import RESOURCE_COMPLETION_SCHEMES, ResourceCompletionResult, ResourcePreview

from . import events, operations
from .composer import SHELL_ESCAPE_PREFIX, Composer
from .formatting import NoticeTone, notice_row
from .input_catalog import InputCatalog
from .shell_completion import ShellPathToken, shell_path_replacement, shell_path_token
from .styles import Styles
from .work import WorkGroup

#: `@path` popup bounds. Normal completion stays prefix/depth-1; an explicit
#: `**` path segment requests recursive traversal up to this depth.
_PATH_COMPLETION_LIMIT = 50
_PATH_RECURSIVE_DEPTH = 6
_PATH_RECURSIVE_SEGMENT = "**"

#: Failure prefix per typed transport failure; the message is appended verbatim.
_FAILURE_PREFIXES: Mapping[str, str] = {
    "unavailable": "@path completion unavailable",
    "contract": "@path completion contract failure",
    "error": "@path completion failed",
}

_RESOURCE_FAILURE_PREFIXES: Mapping[str, str] = {
    "unavailable": "@resource completion unavailable",
    "contract": "@resource completion contract failure",
    "error": "@resource completion failed",
}

_RESOURCE_SCHEME_DESCRIPTIONS: Mapping[str, str] = {
    "local": "Session scratch files",
    "artifact": "Session artifacts",
    "skill": "Workspace skills",
}

_MAX_PREVIEW_CACHE = 128


def _resource_scheme(query: str) -> str | None:
    scheme, sep, _ = query.partition("://")
    if sep and scheme in RESOURCE_COMPLETION_SCHEMES:
        return scheme
    return None


def _is_previewable_resource_uri(uri: str) -> bool:
    scheme, sep, suffix = uri.partition("://")
    return bool(sep and scheme in RESOURCE_COMPLETION_SCHEMES and suffix)


def _format_preview(preview: ResourcePreview) -> str:
    if preview.excerpt:
        return f"{preview.summary} — {preview.excerpt}"
    return preview.summary


@dataclass(frozen=True, slots=True)
class _ResourceCompletionRound:
    """One requested ``@local://`` / ``@artifact://`` / ``@skill://`` completion round."""

    request_id: int
    query: str
    target_range: tuple[int, int]
    draft: str
    cursor: int
    token: events.AbortToken
    session_id: str
    generation: int
    catalog_revision: str


@dataclass(frozen=True, slots=True)
class _ResourcePreviewRound:
    request_id: int
    uri: str
    token: events.AbortToken
    session_id: str
    generation: int


@dataclass(frozen=True, slots=True)
class _PathCompletionRound:
    """One requested query round; the newest serial owns the popup."""

    request_id: int
    request: PathCompletionRequest
    target_range: tuple[int, int]
    draft: str
    cursor: int
    token: events.AbortToken
    session_id: str
    generation: int
    catalog_revision: str
    shell_token: ShellPathToken | None = None


def recursive_path_query(query: str) -> tuple[str, str] | None:
    """Split an explicit ``DIR/**`` or ``DIR/**/FRAGMENT`` token.

    A bare ``**`` recurses from the workspace root. Only one trailing marker
    segment is recognized; anything else stays a literal prefix query, so the
    normal ``@path`` behavior is never reinterpreted.
    """
    marker = _PATH_RECURSIVE_SEGMENT
    if query == marker:
        base, fragment = "", ""
    elif query.startswith(f"{marker}/"):
        base, fragment = "", query[len(marker) + 1 :]
    elif f"/{marker}/" in query:
        base, fragment = query.split(f"/{marker}/", 1)
    elif query.endswith(f"/{marker}"):
        base, fragment = query[: -len(marker) - 1], ""
    else:
        return None
    if "/" in fragment:
        return None
    return base.strip("/"), fragment


class CompletionController:
    """Popup state for slash commands, local controls, and ``@path`` queries."""

    def __init__(
        self,
        *,
        composer: Composer,
        styles: Styles,
        work: WorkGroup,
        event_queue: queue.Queue[events.TuiFrame],
        client: SessionClient,
    ) -> None:
        self._composer = composer
        self._styles = styles
        self._work = work
        self._event_queue = event_queue
        self._client = client
        self._serial = 0
        self._active_round: _PathCompletionRound | _ResourceCompletionRound | None = None
        self._pending: _PathCompletionRound | _ResourceCompletionRound | None = None
        self._preview_serial = 0
        self._active_preview: _ResourcePreviewRound | None = None
        self._preview_cache: OrderedDict[tuple[str, str], ResourcePreview | None] = OrderedDict()
        self._failure_reported: str | None = None
        self._replacements: dict[str, str] = {}

    def path_replacement(self, candidate: str) -> str | None:
        """The accepted-text replacement for one popup candidate, if it is a path or resource."""
        return self._replacements.get(candidate)

    def set_styles(self, styles: Styles) -> None:
        self._styles = styles

    def _cancel_preview(self) -> None:
        self._preview_serial += 1
        active = self._active_preview
        self._active_preview = None
        if active is not None:
            active.token.abort()
        self._composer.completion_preview = ""

    def cancel(self) -> None:
        """Supersede every pending/active completion and preview round; their replies become stale."""
        self._serial += 1
        pending = self._pending
        self._pending = None
        if pending is not None:
            pending.token.abort()
        if self._active_round is not None:
            self._active_round.token.abort()
        self._cancel_preview()

    def reset_session(self) -> None:
        """Drop pending work, preview cache, and failure dedup when the session changes."""
        self.cancel()
        self._active_round = None
        self._preview_cache.clear()
        self._failure_reported = None

    def sync(
        self,
        *,
        dismissed: bool = False,
        catalog: InputCatalog,
        ensure_catalog: Callable[[], InputCatalog],
        session_id: str,
        generation: int,
        local_choices: (Callable[[], Mapping[str, Sequence[tuple[str, str]]]] | Mapping[str, Sequence[tuple[str, str]]] | None) = None,
    ) -> None:
        """Refresh the slash-name popup or queue the workspace path query; preserve selection."""
        if dismissed:
            self.cancel()
            self._close_slash()
            return
        if self._composer.value.startswith(SHELL_ESCAPE_PREFIX) or catalog.is_prefix(self._composer.value):
            self.cancel()
            self._close_slash()
            return
        path_token = self._path_completion_token()
        if path_token is not None:
            start, end, query = path_token
            if self._composer.value[start : start + 1] == "@" and query.endswith(":") and query[:-1] in RESOURCE_COMPLETION_SCHEMES:
                self.cancel()
                scheme = query[:-1]
                root_uri = f"{scheme}://"
                self._composer.completion_descriptions = {root_uri: _RESOURCE_SCHEME_DESCRIPTIONS[scheme]}
                self._composer.completion_groups = {root_uri}
                self._composer.set_completion((root_uri,), index=0, target_range=(start, end))
                self._replacements = {root_uri: root_uri}
                return
            if _resource_scheme(query) is not None:
                self._queue_resource_completion(
                    query,
                    (start, end),
                    catalog_revision=catalog.revision,
                    session_id=session_id,
                    generation=generation,
                )
                return
            self._request_path_completion(query, (start, end), catalog_revision=catalog.revision, session_id=session_id, generation=generation)
            return
        self.cancel()
        slash_token = self._slash_token()
        if slash_token is None:
            self._close_slash()
            return
        slash_idx, token_end, prefix = slash_token
        if not catalog.revision:
            # Completion is the first visible hint that commands are unavailable;
            # report once (no forced retry) and keep the typed draft untouched.
            catalog = ensure_catalog()
        suggestions = catalog.complete(prefix)
        target_range = (slash_idx, token_end)
        if not suggestions and any(ch.isspace() for ch in prefix) and not self._composer.value[:slash_idx].strip():
            resolved_choices = local_choices if local_choices is None or isinstance(local_choices, Mapping) else local_choices()
            arg_match = catalog.complete_arguments(prefix, local_choices=resolved_choices)
            if arg_match is not None:
                suggestions, partial = arg_match
                arg_start = slash_idx + 1 + len(prefix) - len(partial)
                target_range = (arg_start, token_end)
        if not suggestions:
            self._close_slash()
            return
        candidates = [suggestion.path for suggestion in suggestions]
        previous = self._composer.completion
        index = self._composer.completion_index
        selected = previous[index] if previous and 0 <= index < len(previous) else None
        self._composer.set_completion(
            candidates,
            index=candidates.index(selected) if selected in candidates else 0,
            target_range=target_range,
        )
        self._replacements = {}
        self._composer.completion_descriptions = {suggestion.path: suggestion.detail for suggestion in suggestions}
        self._composer.completion_groups = {suggestion.path for suggestion in suggestions if suggestion.has_children}

    def apply(
        self,
        frame: events.PathCompletionEvent,
        rows: list[str],
        *,
        catalog_revision: str,
        session_id: str,
        generation: int,
    ) -> None:
        """Apply only the newest reply for its unchanged draft, session, and catalog."""
        round_ = self._active_round
        owns_round = round_ is not None and frame.request_id == round_.request_id
        if owns_round:
            self._active_round = None
        stale = (
            not owns_round
            or round_ is None
            or frame.token.aborted
            or frame.request_id != self._serial
            or frame.draft != self._composer.value
            or frame.cursor != self._composer.cursor
            or round_.catalog_revision != catalog_revision
            or round_.session_id != session_id
            or round_.generation != generation
            or frame.session_id != round_.session_id
            or frame.generation != round_.generation
        )
        if not stale:
            assert round_ is not None
            if frame.failure is not None or frame.result is None:
                message = frame.error or "workspace path query failed"
                prefix = (
                    "Shell path completion unavailable"
                    if isinstance(round_, _PathCompletionRound) and round_.shell_token is not None
                    else _FAILURE_PREFIXES[frame.failure or "error"]
                )
                if self._failure_reported != f"{prefix}: {message}":
                    self._failure_reported = f"{prefix}: {message}"
                    rows.append(notice_row(f"{prefix}: {message}", "warning" if frame.failure == "unavailable" else "error", self._styles))
                self._close_slash()
            else:
                self._failure_reported = None
                assert isinstance(round_, _PathCompletionRound)
                rendered = self._render_path_completion(frame.result, frame.target_range, round_.shell_token)
                if round_.shell_token is not None and frame.result.entries and not rendered:
                    rows.append(notice_row("Shell path completion unavailable: no safe workspace paths", "warning", self._styles))
        self._start_pending()

    def apply_resource(
        self,
        frame: events.ResourceCompletionEvent,
        rows: list[str],
        *,
        catalog_revision: str,
        session_id: str,
        generation: int,
    ) -> None:
        """Apply only the newest resource-completion reply and kick off lazy preview for its selection."""
        round_ = self._active_round
        owns_round = isinstance(round_, _ResourceCompletionRound) and frame.request_id == round_.request_id
        if owns_round:
            self._active_round = None
        stale = (
            not owns_round
            or not isinstance(round_, _ResourceCompletionRound)
            or frame.token.aborted
            or frame.request_id != self._serial
            or frame.draft != self._composer.value
            or frame.cursor != self._composer.cursor
            or round_.catalog_revision != catalog_revision
            or round_.session_id != session_id
            or round_.generation != generation
            or frame.session_id != round_.session_id
            or frame.generation != round_.generation
        )
        if not stale:
            if frame.failure is not None or frame.result is None:
                message = frame.error or "resource completion failed"
                prefix = _RESOURCE_FAILURE_PREFIXES[frame.failure or "error"]
                if self._failure_reported != f"{prefix}: {message}":
                    self._failure_reported = f"{prefix}: {message}"
                    rows.append(notice_row(f"{prefix}: {message}", "warning" if frame.failure == "unavailable" else "error", self._styles))
                self._close_slash()
            else:
                self._failure_reported = None
                self._render_resource_completion(frame.result, frame.target_range)
                self.sync_preview(session_id=session_id, generation=generation)
        self._start_pending()

    def _highlighted_candidate(self) -> str | None:
        candidates = self._composer.completion
        index = self._composer.completion_index
        if not candidates or not (0 <= index < len(candidates)):
            return None
        return candidates[index]

    def sync_preview(self, *, session_id: str, generation: int) -> None:
        """Fetch a bounded async preview for the currently highlighted resource URI."""
        uri = self._highlighted_candidate()
        if uri is None or not _is_previewable_resource_uri(uri):
            self._cancel_preview()
            return
        cache_key = (session_id, uri)
        if cache_key in self._preview_cache:
            self._cancel_preview()
            cached = self._preview_cache[cache_key]
            self._preview_cache.move_to_end(cache_key)
            self._composer.completion_preview = "" if cached is None else _format_preview(cached)
            return
        active = self._active_preview
        if active is not None and active.uri == uri and active.session_id == session_id and active.generation == generation:
            return
        self._cancel_preview()
        self._preview_serial += 1
        request_id = self._preview_serial
        token = events.AbortToken()
        self._active_preview = _ResourcePreviewRound(
            request_id=request_id,
            uri=uri,
            token=token,
            session_id=session_id,
            generation=generation,
        )
        self._composer.completion_preview = f"Loading preview for {uri}…"
        self._work.submit(
            "ResourcePreview",
            lambda: self._event_queue.put(
                operations.preview_resource(
                    self._client,
                    session_id=session_id,
                    generation=generation,
                    request_id=request_id,
                    uri=uri,
                    token=token,
                )
            ),
        )

    def apply_preview(self, frame: events.ResourcePreviewEvent, *, session_id: str, generation: int) -> None:
        active = self._active_preview
        owns = active is not None and frame.request_id == active.request_id
        if owns:
            self._active_preview = None
        if (
            not owns
            or frame.token.aborted
            or frame.request_id != self._preview_serial
            or frame.session_id != session_id
            or frame.generation != generation
        ):
            return
        if frame.error is None:
            cache_key = (session_id, frame.uri)
            self._preview_cache[cache_key] = frame.preview
            self._preview_cache.move_to_end(cache_key)
            while len(self._preview_cache) > _MAX_PREVIEW_CACHE:
                self._preview_cache.popitem(last=False)
        if self._highlighted_candidate() != frame.uri:
            return
        if frame.error is not None:
            self._composer.completion_preview = f"Preview unavailable: {frame.error}"
        elif frame.preview is None:
            self._composer.completion_preview = ""
        else:
            self._composer.completion_preview = _format_preview(frame.preview)

    @staticmethod
    def path_request(query: str) -> PathCompletionRequest:
        """Translate the draft token into the typed query, including recursion."""
        recursive = recursive_path_query(query)
        if recursive is None:
            return PathCompletionRequest(query=query, limit=_PATH_COMPLETION_LIMIT)
        base, fragment = recursive
        if fragment:
            joined = f"{base}/{fragment}" if base else fragment
        else:
            joined = f"{base}/" if base else ""
        return PathCompletionRequest(query=joined, depth=_PATH_RECURSIVE_DEPTH, limit=_PATH_COMPLETION_LIMIT)

    def _path_completion_token(self) -> tuple[int, int, str] | None:
        """Locate the path token under the caret; never a slash-command token."""
        text = self._composer.value
        cursor = self._composer.cursor

        at_idx = text[:cursor].rfind("@")
        if at_idx >= 0 and (at_idx == 0 or text[at_idx - 1] in " \t\n([{\"':"):
            token_mid = text[at_idx:cursor]
            if not any(c in " \t\n" for c in token_mid):
                after_at = text[at_idx + 1 :]
                stop_chars = " \t\n)]}\"'" if any(after_at.startswith((f"{s}://", f"{s}:")) for s in RESOURCE_COMPLETION_SCHEMES) else " \t\n)]}\"':"
                token_end = cursor
                while token_end < len(text) and text[token_end] not in stop_chars:
                    token_end += 1
                return at_idx, token_end, text[at_idx + 1 : cursor]

        slash_idx = text[:cursor].rfind("/")
        if slash_idx > 0 and text[slash_idx - 1] not in " \t\n":
            path_start = cursor
            while path_start > 0:
                prev = text[path_start - 1]
                if prev in " \t\n([{\"'" or (prev == ":" and not text[path_start:].startswith("//")):
                    break
                path_start -= 1
            path_token = text[path_start:cursor]
            if "/" in path_token and "\n" not in path_token:
                stop_chars = " \t\n)]}\"'" if _resource_scheme(path_token) is not None else " \t\n)]}\"':"
                token_end = cursor
                while token_end < len(text) and text[token_end] not in stop_chars:
                    token_end += 1
                return path_start, token_end, path_token
        return None

    def _slash_token(self) -> tuple[int, int, str] | None:
        """The slash-name token at the caret plus its replace range."""
        text = self._composer.value
        cursor = self._composer.cursor
        slash_idx = text[:cursor].rfind("/")
        if slash_idx < 0:
            return None
        if slash_idx > 0 and text[slash_idx - 1] not in " \t\n":
            return None
        prefix = text[slash_idx + 1 : cursor]
        if "\n" in prefix:
            return None
        token_end = cursor
        if any(ch.isspace() for ch in prefix):
            while token_end < len(text) and not text[token_end].isspace():
                token_end += 1
        else:
            while token_end < len(text) and (text[token_end].isalnum() or text[token_end] in "_-"):
                token_end += 1
        return slash_idx, token_end, prefix

    def request_shell_path_completion(
        self,
        *,
        catalog: InputCatalog,
        entry: PrefixEntry,
        session_id: str,
        generation: int,
    ) -> str | None:
        """Queue an explicit, dialect-bound shell token query; never read files here."""
        if entry.dialect is None:
            self.cancel()
            self._close_slash()
            return "Shell path completion unavailable: this prefix has no shell dialect"
        token, reason = shell_path_token(self._composer.value, self._composer.cursor, entry.prefix, entry.dialect)
        if token is None:
            self.cancel()
            self._close_slash()
            return f"Shell path completion unavailable: {reason or 'unsupported shell path'}"
        try:
            request = PathCompletionRequest(query=token.query, limit=_PATH_COMPLETION_LIMIT)
        except ValueError as exc:
            self.cancel()
            self._close_slash()
            return f"Shell path completion unavailable: {exc}"
        self._queue_path_completion(
            request,
            (token.start, token.end),
            catalog_revision=catalog.revision,
            session_id=session_id,
            generation=generation,
            shell_token=token,
        )
        return None

    def _request_path_completion(
        self,
        query: str,
        target_range: tuple[int, int],
        *,
        catalog_revision: str,
        session_id: str,
        generation: int,
    ) -> None:
        """Queue the newest automatic prompt path query."""
        try:
            request = self.path_request(query)
        except ValueError as exc:
            self.cancel()
            message = f"@path completion unavailable: {exc}"
            if self._failure_reported != message:
                self._failure_reported = message
                self._notice(message, "warning", session_id=session_id, generation=generation)
            self._close_slash()
            return
        self._queue_path_completion(
            request,
            target_range,
            catalog_revision=catalog_revision,
            session_id=session_id,
            generation=generation,
        )

    def _queue_path_completion(
        self,
        request: PathCompletionRequest,
        target_range: tuple[int, int],
        *,
        catalog_revision: str,
        session_id: str,
        generation: int,
        shell_token: ShellPathToken | None = None,
    ) -> None:
        self._serial += 1
        request_id = self._serial
        if self._pending is not None:
            self._pending.token.abort()
        if self._active_round is not None:
            self._active_round.token.abort()
        self._pending = _PathCompletionRound(
            request_id=request_id,
            request=request,
            target_range=target_range,
            draft=self._composer.value,
            cursor=self._composer.cursor,
            token=events.AbortToken(),
            session_id=session_id,
            generation=generation,
            catalog_revision=catalog_revision,
            shell_token=shell_token,
        )
        self._close_slash()
        self._start_pending()

    def _queue_resource_completion(
        self,
        query: str,
        target_range: tuple[int, int],
        *,
        catalog_revision: str,
        session_id: str,
        generation: int,
    ) -> None:
        self._serial += 1
        request_id = self._serial
        if self._pending is not None:
            self._pending.token.abort()
        if self._active_round is not None:
            self._active_round.token.abort()
        self._pending = _ResourceCompletionRound(
            request_id=request_id,
            query=query,
            target_range=target_range,
            draft=self._composer.value,
            cursor=self._composer.cursor,
            token=events.AbortToken(),
            session_id=session_id,
            generation=generation,
            catalog_revision=catalog_revision,
        )
        self._close_slash()
        self._start_pending()

    def _start_pending(self) -> None:
        if self._active_round is not None:
            return
        round_ = self._pending
        if round_ is None:
            return
        self._pending = None
        self._active_round = round_
        if isinstance(round_, _ResourceCompletionRound):
            self._work.submit(
                "ResourceCompletion",
                lambda: self._event_queue.put(
                    operations.complete_resources(
                        self._client,
                        session_id=round_.session_id,
                        generation=round_.generation,
                        request_id=round_.request_id,
                        query=round_.query,
                        limit=_PATH_COMPLETION_LIMIT,
                        token=round_.token,
                        target_range=round_.target_range,
                        draft=round_.draft,
                        cursor=round_.cursor,
                    )
                ),
            )
            return
        self._work.submit(
            "PathCompletion",
            lambda: self._event_queue.put(
                operations.complete_paths(
                    self._client,
                    session_id=round_.session_id,
                    generation=round_.generation,
                    request_id=round_.request_id,
                    request=round_.request,
                    token=round_.token,
                    target_range=round_.target_range,
                    draft=round_.draft,
                    cursor=round_.cursor,
                )
            ),
        )

    def _render_resource_completion(self, result: ResourceCompletionResult, target_range: tuple[int, int]) -> bool:
        selected = self._highlighted_candidate()
        candidates: list[str] = []
        descriptions: dict[str, str] = {}
        replacements: dict[str, str] = {}
        for entry in result.entries:
            scheme = _resource_scheme(entry.uri) or "resource"
            candidates.append(entry.uri)
            descriptions[entry.uri] = entry.label or f"{scheme} resource"
            replacements[entry.uri] = f"{entry.uri} "
        self._composer.completion_descriptions = descriptions
        self._composer.completion_groups = set()
        self._composer.set_completion(
            candidates,
            index=candidates.index(selected) if selected in candidates else 0,
            target_range=target_range,
        )
        self._replacements = replacements
        return bool(candidates)

    def _render_path_completion(
        self,
        result: PathCompletionResult,
        target_range: tuple[int, int],
        shell_token: ShellPathToken | None,
    ) -> bool:
        previous = self._composer.completion
        index = self._composer.completion_index
        selected = previous[index] if previous and 0 <= index < len(previous) else None
        candidates: list[str] = []
        descriptions: dict[str, str] = {}
        replacements: dict[str, str] = {}
        for entry in result.entries:
            replacement = (
                shell_path_replacement(shell_token, entry.path, entry.kind)
                if shell_token is not None
                else entry.path
                if entry.kind == "directory"
                else f"{entry.path} "
            )
            if replacement is None:
                continue
            candidates.append(entry.path)
            descriptions[entry.path] = entry.kind
            replacements[entry.path] = replacement
        self._composer.completion_descriptions = descriptions
        self._composer.completion_groups = set()
        self._composer.set_completion(
            candidates,
            index=candidates.index(selected) if selected in candidates else 0,
            target_range=target_range,
        )
        self._replacements = replacements
        return bool(candidates)

    def _close_slash(self) -> None:
        self._cancel_preview()
        self._composer.set_completion(())
        self._composer.completion_descriptions = {}
        self._composer.completion_groups = set()
        self._replacements = {}

    def _notice(self, text: str, tone: NoticeTone, *, session_id: str, generation: int) -> None:
        self._event_queue.put(events.NoticeEvent(text=text, tone=tone, session_id=session_id, generation=generation))


__all__ = ["CompletionController", "recursive_path_query"]
