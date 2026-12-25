"""Slash, path and resource completion with one active query and one pending draft."""

from __future__ import annotations

import queue
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from voidcode.capabilities.files.path_queries import PathCompletionRequest, PathCompletionResult
from voidcode.sdk._client_protocol import SessionTransport
from voidcode.sdk.commands import PrefixEntry
from voidcode.sdk.resources import RESOURCE_COMPLETION_SCHEMES, ResourceCompletionEntry, ResourceCompletionResult, ResourcePreview

from . import events, operations
from .composer import SHELL_ESCAPE_PREFIX, Composer
from .formatting import notice_row
from .input_catalog import ArgumentSuggestions, InputCatalog, PathArgumentHint, SessionArgumentHint
from .path_text import CompletionReplacement, quoted_path_at, quoted_path_under_cursor, workspace_path_replacement
from .shell_completion import ShellPathToken, shell_path_replacement, shell_path_token
from .styles import Styles
from .work import WorkGroup

_PATH_RECURSIVE_DEPTH = 6
_FAILURE_DESCRIPTIONS = {"unavailable": "unavailable", "contract": "contract failure", "error": "failed"}

_RESOURCE_SCHEME_DESCRIPTIONS: Mapping[str, str] = {
    "local": "Session scratch files",
    "artifact": "Session artifacts",
    "skill": "Workspace skills",
}

_MAX_PREVIEW_CACHE = 128


def _resource_scheme(query: str, *, require_path: bool = False) -> str | None:
    scheme, sep, path = query.partition("://")
    if sep and scheme in RESOURCE_COMPLETION_SCHEMES and (path or not require_path):
        return scheme
    return None


def _format_preview(preview: ResourcePreview) -> str:
    if preview.excerpt:
        return f"{preview.summary} — {preview.excerpt}"
    return preview.summary


@dataclass(frozen=True, slots=True)
class _CompletionRound:
    request: PathCompletionRequest | events.SessionCompletionRequest | str
    target_range: tuple[int, int]
    draft: str
    cursor: int
    session_id: str
    generation: int
    catalog_revision: str
    shell_token: ShellPathToken | None = None
    token: events.AbortToken = field(default_factory=events.AbortToken)


@dataclass(frozen=True, slots=True)
class _ResourcePreviewRound:
    uri: str
    session_id: str
    generation: int
    token: events.AbortToken = field(default_factory=events.AbortToken)


