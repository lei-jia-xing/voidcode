"""Async operation bodies for the TUI: one request, one typed response event.

The app owns submission and state; these functions only perform one client or
config operation and build the frame the event pump will apply.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from voidcode._rewind_restore import rewind_with_file_restore as _run_rewind_with_file_restore
from voidcode.auth_store import AuthStore, auth_path
from voidcode.capabilities.atomic_file import replace_file
from voidcode.capabilities.files.path_queries import PATH_COMPLETION, PathCompletionRequest, PathCompletionResult
from voidcode.capabilities.providers.dispatch import RegisteredProvider, native_provider_inputs, provider_configs
from voidcode.capabilities.providers.native.model_catalog import static_catalog_model_ids
from voidcode.capabilities.providers.native.naming import BUILTIN_PROVIDER_IDS, canonical_provider_id
from voidcode.config import CONFIG_FILE_NAME, ModelField, load_config, resolve_providers, update_model_section, update_tui_section
from voidcode.sdk._client_protocol import SessionTransport
from voidcode.sdk.provider import ImageAttachment, ProviderExecutionError, ProviderTurnResult
from voidcode.sdk.resources import (
    ResourceCompletionResult,
    ResourceContractError,
    ResourcePreview,
    ResourceUnavailable,
    ResourceUnsupported,
)
from voidcode.sdk.services import QueryContractError, QueryUnavailable, read_artifact_bytes
from voidcode.sdk.transcript import TranscriptEntry
from voidcode.sdk.views import PluginViewDescriptor

from .attachments import MAX_IMAGE_BYTES, MAX_PENDING_IMAGES, MAX_TOTAL_IMAGE_BYTES, PendingAttachments, PendingImage
from .events import (
    AbortToken,
    CancelledFollowup,
    CancelledFollowupRecallEvent,
    CommandInputReadyEvent,
    CompletionEvent,
    CompletionFailure,
    CopySnippetsFailedEvent,
    CopySnippetsLoadedEvent,
    FollowupsLoadedEvent,
    FollowupsLoadFailedEvent,
    FollowupWithdrawFailedEvent,
    FollowupWithdrawnEvent,
    LiveInputReadyEvent,
    LiveViewsFailedEvent,
    LiveViewsLoadedEvent,
    ModelChoicesLoadedEvent,
    ModelSwitchDoneEvent,
    NoticeEvent,
    PermissionRevokedEvent,
    PermissionsFailedEvent,
    PermissionsLoadedEvent,
    ResourcePreviewEvent,
    RewindFilePreviewEvent,
    RewindPointsFailedEvent,
    RewindPointsLoadedEvent,
    SessionCompletionEntry,
    SessionCompletionRequest,
    SessionCompletionResult,
    SessionCreatedEvent,
    SessionCreateFailedEvent,
    SessionRewindFailedEvent,
    SessionRewoundEvent,
    SessionsFailedEvent,
    SessionsLoadedEvent,
    ThemeSavedEvent,
    ThinkingBlock,
    ThinkingBlocksFailedEvent,
    ThinkingBlocksLoadedEvent,
    TraceFailedEvent,
    TraceLoadedEvent,
    TranscriptExportedEvent,
    TranscriptExportFailedEvent,
)
from .output_reuse import (
    export_transcript_jsonl,
    export_transcript_markdown,
    extract_copy_snippets,
    write_transcript_export,
)
from .views import InteractiveModelPicker


class _ClientQueryTransport:
    def __init__(self, client: SessionTransport, session_id: str) -> None:
        self._client = client
        self._session_id = session_id

    def query(self, name: str, arguments: Mapping[str, object] | None = None) -> Mapping[str, object] | None:
        if name != PATH_COMPLETION.name:
            raise QueryContractError(f"path completion transport cannot answer {name!r}")
        return self._client.complete_paths(self._session_id, dict(arguments or {}))


def complete(
    client: SessionTransport,
    *,
    session_id: str,
    generation: int,
    request: PathCompletionRequest | SessionCompletionRequest | str,
    token: AbortToken,
) -> CompletionEvent:
    """Ask for workspace paths, resource URIs, or session IDs using their typed contracts."""
    result: PathCompletionResult | ResourceCompletionResult | SessionCompletionResult | CompletionFailure
    try:
        if isinstance(request, SessionCompletionRequest):
            rows = client.list_sessions(limit=50, include_archived=request.include_archived)
            needle = request.query.casefold()
            entries: list[SessionCompletionEntry] = []
            for row in rows:
                if request.only_archived and row.archived_at is None:
                    continue
                if needle and needle not in row.session_id.casefold() and needle not in (row.summary or "").casefold():
                    continue
                detail = f"{row.status} · {row.turn}t"
                if row.summary:
                    excerpt = " ".join(row.summary.split())
                    if len(excerpt) > 48:
                        excerpt = excerpt[:45] + "…"
                    detail = f"{detail} · {excerpt}"
                entries.append(SessionCompletionEntry(session_id=row.session_id, detail=detail))
            result = SessionCompletionResult(query=request.query, entries=tuple(entries))
        elif isinstance(request, str):
            limit = 50
            raw = client.complete_resources(session_id, request, limit=limit)
            result = ResourceCompletionResult.from_payload(raw, expected_query=request, limit=limit)
        else:
            transport = _ClientQueryTransport(client, session_id)
            paths = PATH_COMPLETION.ask(transport, request)
            assert paths is not None  # The list query rejects null answers.
            if not paths.entries and request.query and request.mode == "prefix" and not token.aborted:
                paths = PATH_COMPLETION.ask(transport, request.model_copy(update={"mode": "fuzzy"}))
                assert paths is not None
            result = paths
    except (QueryUnavailable, ResourceUnavailable, ResourceUnsupported) as exc:
        result = CompletionFailure("unavailable", str(exc))
    except (QueryContractError, ResourceContractError) as exc:
        result = CompletionFailure("contract", str(exc))
    except Exception as exc:
        result = CompletionFailure("error", str(exc))
    return CompletionEvent(token=token, result=result, session_id=session_id, generation=generation)


def preview_resource(
    client: SessionTransport,
    *,
    session_id: str,
    generation: int,
    uri: str,
    token: AbortToken,
) -> ResourcePreviewEvent:
    """Fetch one compact detail preview for the highlighted resource candidate."""
    preview: ResourcePreview | None = None
    error: str | None = None
    try:
        raw = client.preview_resource(session_id, uri)
        if raw is not None:
            preview = ResourcePreview.from_payload(raw, expected_uri=uri)
    except Exception as exc:
        error = str(exc)
    return ResourcePreviewEvent(
        token=token,
        uri=uri,
        preview=preview,
        error=error,
        session_id=session_id,
        generation=generation,
    )


def list_sessions(
    client: SessionTransport, *, session_id: str, generation: int, include_archived: bool = False
) -> SessionsLoadedEvent | SessionsFailedEvent:
    try:
        sessions = tuple(client.list_sessions(include_archived=include_archived))
    except Exception as exc:
        return SessionsFailedEvent(error=str(exc), session_id=session_id, generation=generation)
    return SessionsLoadedEvent(sessions=sessions, include_archived=include_archived, session_id=session_id, generation=generation)


def search_sessions(
    client: SessionTransport,
    query: str,
    *,
    session_id: str,
    generation: int,
    include_archived: bool = False,
) -> SessionsLoadedEvent | SessionsFailedEvent:
    try:
        hits = tuple(client.search_sessions(query, include_archived=include_archived))
    except Exception as exc:
        return SessionsFailedEvent(error=str(exc), session_id=session_id, generation=generation)
    return SessionsLoadedEvent(
        sessions=tuple(hit.session for hit in hits),
        include_archived=include_archived,
        search_query=query,
        search_hits=hits,
        session_id=session_id,
        generation=generation,
    )


def change_session_archive(client: SessionTransport, target: str | None, *, archived: bool, session_id: str, generation: int) -> NoticeEvent:
    try:
        target_id = client.resolve_session(target).session_id if target is not None else session_id
        row = client.set_session_archived(target_id, archived=archived)
    except Exception as exc:
        return NoticeEvent(text=str(exc), tone="error", session_id=session_id, generation=generation)
    verb = "Archived" if row.archived_at is not None else "Restored"
    return NoticeEvent(text=f"{verb} session branch {row.session_id}", session_id=session_id, generation=generation)


def inspect_session_prune(client: SessionTransport, target: str | None, *, session_id: str, generation: int) -> tuple[NoticeEvent, ...]:
    try:
        target_id = client.resolve_session(target).session_id if target is not None else session_id
        plan = client.session_prune_plan(target_id)
    except Exception as exc:
        return (NoticeEvent(text=str(exc), tone="error", session_id=session_id, generation=generation),)
    summary = f"Prune plan for {plan.session_id}: {plan.session_count} session(s), {plan.event_count} event(s)"
    notes = [NoticeEvent(text=summary, session_id=session_id, generation=generation)]
    for blocker in plan.known_blockers:
        origin = blocker.session_id or blocker.state_file or "workspace state"
        reference = f" · {blocker.reference_id}" if blocker.reference_id is not None else ""
        detail = f" · {blocker.detail}" if blocker.detail else ""
        text = f"{blocker.kind.replace('_', ' ')} · {origin}{reference}{detail}"
        notes.append(NoticeEvent(text=text, tone="warning", session_id=session_id, generation=generation))
    if not plan.known_blockers:
        notes.append(NoticeEvent(text="Ready for the offline prune command.", session_id=session_id, generation=generation))
    return tuple(notes)


def load_permissions(client: SessionTransport, *, session_id: str, generation: int) -> PermissionsLoadedEvent | PermissionsFailedEvent:
    try:
        policy = client.approval_policy_status(session_id)
    except Exception as exc:
        return PermissionsFailedEvent(error=str(exc), session_id=session_id, generation=generation)
    return PermissionsLoadedEvent(policy=policy, session_id=session_id, generation=generation)


def revoke_permission(client: SessionTransport, *, rule_id: str, session_id: str, generation: int) -> PermissionRevokedEvent:
    try:
        revoked = client.revoke_approval_policy(session_id, rule_id)
    except Exception as exc:
        return PermissionRevokedEvent(rule_id=rule_id, revoked=False, error=str(exc), session_id=session_id, generation=generation)
    return PermissionRevokedEvent(rule_id=rule_id, revoked=bool(revoked), session_id=session_id, generation=generation)


def create_session(
    client: SessionTransport,
    *,
    session_id: str,
    generation: int,
    draft: str | None = None,
    submit: bool = False,
) -> SessionCreatedEvent | SessionCreateFailedEvent:
    try:
        created = client.create_session()
    except Exception as exc:
        return SessionCreateFailedEvent(error=str(exc), session_id=session_id, generation=generation)
    return SessionCreatedEvent(
        new_session_id=created.session_id,
        draft=draft,
        submit=submit,
        session_id=session_id,
        generation=generation,
    )


def load_rewind_points(
    client: SessionTransport,
    *,
    session_id: str,
    generation: int,
    turn_index: int | None = None,
    carry_summary: bool = False,
) -> RewindPointsLoadedEvent | RewindPointsFailedEvent:
    try:
        points = tuple(client.rewind_points(session_id))
    except Exception as exc:
        return RewindPointsFailedEvent(error=str(exc), session_id=session_id, generation=generation)
    return RewindPointsLoadedEvent(
        points=points,
        turn_index=turn_index,
        carry_summary=carry_summary,
        session_id=session_id,
        generation=generation,
    )


def rewind_session(
    client: SessionTransport,
    *,
    session_id: str,
    generation: int,
    before_sequence: int | None = None,
    carry_summary: bool = False,
) -> SessionRewoundEvent | SessionRewindFailedEvent:
    try:
        receipt = client.rewind(session_id, before_sequence=before_sequence, carry_summary=carry_summary)
    except Exception as exc:
        return SessionRewindFailedEvent(error=str(exc), session_id=session_id, generation=generation)
    return SessionRewoundEvent(receipt=receipt, session_id=session_id, generation=generation)


def prepare_rewind(
    client: SessionTransport,
    *,
    session_id: str,
    generation: int,
    before_sequence: int | None = None,
    check_snapshots: bool = False,
    expected_revision: str = "",
    carry_summary: bool = False,
) -> RewindFilePreviewEvent | SessionRewoundEvent | SessionRewindFailedEvent:
    """Preview state actions, external effects, active source-branch work, and tracked file changes before forking."""
    try:
        plan = client.rewind_plan(session_id, before_sequence=before_sequence)
    except Exception as exc:
        return SessionRewindFailedEvent(error=str(exc), session_id=session_id, generation=generation)

    eff = plan.effects
    target_before = before_sequence if before_sequence is not None else plan.rewound_user_sequence
    target_through = plan.through_sequence

    preview_data: Mapping[str, object] = {}
    presentation = None
    actionable = 0
    if check_snapshots and expected_revision:
        try:
            if target_before is None:
                points = client.rewind_points(session_id)
                target = points[-1] if points else None
                if target is not None:
                    target_before = target.sequence
                    target_through = target.through_sequence
            if target_before is not None:
                preview = client.invoke_command(
                    session_id,
                    "snapshots.preview",
                    {"through_sequence": target_through},
                    expected_revision=expected_revision,
                )
                if preview.status == "ok" and isinstance(preview.data, Mapping):
                    preview_data = preview.data
                    presentation = preview.presentation
                    raw_actionable = preview_data.get("actionable_count")
                    if type(raw_actionable) is int:
                        actionable = raw_actionable
        except Exception:
            # Preview failure must never block conversation /rewind fallback.
            preview_data = {}
            presentation = None

    has_plan_warnings = bool(
        eff.source_active_children
        or eff.source_active_processes
        or eff.irreversible_effects
        or any(action.action != "restored" for action in eff.state_actions)
    )
    if (actionable > 0 or has_plan_warnings) and target_before is not None:
        return RewindFilePreviewEvent(
            before_sequence=target_before,
            through_sequence=target_through,
            preview_data=preview_data,
            presentation=presentation,
            plan=plan if has_plan_warnings else None,
            carry_summary=carry_summary,
            session_id=session_id,
            generation=generation,
        )
    return rewind_session(
        client,
        session_id=session_id,
        generation=generation,
        before_sequence=before_sequence,
        carry_summary=carry_summary,
    )


def rewind_with_file_restore(
    client: SessionTransport,
    *,
    session_id: str,
    generation: int,
    before_sequence: int | None = None,
    restore_mode: Literal["none", "safe", "force"] = "none",
    carry_summary: bool = False,
) -> SessionRewoundEvent | SessionRewindFailedEvent:
    """Fork the session and optionally apply tracked workspace file restore."""
    try:
        outcome = _run_rewind_with_file_restore(
            client,
            session_id=session_id,
            before_sequence=before_sequence,
            carry_summary=carry_summary,
            restore_files=restore_mode in ("safe", "force"),
            include_conflicts=restore_mode == "force",
        )
    except Exception as exc:
        return SessionRewindFailedEvent(error=str(exc), session_id=session_id, generation=generation)
    file_restore: Mapping[str, object] | None = None
    file_restore_error: str | None = None
    if outcome.restore_error is not None:
        file_restore_error = outcome.restore_error
    elif outcome.restore_result is not None:
        res = outcome.restore_result
        if res.status == "ok" and isinstance(res.data, Mapping):
            file_restore = res.data
        else:
            file_restore_error = res.error or f"snapshots.restore settled with status {res.status}"
    return SessionRewoundEvent(
        receipt=outcome.receipt,
        file_restore=file_restore,
        file_restore_error=file_restore_error,
        session_id=session_id,
        generation=generation,
    )


def load_live_views(client: SessionTransport, *, session_id: str, generation: int) -> LiveViewsLoadedEvent | LiveViewsFailedEvent:
    try:
        snapshot = client.views(session_id)
    except Exception as exc:
        return LiveViewsFailedEvent(error=str(exc), session_id=session_id, generation=generation)
    return LiveViewsLoadedEvent(revision_id=snapshot.revision_id, views=snapshot.views, session_id=session_id, generation=generation)


def load_trace(client: SessionTransport, *, session_id: str, generation: int) -> TraceLoadedEvent | TraceFailedEvent:
    try:
        report = client.trace(session_id, include_children=True)
    except Exception as exc:
        return TraceFailedEvent(error=str(exc), session_id=session_id, generation=generation)
    return TraceLoadedEvent(report=report, session_id=session_id, generation=generation)


def _read_full_transcript(client: SessionTransport, session_id: str) -> tuple[TranscriptEntry, ...]:
    entries: list[TranscriptEntry] = []
    after = 0
    while True:
        page = client.transcript(session_id, after_sequence=after, limit=200)
        entries.extend(page.entries)
        if not page.has_more or page.next_sequence <= after:
            break
        after = page.next_sequence
    return tuple(entries)


def load_copy_snippets(client: SessionTransport, *, session_id: str, generation: int) -> CopySnippetsLoadedEvent | CopySnippetsFailedEvent:
    try:
        entries = _read_full_transcript(client, session_id)
        snippets = extract_copy_snippets(entries)
    except Exception as exc:
        return CopySnippetsFailedEvent(error=str(exc), session_id=session_id, generation=generation)
    return CopySnippetsLoadedEvent(snippets=snippets, session_id=session_id, generation=generation)


def load_thinking_blocks(client: SessionTransport, *, session_id: str, generation: int) -> ThinkingBlocksLoadedEvent | ThinkingBlocksFailedEvent:
    """Read committed reasoning blocks for the current session off the UI thread."""
    try:
        entries = _read_full_transcript(client, session_id)
    except Exception as exc:
        return ThinkingBlocksFailedEvent(error=str(exc), session_id=session_id, generation=generation)
    blocks = tuple(
        ThinkingBlock(sequence=entry.sequence, reasoning=entry.content.reasoning)
        for entry in entries
        if isinstance(entry.content, ProviderTurnResult) and isinstance(entry.content.reasoning, str) and entry.content.reasoning.strip()
    )
    return ThinkingBlocksLoadedEvent(blocks=blocks, session_id=session_id, generation=generation)


def export_transcript(
    client: SessionTransport,
    *,
    session_id: str,
    fmt: Literal["markdown", "jsonl"],
    target_path: str | None,
    base_dir: Path,
    generation: int,
) -> TranscriptExportedEvent | TranscriptExportFailedEvent:
    try:
        entries = _read_full_transcript(client, session_id)
        body = export_transcript_jsonl(entries) if fmt == "jsonl" else export_transcript_markdown(session_id, entries)
        written_path, byte_len = write_transcript_export(
            body,
            session_id=session_id,
            fmt=fmt,
            base_dir=base_dir,
            target_path=target_path,
        )
    except Exception as exc:
        return TranscriptExportFailedEvent(error=str(exc), session_id=session_id, generation=generation)
    return TranscriptExportedEvent(
        path=str(written_path),
        fmt=fmt,
        entries_count=len(entries),
        byte_len=byte_len,
        session_id=session_id,
        generation=generation,
    )


def recall_cancelled_followup(
    client: SessionTransport, followup: CancelledFollowup, *, session_id: str, generation: int
) -> CancelledFollowupRecallEvent:
    """Prepare the entire recalled prompt and its original immutable images, or none."""
    try:
        if followup.max_steps is not None:
            raise ValueError("Original follow-up used an explicit step cap; resend with that cap")
        if followup.has_output_schema:
            raise ValueError("Original follow-up used an output schema; resend with SDK")
        if len(followup.images) != followup.image_count:
            raise ValueError("Original attachments unavailable; reattach them before resending the text")
        if (
            len(followup.images) > MAX_PENDING_IMAGES
            or any(not 0 < ref.bytes <= MAX_IMAGE_BYTES for ref in followup.images)
            or sum(ref.bytes for ref in followup.images) > MAX_TOTAL_IMAGE_BYTES
        ):
            raise ValueError("Original attachments exceed the composer limits")
        pending = PendingAttachments()
        for ref in followup.images:
            raw = read_artifact_bytes(client, ref.sha256, max_bytes=ref.bytes)
            if len(raw) != ref.bytes or hashlib.sha256(raw).hexdigest() != ref.sha256:
                raise ValueError("Original attachment bytes do not match the retained reference")
            attachment = ImageAttachment(ref.media_type, base64.b64encode(raw).decode("ascii"), ref.sha256)
            pending.add(PendingImage.from_attachment(attachment))
        return CancelledFollowupRecallEvent(followup=followup, images=pending.items, session_id=session_id, generation=generation)
    except Exception as exc:
        return CancelledFollowupRecallEvent(followup=followup, error=str(exc), session_id=session_id, generation=generation)


def load_followups(client: SessionTransport, *, session_id: str, generation: int) -> FollowupsLoadedEvent | FollowupsLoadFailedEvent:
    try:
        receipt = client.list_followups(session_id)
    except Exception as exc:
        return FollowupsLoadFailedEvent(error=str(exc), session_id=session_id, generation=generation)
    return FollowupsLoadedEvent(followups=receipt.followups, session_id=session_id, generation=generation)


def withdraw_followup(
    client: SessionTransport,
    *,
    session_id: str,
    continuation_id: str,
    expected_revision: str,
    generation: int,
) -> FollowupWithdrawnEvent | FollowupWithdrawFailedEvent:
    try:
        receipt = client.withdraw_followup(session_id, continuation_id, expected_revision=expected_revision)
    except Exception as exc:
        return FollowupWithdrawFailedEvent(error=str(exc), session_id=session_id, generation=generation)
    return FollowupWithdrawnEvent(receipt=receipt, session_id=session_id, generation=generation)


_LIVE_MODEL_CACHE_TTL_SECONDS = 60.0
_LIVE_MODEL_CACHE_LOCK = threading.Lock()
_LIVE_MODEL_CACHE: dict[tuple[str, str, str], tuple[float, tuple[str, ...]]] = {}


def _provider_config_digest(raw_entry: object) -> str:
    encoded = json.dumps(raw_entry, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _live_provider_models(workspace: Path, provider: str, all_providers: Mapping[str, object]) -> tuple[str, ...]:
    digest = _provider_config_digest(all_providers.get(provider))
    cache_key = (str(workspace.resolve()), provider, digest)
    now = time.monotonic()
    with _LIVE_MODEL_CACHE_LOCK:
        cached = _LIVE_MODEL_CACHE.get(cache_key)
        if cached is not None and now - cached[0] < _LIVE_MODEL_CACHE_TTL_SECONDS:
            return cached[1]
    parsed = provider_configs({"providers": all_providers})
    registered = RegisteredProvider(provider, parsed)
    try:
        listed = registered.list_models() or ()
    finally:
        registered.close()
    with _LIVE_MODEL_CACHE_LOCK:
        _LIVE_MODEL_CACHE[cache_key] = (time.monotonic(), listed)
    return listed


def load_model_choices(workspace: Path, *, picker: InteractiveModelPicker, session_id: str, generation: int) -> ModelChoicesLoadedEvent:
    """Read the packaged catalog plus live model lists for dynamic configured providers."""
    try:
        config = load_config(workspace, allow_missing=True)
        from voidcode.bootstrap import bundled_sources, discover_plugin_entries, merged_entries

        entries = merged_entries(config, bundled_sources(), discover_plugin_entries(workspace))
        entry = entries.get("providers")
        native_enabled = entry is not None and entry.enabled and entry.path is None
        stored = AuthStore(auth_path()).read_all()
        providers = resolve_providers(config, stored_credentials=stored) if native_enabled else {}
        native = native_provider_inputs({"providers": providers})["providers"]
        assert isinstance(native, Mapping)
        models_list: list[str] = []
        live_errors: list[str] = []
        for provider in native:
            static_ids = static_catalog_model_ids(provider)
            if static_ids:
                models_list.extend(f"{provider}/{model}" for model in static_ids)
                continue
            try:
                live_ids = _live_provider_models(workspace, provider, native)
            except (ProviderExecutionError, ValueError, OSError) as exc:
                live_errors.append(f"{provider}: {exc}")
                continue
            models_list.extend(f"{provider}/{model}" for model in live_ids)
        # An explicitly configured external model is selectable without
        # attempting to use the native OpenAI-compatible discovery transport.
        targets = (() if config.model.model is None else (config.model.model,)) + tuple(config.model.roles.as_mapping().values())
        for target in targets:
            provider_id = canonical_provider_id(target.partition("/")[0])
            if (not native_enabled or provider_id not in BUILTIN_PROVIDER_IDS) and target not in models_list:
                models_list.append(target)
        warning = f"{'; '.join(live_errors)}. Use /model <provider/model> for a custom model." if live_errors else None
        if not models_list and warning:
            return ModelChoicesLoadedEvent(
                picker=picker,
                error=warning,
                session_id=session_id,
                generation=generation,
            )
        models = tuple(models_list)
    except (OSError, ValueError) as exc:
        return ModelChoicesLoadedEvent(picker=picker, error=str(exc), session_id=session_id, generation=generation)
    return ModelChoicesLoadedEvent(picker=picker, models=models, warning=warning, session_id=session_id, generation=generation)


def _is_model_outside_local_catalog(workspace: Path, model_id: str) -> bool:
    """True only when a local static or cached live catalog exists for the provider and omits ``model_id``."""
    if "/" not in model_id:
        return False
    provider, rest = model_id.split("/", 1)
    norm_provider = provider.strip().lower()
    norm_model = rest.strip().lower()
    if not norm_provider or not norm_model:
        return False
    static_ids = static_catalog_model_ids(norm_provider)
    if static_ids:
        return norm_model not in static_ids
    workspace_key = str(workspace.resolve())
    with _LIVE_MODEL_CACHE_LOCK:
        for (ws_key, cached_provider, _digest), (_ts, listed) in _LIVE_MODEL_CACHE.items():
            if ws_key == workspace_key and cached_provider.strip().lower() == norm_provider and listed:
                return norm_model not in {item.strip().lower() for item in listed}
    return False


def _rollback_model_config(config_path: Path, previous_bytes: bytes | None, written_bytes: bytes | None) -> str | None:
    """Restore ``voidcode.toml`` after a rejected ``reload``, without clobbering concurrent writes."""
    if written_bytes is None:
        return None
    try:
        if previous_bytes is None:
            if config_path.is_file() and not config_path.is_symlink() and config_path.read_bytes() == written_bytes:
                config_path.unlink(missing_ok=True)
            return None
        replace_file(config_path, previous_bytes, expected_content=written_bytes)
        return None
    except OSError as exc:
        return f" (config rollback failed: {exc})"


def switch_model(
    client: SessionTransport,
    *,
    workspace: Path,
    field: ModelField,
    value: str | int,
    revision: str,
    session_id: str,
) -> ModelSwitchDoneEvent:
    """Return a workspace-scoped receipt; session_id only authorizes the reload call."""
    config_path = workspace / CONFIG_FILE_NAME
    previous_bytes: bytes | None = None
    try:
        if config_path.is_symlink():
            raise ValueError(f"not a regular file: {CONFIG_FILE_NAME}")
        previous_bytes = config_path.read_bytes() if config_path.is_file() else None
        update_model_section(workspace, field, value)
        written_bytes = config_path.read_bytes() if config_path.is_file() and not config_path.is_symlink() else None
    except Exception as exc:
        return ModelSwitchDoneEvent(ok=False, stage="config", field=field, error=str(exc))
    receipt = reload_workspace(client, revision=revision, session_id=session_id)
    if receipt.ok:
        value_text = str(value)
        return ModelSwitchDoneEvent(
            ok=True,
            revision=receipt.revision,
            field=field,
            value=value_text,
            not_in_catalog=field == "model" and _is_model_outside_local_catalog(workspace, value_text),
        )
    rollback_note = _rollback_model_config(config_path, previous_bytes, written_bytes) or ""
    return ModelSwitchDoneEvent(ok=False, stage="reload", field=field, error=receipt.error + rollback_note)


def reload_workspace(client: SessionTransport, *, revision: str, session_id: str) -> ModelSwitchDoneEvent:
    """Run the shared workspace activation, returning a receipt independent of session navigation."""
    try:
        result = client.invoke_command(session_id, "reload", {}, expected_revision=revision)
    except Exception as exc:
        return ModelSwitchDoneEvent(ok=False, stage="reload", error=str(exc))
    if result.status != "ok":
        return ModelSwitchDoneEvent(ok=False, stage="reload", error=f"{result.status}: {result.error}")
    data = result.data if isinstance(result.data, Mapping) else {}
    return ModelSwitchDoneEvent(ok=True, revision=str(data.get("to_revision_id", "")) or revision)


def _fetch_input_view(
    client: SessionTransport,
    *,
    session_id: str,
    owner: str,
    name: str,
    revision: str,
    arguments: Mapping[str, object],
) -> tuple[PluginViewDescriptor | None, str | None, int | None]:
    """Fetch a command or live view input snapshot under an expected revision."""
    try:
        snapshot = client.command_input(session_id, name, revision, arguments=dict(arguments))
        if snapshot.revision_id != revision:
            raise ValueError("command input revision changed; refresh the catalog")
        presentation = snapshot.presentation
        view = PluginViewDescriptor(owner=owner, name=name, title=presentation.title, view_type=presentation.view_type, data=presentation.data)
        return view, None, presentation.refresh_after_ms
    except Exception as exc:
        return None, str(exc), None


def command_input(
    client: SessionTransport,
    *,
    owner: str,
    name: str,
    revision: str,
    arguments: Mapping[str, object],
    token: AbortToken,
    session_id: str,
    generation: int,
) -> CommandInputReadyEvent:
    view, error, refresh_after_ms = _fetch_input_view(
        client,
        session_id=session_id,
        owner=owner,
        name=name,
        revision=revision,
        arguments=arguments,
    )
    return CommandInputReadyEvent(
        token=token,
        revision_id=revision,
        view=view,
        error=error,
        refresh_after_ms=refresh_after_ms,
        action=name,
        arguments=arguments,
        session_id=session_id,
        generation=generation,
    )


def live_input(
    client: SessionTransport,
    *,
    action: str,
    revision: str,
    arguments: Mapping[str, object],
    token: AbortToken,
    session_id: str,
    generation: int,
) -> LiveInputReadyEvent:
    view, error, refresh_after_ms = _fetch_input_view(
        client,
        session_id=session_id,
        owner="live",
        name=action,
        revision=revision,
        arguments=arguments,
    )
    return LiveInputReadyEvent(
        token=token,
        revision_id=revision,
        action=action,
        arguments=arguments,
        view=view,
        error=error,
        refresh_after_ms=refresh_after_ms,
        session_id=session_id,
        generation=generation,
    )


def save_tui_theme(
    config_dir: Path,
    *,
    theme: str,
    session_id: str,
    generation: int,
) -> ThemeSavedEvent:
    """Persist ``tui.theme`` in local ``voidcode.toml`` off the UI thread."""
    try:
        update_tui_section(config_dir, "theme", theme)
    except Exception as exc:
        return ThemeSavedEvent(theme=theme, ok=False, error=str(exc), session_id=session_id, generation=generation)
    return ThemeSavedEvent(theme=theme, ok=True, session_id=session_id, generation=generation)