def recursive_path_query(query: str) -> tuple[str, str] | None:
    """Split an explicit ``DIR/**`` or ``DIR/**/FRAGMENT`` token.

    A bare ``**`` recurses from the workspace root. Only one trailing marker
    segment is recognized; anything else stays a literal prefix query, so the
    normal ``@path`` behavior is never reinterpreted.
    """
    marker = "**"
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
        client: SessionTransport,
    ) -> None:
        self._composer = composer
        self._styles = styles
        self._work = work
        self._event_queue = event_queue
        self._client = client
        self._active_round: _CompletionRound | None = None
        self._pending: _CompletionRound | None = None
        self._active_preview: _ResourcePreviewRound | None = None
        self._preview_cache: OrderedDict[tuple[str, str], ResourcePreview | None] = OrderedDict()
        self._failure_reported: str | None = None
        self._replacements: dict[str, CompletionReplacement] = {}

    def path_replacement(self, candidate: str) -> CompletionReplacement | None:
        """The accepted-text replacement for one popup candidate, if it is a path or resource."""
        return self._replacements.get(candidate)

    def set_styles(self, styles: Styles) -> None:
        self._styles = styles

    def _cancel_preview(self) -> None:
        active = self._active_preview
        self._active_preview = None
        if active is not None:
            active.token.abort()
        self._composer.completion_preview = ""

    def cancel(self) -> None:
        """Supersede every pending/active completion and preview round; their replies become stale."""
        self._pending = None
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
        self.cancel()
        if dismissed or self._composer.value.startswith(SHELL_ESCAPE_PREFIX) or catalog.is_prefix(self._composer.value):
            self._clear_popup()
            return
        # A known one-path slash argument owns its entire input before generic
        # prompt-token detection; spaces in a directory name are not new args.
        draft = self._composer.value
        cursor = self._composer.cursor
        prefix = draft[:cursor].lstrip()
        path_argument = catalog.complete_arguments(prefix[1:]) if prefix.startswith("/") else None
        if isinstance(path_argument, PathArgumentHint):
            if not catalog.revision:
                catalog = ensure_catalog()
            start = cursor - len(path_argument.query)
            quoted = quoted_path_at(draft, start, cursor)
            end = quoted.end if quoted is not None else max(cursor, len(draft.rstrip()))
            query = quoted.query if quoted is not None else path_argument.query.removeprefix("@")
            if self._skip_literal_absolute_path(start, query):
                return
            self._queue_path_argument(query, (start, end), catalog_revision=catalog.revision, session_id=session_id, generation=generation)
            return
        path_token = self._path_completion_token()
        if path_token is not None:
            start, end, query = path_token
            if self._skip_literal_absolute_path(start, query):
                return
            if self._composer.value[start : start + 1] == "@" and query.endswith(":") and query[:-1] in RESOURCE_COMPLETION_SCHEMES:
                scheme = query[:-1]
                root_uri = f"{scheme}://"
                self._composer.completion_descriptions = {root_uri: _RESOURCE_SCHEME_DESCRIPTIONS[scheme]}
                self._composer.completion_groups = {root_uri}
                self._composer.set_completion((root_uri,), index=0, target_range=(start, end))
                self._replacements = {root_uri: CompletionReplacement(root_uri)}
                return
            try:
                request = query if _resource_scheme(query) is not None else self.path_request(query)
            except ValueError as exc:
                message = f"@path completion unavailable: {exc}"
                if self._failure_reported != message:
                    self._failure_reported = message
                    self._event_queue.put(events.NoticeEvent(text=message, tone="warning", session_id=session_id, generation=generation))
                self._clear_popup()
                return
            self._queue_completion(request, (start, end), catalog_revision=catalog.revision, session_id=session_id, generation=generation)
            return
        slash_token = self._slash_token()
        if slash_token is None:
            self._clear_popup()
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
            if isinstance(arg_match, ArgumentSuggestions):
                suggestions = arg_match.suggestions
                arg_start = slash_idx + 1 + len(prefix) - len(arg_match.partial)
                target_range = (arg_start, token_end)
            elif isinstance(arg_match, SessionArgumentHint):
                arg_start = slash_idx + 1 + len(prefix) - len(arg_match.query)
                session_req = events.SessionCompletionRequest(
                    query=arg_match.query,
                    include_archived=arg_match.include_archived,
                    only_archived=arg_match.only_archived,
                )
                self._queue_completion(
                    session_req, (arg_start, token_end), catalog_revision=catalog.revision, session_id=session_id, generation=generation
                )
                return
        if not suggestions:
            self._clear_popup()
            return
        candidates = [suggestion.path for suggestion in suggestions]
        selected = self._highlighted_candidate()
        self._composer.set_completion(
            candidates,
            index=candidates.index(selected) if selected in candidates else 0,
            target_range=target_range,
        )
        self._replacements = {
            suggestion.path: CompletionReplacement(suggestion.replacement) for suggestion in suggestions if suggestion.replacement is not None
        }
        self._composer.completion_descriptions = {suggestion.path: suggestion.detail for suggestion in suggestions}
        self._composer.completion_groups = {suggestion.path for suggestion in suggestions if suggestion.has_children}

    def apply(
        self,
        frame: events.CompletionEvent,
        rows: list[str],
        *,
        catalog_revision: str,
        session_id: str,
        generation: int,
    ) -> None:
        """Retire only the active request, even if its draft has since been superseded."""
        active = self._active_round
        if active is None or frame.token is not active.token:
            return
        self._active_round = None
        self._start_pending()
        if (
            active.token.aborted
            or active.draft != self._composer.value
            or active.cursor != self._composer.cursor
            or active.catalog_revision != catalog_revision
            or active.session_id != session_id
            or active.generation != generation
        ):
            return
        result = frame.result
        if isinstance(result, events.CompletionFailure):
            if active.shell_token is not None:
                prefix = "Shell path completion unavailable"
            elif isinstance(active.request, events.SessionCompletionRequest):
                prefix = f"Session completion {_FAILURE_DESCRIPTIONS[result.kind]}"
            else:
                source = "@resource" if isinstance(active.request, str) else "@path"
                prefix = f"{source} completion {_FAILURE_DESCRIPTIONS[result.kind]}"
            message = f"{prefix}: {result.message}"
            if self._failure_reported != message:
                self._failure_reported = message
                rows.append(notice_row(message, "warning" if result.kind == "unavailable" else "error", self._styles))
            self._clear_popup()
            return
        self._failure_reported = None
        self._render_completion(result, active)
        if isinstance(result, ResourceCompletionResult):
            self.sync_preview(session_id=session_id, generation=generation)
        elif active.shell_token is not None and result.entries and not self._replacements:
            rows.append(notice_row("Shell path completion unavailable: no safe workspace paths", "warning", self._styles))

    def _highlighted_candidate(self) -> str | None:
        candidates = self._composer.completion
        index = self._composer.completion_index
        if not candidates or not (0 <= index < len(candidates)):
            return None
        return candidates[index]

    def sync_preview(self, *, session_id: str, generation: int) -> None:
        """Fetch a bounded async preview for the currently highlighted resource URI."""
        uri = self._highlighted_candidate()
        if uri is None or _resource_scheme(uri, require_path=True) is None:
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
        preview = _ResourcePreviewRound(uri=uri, session_id=session_id, generation=generation)
        self._active_preview = preview
        self._composer.completion_preview = f"Loading preview for {uri}…"
        self._work.submit(
            "ResourcePreview",
            lambda: self._event_queue.put(
                operations.preview_resource(
                    self._client,
                    session_id=session_id,
                    generation=generation,
                    uri=uri,
                    token=preview.token,
                )
            ),
        )

    def apply_preview(self, frame: events.ResourcePreviewEvent, *, session_id: str, generation: int) -> None:
        active = self._active_preview
        if active is None or frame.token is not active.token:
            return
        self._active_preview = None
        if active.token.aborted or active.session_id != session_id or active.generation != generation:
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
            return PathCompletionRequest(query=query)
        base, fragment = recursive
        if fragment:
            joined = f"{base}/{fragment}" if base else fragment
        else:
            joined = f"{base}/" if base else ""
        return PathCompletionRequest(query=joined, depth=_PATH_RECURSIVE_DEPTH)

    def _path_completion_token(self) -> tuple[int, int, str] | None:
        """Locate the path token under the caret; never a slash-command token."""
        text = self._composer.value
        cursor = self._composer.cursor

        quoted = quoted_path_under_cursor(text, cursor)
        if quoted is not None:
            return quoted.start, quoted.end, quoted.query

        at_idx = text[:cursor].rfind("@")
        if at_idx >= 0 and (at_idx == 0 or text[at_idx - 1] in " \t\n([{\"':"):
            token_mid = text[at_idx:cursor]
            if not any(c in " \t\n" for c in token_mid):
                after_at = text[at_idx + 1 :]
                stop_chars = " \t\n)]}\"'" if any(after_at.startswith(f"{s}:") for s in RESOURCE_COMPLETION_SCHEMES) else " \t\n)]}\"':"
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
        self.cancel()
        if entry.dialect is None:
            self._clear_popup()
            return "Shell path completion unavailable: this prefix has no shell dialect"
        token, reason = shell_path_token(self._composer.value, self._composer.cursor, entry.prefix, entry.dialect)
        if token is None:
            self._clear_popup()
            return f"Shell path completion unavailable: {reason or 'unsupported shell path'}"
        try:
            request = PathCompletionRequest(query=token.query)
        except ValueError as exc:
            self._clear_popup()
            return f"Shell path completion unavailable: {exc}"
        self._queue_completion(
            request,
            (token.start, token.end),
            catalog_revision=catalog.revision,
            session_id=session_id,
            generation=generation,
            shell_token=token,
        )
        return None

    def _skip_literal_absolute_path(self, start: int, query: str) -> bool:
        """Do not rebase literal client paths onto the server workspace."""
        if self._composer.value[start : start + 1] == "@" or not (Path(query).is_absolute() or query.startswith("~")):
            return False
        self._clear_popup()
        self._composer.completion_notice = "Workspace paths only · type full path"
        return True

    def _queue_path_argument(
        self,
        query: str,
        target_range: tuple[int, int],
        *,
        catalog_revision: str,
        session_id: str,
        generation: int,
    ) -> None:
        try:
            request = self.path_request(query)
        except ValueError as exc:
            message = f"@path completion unavailable: {exc}"
            if self._failure_reported != message:
                self._failure_reported = message
                self._event_queue.put(events.NoticeEvent(text=message, tone="warning", session_id=session_id, generation=generation))
            self._clear_popup()
            return
        self._queue_completion(request, target_range, catalog_revision=catalog_revision, session_id=session_id, generation=generation)

    def _queue_completion(
        self,
        request: PathCompletionRequest | events.SessionCompletionRequest | str,
        target_range: tuple[int, int],
        *,
        catalog_revision: str,
        session_id: str,
        generation: int,
        shell_token: ShellPathToken | None = None,
    ) -> None:
        self._pending = _CompletionRound(
            request=request,
            target_range=target_range,
            draft=self._composer.value,
            cursor=self._composer.cursor,
            session_id=session_id,
            generation=generation,
            catalog_revision=catalog_revision,
            shell_token=shell_token,
        )
        self._clear_popup()
        self._start_pending()

    def _start_pending(self) -> None:
        pending = self._pending
        if self._active_round is not None or pending is None:
            return
        self._pending = None
        self._active_round = pending
        self._work.submit(
            "Completion",
            lambda: self._event_queue.put(
                operations.complete(
                    self._client,
                    session_id=pending.session_id,
                    generation=pending.generation,
                    request=pending.request,
                    token=pending.token,
                )
            ),
        )

    def _render_completion(
        self,
        result: PathCompletionResult | ResourceCompletionResult | events.SessionCompletionResult,
        active: _CompletionRound,
    ) -> None:
        descriptions: dict[str, str] = {}
        replacements: dict[str, CompletionReplacement] = {}
        groups: set[str] = set()
        path_candidates: set[str] = set()
        for entry in result.entries:
            if isinstance(entry, events.SessionCompletionEntry):
                descriptions[entry.session_id] = entry.detail
                replacements[entry.session_id] = CompletionReplacement(f"{entry.session_id} ")
                continue
            if isinstance(entry, ResourceCompletionEntry):
                descriptions[entry.uri] = entry.label or f"{_resource_scheme(entry.uri)} resource"
                replacements[entry.uri] = CompletionReplacement(f"{entry.uri} ")
                continue
            if active.shell_token is not None:
                shell_replacement = shell_path_replacement(active.shell_token, entry.path, entry.kind)
                replacement = CompletionReplacement(shell_replacement) if shell_replacement is not None else None
            else:
                replacement = workspace_path_replacement(entry.path, entry.kind)
            if replacement is None:
                continue
            descriptions[entry.path] = entry.kind
            path_candidates.add(entry.path)
            replacements[entry.path] = replacement
        if (
            active.shell_token is None
            and isinstance(active.request, PathCompletionRequest)
            and active.request.query == ""
            and active.draft[active.target_range[0] : active.target_range[0] + 1] == "@"
        ):
            for scheme in RESOURCE_COMPLETION_SCHEMES:
                root_uri = f"{scheme}://"
                descriptions[root_uri] = _RESOURCE_SCHEME_DESCRIPTIONS[scheme]
                replacements[root_uri] = CompletionReplacement(root_uri)
                groups.add(root_uri)
        self._composer.completion_descriptions = descriptions
        self._composer.completion_groups = groups
        self._composer.set_completion(tuple(replacements), target_range=active.target_range, path_candidates=path_candidates)
        self._replacements = replacements
        if isinstance(result, PathCompletionResult) and isinstance(active.request, PathCompletionRequest):
            at_reference = active.draft[active.target_range[0] : active.target_range[0] + 1] == "@"
            if result.truncated:
                self._composer.completion_notice = f"{len(result.entries)} paths returned · refine search"
            elif not replacements:
                self._composer.completion_notice = (
                    "No paths · @**/name searches deeper" if at_reference and active.request.depth == 1 else "No matching existing paths"
                )
            elif at_reference and not active.request.query and active.request.depth == 1:
                self._composer.completion_notice = "@**/name searches nested files"

    def _clear_popup(self) -> None:
        self._composer.set_completion(())
        self._composer.completion_descriptions = {}
        self._composer.completion_groups = set()
        self._replacements = {}


__all__ = ["CompletionController", "recursive_path_query"]
