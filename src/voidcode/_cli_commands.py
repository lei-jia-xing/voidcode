"""CLI subcommand execution, streaming runner, and rescue read-only inspection."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ._cli_render import (
    CliOutputMode,
    OutputPreference,
    _shell_command,
    emit_json,
    format_bytes,
    render_auth_check_human,
    render_auth_mutation_human,
    render_auth_status_human,
    render_doctor_human,
    render_error_human,
    render_recovery_hints,
    render_rewind_restore_preview_human,
    render_rpc_human,
    render_run_progress_event,
    render_run_result_human,
    render_session_list_human,
    render_session_mutation_human,
    render_session_search_human,
    render_session_show_human,
    render_session_trace_human,
    render_session_usage_human,
    render_state_compact_human,
    render_state_gc_human,
    render_state_usage_human,
    should_colorize,
)
from .sdk.json_values import json_wire_object

if TYPE_CHECKING:
    from .auth_store import AuthStore
    from .capabilities.providers.native.credentials import Credential
    from .config import Config
    from .core.engine import Core, CoreResult
    from .core.storage.store import StoredEvent
    from .sdk.provider import ImageAttachment


def _emit_payload(
    payload: Mapping[str, object],
    *,
    mode: CliOutputMode,
    render_text: Callable[[Mapping[str, object], bool], str],
) -> None:
    if mode == "json":
        emit_json(payload)
        return
    print(render_text(payload, should_colorize(sys.stdout, mode=mode)))


def _resolve_command_name(core: Core, name: str) -> str:
    """Resolve a public slash path to its ID unless the input is already an ID."""
    from .sdk.command_help import public_command_parts

    descriptors = core.command_catalog().commands
    if any(descriptor.name == name for descriptor in descriptors):
        return name
    requested = tuple(name.split())
    if not requested:
        return name
    matches = sorted({descriptor.name for descriptor in descriptors if public_command_parts(descriptor) == requested})
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ValueError(f"Ambiguous command path: {name} ({', '.join(matches)})")
    return name


def _inspection_directory(workspace: Path, directory: Path) -> Path:
    from .core.storage import DATABASE_FILENAME

    directory = directory.resolve()
    if not workspace.is_dir() and (workspace.exists() or not (directory / DATABASE_FILENAME).is_file()):
        raise ValueError(f"workspace is not a directory and no retained history is available at {workspace}")
    if directory.is_relative_to(workspace):
        raise ValueError("state directory must be outside the workspace writable by file tools")
    return directory


def _resolve_session_ref(
    workspace: Path,
    directory: Path,
    ref: str,
    *,
    include_archived: bool = True,
) -> str:
    """Resolve ``latest`` or an unambiguous session-ID prefix within ``workspace``."""
    from .core.storage import DATABASE_FILENAME
    from .core.storage.session_queries import inspect_session_reference

    database = _inspection_directory(workspace, directory) / DATABASE_FILENAME
    return inspect_session_reference(database, str(workspace), ref, include_archived=include_archived)


def _show(
    workspace: Path,
    directory: Path,
    session_id: str,
    *,
    events: bool,
    mode: CliOutputMode = "json",
) -> int:
    from .core.storage import DATABASE_FILENAME, inspect_database
    from .core.storage.event_stream import read_session_snapshot
    from .projections.session import session_details

    target_id = _resolve_session_ref(workspace, directory, session_id, include_archived=True)
    database = _inspection_directory(workspace, directory) / DATABASE_FILENAME
    if not database.is_file():
        raise FileNotFoundError("database does not exist")
    with inspect_database(database) as connection:
        snapshot = read_session_snapshot(connection, target_id, workspace=str(workspace), events=events)
    payload = session_details(snapshot)
    _emit_payload(payload, mode=mode, render_text=lambda p, c: render_session_show_human(p, color=c))
    return 0


def _session_export(
    workspace: Path,
    directory: Path,
    session_id: str,
    *,
    fmt: Literal["md", "markdown", "jsonl"] | None,
    out_path: Path | None,
    mode: CliOutputMode = "json",
    preference: OutputPreference = "auto",
) -> int:
    from .core.storage import DATABASE_FILENAME, inspect_database
    from .core.storage.event_stream import read_session_snapshot
    from .core.transcript import transcript_entry
    from .tui.output_reuse import export_transcript_jsonl, export_transcript_markdown, write_transcript_export

    target_id = _resolve_session_ref(workspace, directory, session_id, include_archived=True)
    database = _inspection_directory(workspace, directory) / DATABASE_FILENAME
    if not database.is_file():
        raise FileNotFoundError("database does not exist")
    with inspect_database(database) as connection:
        snapshot = read_session_snapshot(connection, target_id, workspace=str(workspace), events=True)

    resolved_fmt: Literal["markdown", "jsonl"]
    if fmt is None:
        resolved_fmt = "jsonl" if out_path is not None and out_path.suffix.casefold() == ".jsonl" else "markdown"
    elif fmt in ("md", "markdown"):
        resolved_fmt = "markdown"
    else:
        resolved_fmt = "jsonl"

    entries = tuple(entry for ev in (snapshot.events or ()) if (entry := transcript_entry(ev)) is not None)
    rendered = export_transcript_jsonl(entries) if resolved_fmt == "jsonl" else export_transcript_markdown(target_id, entries)

    if out_path is None:
        wrap_json = preference == "json" or (fmt is None and mode == "json")
        if wrap_json:
            emit_json({"status": "ok", "session_id": target_id, "format": resolved_fmt, "content": rendered})
        else:
            sys.stdout.write(rendered)
            sys.stdout.flush()
        return 0

    dest, written = write_transcript_export(
        rendered,
        session_id=target_id,
        fmt=resolved_fmt,
        base_dir=Path.cwd(),
        target_path=str(out_path),
    )
    payload = {"status": "ok", "session_id": target_id, "format": resolved_fmt, "path": str(dest), "bytes": written}
    if mode == "json":
        emit_json(payload)
    else:
        print(f"Exported session {target_id[:12]} ({resolved_fmt}) -> {dest} ({format_bytes(written)})")
    return 0


def _list_sessions(
    workspace: Path,
    directory: Path,
    *,
    limit: int,
    include_archived: bool,
    mode: CliOutputMode = "json",
) -> int:
    from .core.storage import DATABASE_FILENAME
    from .core.storage.session_queries import inspect_session_list

    directory = _inspection_directory(workspace, directory)
    entries = inspect_session_list(directory / DATABASE_FILENAME, str(workspace), limit=limit, include_archived=include_archived)
    payload: dict[str, object] = {"sessions": [row.as_payload() for row in entries]}
    _emit_payload(payload, mode=mode, render_text=lambda p, c: render_session_list_human(p, color=c))
    return 0


def _search_sessions(
    workspace: Path,
    directory: Path,
    query: str,
    *,
    limit: int,
    include_archived: bool,
    mode: CliOutputMode = "json",
) -> int:
    from .core.storage import DATABASE_FILENAME
    from .core.storage.session_queries import inspect_session_search

    directory = _inspection_directory(workspace, directory)
    hits = inspect_session_search(directory / DATABASE_FILENAME, str(workspace), query, limit=limit, include_archived=include_archived)
    payload: dict[str, object] = {"query": query, "hits": [hit.as_payload() for hit in hits]}
    _emit_payload(payload, mode=mode, render_text=lambda p, c: render_session_search_human(p, color=c))
    return 0


def _list_state(directory: Path | None, *, mode: CliOutputMode) -> int:
    from ._paths import state_root
    from .maintenance.state_inventory import inspect_inventory

    entries, errors = inspect_inventory(state_root(), explicit=directory)
    if mode == "json":
        emit_json({"workspaces": [asdict(entry) for entry in entries], "errors": errors})
    else:
        for entry in entries:
            label = "present" if entry.present else "missing"
            print(f"{entry.workspace!r} ({label})  {entry.state_dir!r}")
            if not entry.present:
                command = _shell_command(
                    ("voidcode", "--workspace", entry.workspace, "--state-dir", entry.state_dir, "session", "list", "--include-archived")
                )
                print(f"  List retained sessions: {command}")
        if not entries and not errors:
            print("No recorded workspaces.")
        if any(not entry.present for entry in entries):
            print("To export a listed session, replace 'list --include-archived' with 'export SESSION_ID --format md', using the exact session ID.")
        for error in errors:
            print(f"Could not inspect state: {error!r}", file=sys.stderr)
    return int(bool(errors))


def _state_usage(
    workspace: Path,
    directory: Path,
    *,
    artifact_references: bool,
    mode: CliOutputMode = "json",
) -> int:
    from .maintenance.state_usage import inspect_state_usage

    directory = _inspection_directory(workspace, directory)
    report = inspect_state_usage(directory, include_artifact_mentions=artifact_references)
    payload = {**asdict(report), "state_dir": str(directory)}
    _emit_payload(payload, mode=mode, render_text=lambda p, c: render_state_usage_human(p, color=c))
    return 0


def _prune_plan(
    workspace: Path,
    directory: Path,
    session_id: str,
    *,
    mode: CliOutputMode = "json",
) -> int:
    from .core.storage import DATABASE_FILENAME
    from .maintenance import inspect_prune_plan
    from .sdk._client_common import validated_session_id

    target_id = _resolve_session_ref(workspace, directory, session_id, include_archived=True)
    database = _inspection_directory(workspace, directory) / DATABASE_FILENAME
    plan = inspect_prune_plan(database, workspace=str(workspace), session_id=validated_session_id(target_id))
    payload = asdict(plan)
    _emit_payload(payload, mode=mode, render_text=lambda p, c: render_session_mutation_human("prune_plan", p, color=c))
    return 0


def _prune_branch(
    workspace: Path,
    directory: Path,
    session_id: str,
    *,
    mode: CliOutputMode = "json",
) -> int:
    from .maintenance import PruneBlocked, prune_state_branch
    from .sdk._client_common import validated_session_id

    target_id = _resolve_session_ref(workspace, directory, session_id, include_archived=True)
    state_dir = _inspection_directory(workspace, directory)
    try:
        receipt = prune_state_branch(state_dir, workspace=str(workspace), session_id=validated_session_id(target_id))
    except PruneBlocked as exc:
        if mode == "json":
            emit_json({"status": "failed", "error": str(exc), "plan": asdict(exc.plan)})
        else:
            color = should_colorize(sys.stderr, mode=mode)
            print(render_error_human(str(exc), color=color), file=sys.stderr)
            print(render_session_mutation_human("prune_plan", asdict(exc.plan), color=color), file=sys.stderr)
        return 1
    payload = asdict(receipt)
    _emit_payload(payload, mode=mode, render_text=lambda p, c: render_session_mutation_human("prune", p, color=c))
    return 0


def _state_compact(workspace: Path, directory: Path, *, mode: CliOutputMode = "json") -> int:
    from .maintenance import compact_state_database

    report = compact_state_database(_inspection_directory(workspace, directory))
    payload = asdict(report)
    _emit_payload(payload, mode=mode, render_text=lambda p, c: render_state_compact_human(p, color=c))
    return 0


def _state_gc(
    workspace: Path,
    directory: Path,
    *,
    spool_age_days: int | None,
    apply: bool,
    mode: CliOutputMode = "json",
) -> int:
    from .maintenance import collect_state_garbage

    plan = collect_state_garbage(_inspection_directory(workspace, directory), spool_age_days=spool_age_days, apply=apply)
    payload = plan.as_payload()
    _emit_payload(payload, mode=mode, render_text=lambda p, c: render_state_gc_human(p, color=c))
    return 0


def _change_session_archive(
    workspace: Path,
    directory: Path,
    session_id: str,
    *,
    archived: bool,
    mode: CliOutputMode = "json",
) -> int:
    from .core.state_lock import state_directory_lease
    from .core.storage.store import DATABASE_FILENAME, SqliteStore
    from .core.workspace_lock import workspace_lease
    from .sdk._client_common import validated_session_id

    target_id = _resolve_session_ref(workspace, directory, session_id, include_archived=True)
    validated_session_id(target_id)
    database = _inspection_directory(workspace, directory) / DATABASE_FILENAME
    if not database.is_file():
        raise FileNotFoundError("database does not exist")
    with state_directory_lease(database.parent), workspace_lease(workspace), SqliteStore(database, create=False) as store:
        record = store.set_session_archived(target_id, workspace=str(workspace), archived=archived)
        payload = store.session_row(record.session_id).as_payload()
    action = "archive" if archived else "unarchive"
    _emit_payload(payload, mode=mode, render_text=lambda p, c: render_session_mutation_human(action, p, color=c))
    return 0


def _resolve_run_prompt(raw: str | None) -> str:
    if raw is not None and raw != "-":
        if sys.stdin is None or sys.stdin.isatty() or not sys.stdin.readable():
            return raw
        context = sys.stdin.read()
        return f"{raw}\n\n{context}" if context else raw

    if raw is None and sys.stdin.isatty():
        raise ValueError("PROMPT is required (pass a prompt argument, '-' or pipe UTF-8 text to stdin)")
    text = sys.stdin.read()
    if not text.strip():
        source = "omitted" if raw is None else "'-'"
        raise ValueError(f"stdin prompt must not be empty when PROMPT is {source}")
    return text


def _load_cli_images(image_paths: Sequence[str]) -> tuple[ImageAttachment, ...]:
    """Validate and load repeated CLI ``--image`` files via TUI attachment rules."""
    if not image_paths:
        return ()
    from .tui.attachments import PendingAttachments, load_image_file

    pending = PendingAttachments()
    for raw_path in image_paths:
        pending.add(load_image_file(raw_path))
    return tuple(item.attachment for item in pending.take())


def _load_cli_output_schema(raw_path: str) -> dict[str, object]:
    """Read the explicit local schema file before core/session admission."""
    from .sdk.result_schema import TERMINAL_SCHEMA_MAX_BYTES, canonical_terminal_schema, parse_structured_json_object
    from .sdk.services.model_query import StructuredQueryParseError

    path = Path(raw_path)
    if not path.is_file():
        raise ValueError(f"output schema file is missing or not a regular file: {path}")
    with path.open("rb") as source:
        raw = source.read(TERMINAL_SCHEMA_MAX_BYTES + 1)
    if len(raw) > TERMINAL_SCHEMA_MAX_BYTES:
        raise ValueError("output schema file exceeds the 64 KiB limit")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("output schema file must be UTF-8 JSON") from exc
    parsed = parse_structured_json_object(text, source="output schema")
    if isinstance(parsed, StructuredQueryParseError):
        raise ValueError(parsed.message)
    return canonical_terminal_schema(parsed)


def _call_core_run(
    core: Core,
    prompt: str,
    *,
    session_id: str | None,
    max_steps: int | None,
    root_action_budget: int | None,
    images: tuple[ImageAttachment, ...],
    interaction: Literal["interactive", "unattended"] | None,
    output_schema: Mapping[str, object] | None = None,
) -> CoreResult:
    return core.run(
        prompt,
        session_id=session_id,
        max_steps=max_steps,
        root_action_budget=root_action_budget,
        images=images,
        interaction=interaction,
        output_schema=output_schema,
    )


def _execute_run_streaming(
    core: Core,
    prompt: str,
    *,
    session_id: str | None,
    max_steps: int | None,
    root_action_budget: int | None,
    images: tuple[ImageAttachment, ...],
    interaction: Literal["interactive", "unattended"] | None,
    on_event: Callable[[str, StoredEvent], None],
    output_schema: Mapping[str, object] | None = None,
) -> CoreResult:
    """Shared worker + commit-wait event tailer for JSONL and live stderr progress."""
    from .core.storage.store import UnknownSession
    from .sdk._client_run_models import _validated_root_action_budget, _validated_steps

    _validated_steps(max_steps)
    _validated_root_action_budget(root_action_budget)
    if output_schema is not None:
        from .sdk.result_schema import canonical_terminal_schema

        output_schema = canonical_terminal_schema(output_schema)
    if session_id is None:
        target_session_id = core.create_session().session_id
        cursor = 0
    else:
        target_session_id = session_id
        try:
            cursor = core.session(target_session_id).last_event_sequence
        except KeyError, UnknownSession:
            # Core.run admits a fresh named session; absence before its first commit is expected.
            cursor = 0
    return _execute_streaming_operation(
        core,
        session_id=target_session_id,
        cursor=cursor,
        operation=lambda: _call_core_run(
            core,
            prompt,
            session_id=target_session_id,
            max_steps=max_steps,
            root_action_budget=root_action_budget,
            images=images,
            interaction=interaction,
            output_schema=output_schema,
        ),
        on_event=on_event,
    )


def _execute_streaming_operation(
    core: Core,
    *,
    session_id: str,
    cursor: int,
    operation: Callable[[], CoreResult],
    on_event: Callable[[str, StoredEvent], None],
) -> CoreResult:
    """Tail only newly committed session events during a foreground operation."""
    from .core.storage.store import UnknownSession

    result_box: list[CoreResult] = []
    error_box: list[BaseException] = []
    done = threading.Event()

    def _worker() -> None:
        try:
            result_box.append(core.await_foreground_composition(operation()))
        except BaseException as exc:
            error_box.append(exc)
        finally:
            done.set()
            core.notify_commit()

    def _flush_events() -> None:
        nonlocal cursor
        while True:
            try:
                batch = core.events_after(session_id, after_sequence=cursor, limit=100)
            except KeyError, UnknownSession:
                return
            if not batch:
                return
            for event in batch:
                on_event(session_id, event)
                cursor = event.sequence
            if len(batch) < 100:
                return

    worker = threading.Thread(target=_worker, name="voidcode-cli-run", daemon=True)
    worker.start()
    try:
        while not done.is_set():
            generation = core.commit_generation
            _flush_events()
            if done.is_set():
                break
            core.wait_for_commit(generation, 0.5)
    finally:
        worker.join()
    _flush_events()
    if error_box:
        raise error_box[0]
    return result_box[0]


def _run_cli_payload(result: CoreResult, *, ephemeral: bool) -> dict[str, object]:
    payload = result.as_payload()
    if ephemeral:
        payload["state_retained"] = False
    return payload


def _run_stream_jsonl(
    core: Core,
    prompt: str,
    *,
    session_id: str | None,
    max_steps: int | None,
    root_action_budget: int | None,
    interaction: Literal["interactive", "unattended"] | None,
    images: tuple[ImageAttachment, ...] = (),
    output_schema: Mapping[str, object] | None = None,
) -> CoreResult:
    """Execute one ``core.run`` while streaming committed session events as flushed JSON lines."""
    return _execute_run_streaming(
        core,
        prompt,
        session_id=session_id,
        max_steps=max_steps,
        root_action_budget=root_action_budget,
        images=images,
        interaction=interaction,
        output_schema=output_schema,
        on_event=_emit_stream_event,
    )


def _emit_stream_event(session_id: str, event: StoredEvent) -> None:
    from .transport.projection import event_payload

    emit_json(event_payload(session_id, event), flush=True)


def _auth_store() -> AuthStore:
    from .auth_store import AuthStore, auth_path

    return AuthStore(auth_path())


def _auth_provider_id(provider: str) -> str:
    from .capabilities.providers.native.credentials import canonical_provider_id

    return canonical_provider_id(provider)


def _auth_explicit_config(workspace: Path, provider: str) -> str | None:
    """Why a stored login would be ignored for this provider, or ``None``.

    An explicit ``api_key`` (including ``false``) or nested ``auth`` block in
    ``voidcode.toml`` is authoritative over the store at admission, so storing
    a key behind one would silently do nothing.
    """
    from .config import ProviderEntry, load_config

    entry: ProviderEntry | None = load_config(workspace, allow_missing=True).providers.get(provider)
    if entry is None:
        return None
    if "api_key" in entry.model_fields_set:
        return f"provider {provider!r} sets api_key explicitly in voidcode.toml, which wins over a stored login"
    if "auth" in entry.extra:
        return f"provider {provider!r} sets an explicit auth block in voidcode.toml, which wins over a stored login"
    return None


class _CliAuthInteraction:
    """Terminal interaction for OAuth flows: prompts to stderr, JSON stays on stdout."""

    def __init__(self, *, browser: bool) -> None:
        self._browser = browser

    def _read_line(self, prompt: str) -> str:
        sys.stderr.write(prompt)
        sys.stderr.flush()
        line = sys.stdin.readline()
        if line == "":
            raise EOFError("Login cancelled (end of input)")
        return line.rstrip("\r\n")

    def prompt_text(self, message: str, *, placeholder: str = "") -> str:
        suffix = f" ({placeholder})" if placeholder else ""
        return self._read_line(f"{message}{suffix}: ")

    def prompt_manual_code(self, message: str, *, placeholder: str = "") -> str:
        suffix = f" ({placeholder})" if placeholder else ""
        return self._read_line(f"{message}{suffix}: ")

    def prompt_select(self, message: str, options: tuple[tuple[str, str], ...]) -> str:
        if not self._browser:
            for preferred in ("device_code", "copy_code"):
                for option_id, _label in options:
                    if option_id == preferred:
                        return option_id
        sys.stderr.write(f"{message}\n")
        for index, (_option_id, label) in enumerate(options, start=1):
            sys.stderr.write(f"  {index}. {label}\n")
        while True:
            entered = self._read_line(f"Select 1-{len(options)}: ").strip()
            if entered.isdigit() and 1 <= int(entered) <= len(options):
                return options[int(entered) - 1][0]
            sys.stderr.write(f"Enter a number from 1 to {len(options)}.\n")

    def notify_auth_url(self, url: str, *, instructions: str | None = None) -> None:
        sys.stderr.write(f"Open this URL to sign in:\n  {url}\n")
        if instructions:
            sys.stderr.write(f"{instructions}\n")
        sys.stderr.flush()
        if self._browser:
            _open_browser(url)

    def notify_device_code(self, *, user_code: str, verification_uri: str) -> None:
        sys.stderr.write(f"Open {verification_uri} and enter code: {user_code}\n")
        sys.stderr.write("Waiting for authentication...\n")
        sys.stderr.flush()
        if self._browser:
            _open_browser(verification_uri)

    def notify_progress(self, message: str) -> None:
        sys.stderr.write(f"{message}\n")
        sys.stderr.flush()


def _open_browser(url: str) -> None:
    import webbrowser

    try:
        webbrowser.open(url)
    except (OSError, webbrowser.Error) as exc:
        print(f"Could not open browser automatically ({exc}); open {url} manually.", file=sys.stderr)


def _auth_login(
    workspace: Path,
    provider: str,
    *,
    use_api_key: bool = False,
    browser: bool = True,
    mode: CliOutputMode = "json",
) -> int:
    """Store one provider credential: account sign-in where offered, else an API key. Never prints the key."""
    from .capabilities.providers.native.credentials import ApiKeyCredential
    from .capabilities.providers.native.oauth_flows import get_flow
    from .capabilities.providers.registry import PROVIDER_TABLE_BY_ID

    canonical = _auth_provider_id(provider)
    ignored = _auth_explicit_config(workspace, canonical)
    if ignored is not None:
        raise ValueError(f"{ignored}; edit voidcode.toml instead of `voidcode auth login {canonical}`")
    flow = None if use_api_key else get_flow(canonical)
    store = _auth_store()
    if flow is not None:
        import uuid

        from .capabilities.providers.native.oauth_common import LoginOptions

        device_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"voidcode-auth:{store.path.parent.resolve()}"))
        try:
            credential = flow.login(_CliAuthInteraction(browser=browser), LoginOptions(device_id=device_id))
        except (KeyboardInterrupt, EOFError) as exc:
            raise ValueError("Login cancelled") from exc
        store.put(canonical, credential)
        payload: dict[str, object] = {
            "status": "ok",
            "provider": canonical,
            "method": "oauth",
            "credential_type": "oauth",
            "expires": credential.expires,
            "auth_path": str(store.path),
            "note": "stored in the private auth store; run /reload in a VoidCode session to adopt it",
        }
        _emit_payload(payload, mode=mode, render_text=lambda p, c: render_auth_mutation_human(p, color=c))
        return 0
    row = PROVIDER_TABLE_BY_ID.get(canonical)
    label = row.label if row is not None else canonical
    entered = getpass.getpass(f"Enter {label} API key for '{canonical}': ")
    key = entered.strip()
    if not key:
        raise ValueError("API key must not be empty")
    store.put(canonical, ApiKeyCredential(key=key))
    payload = {
        "status": "ok",
        "provider": canonical,
        "method": "api_key",
        "auth_path": str(store.path),
        "note": "stored in the private auth store; run /reload in a VoidCode session to adopt it",
    }
    _emit_payload(payload, mode=mode, render_text=lambda p, c: render_auth_mutation_human(p, color=c))
    return 0


def _auth_logout(provider: str, *, mode: CliOutputMode = "json") -> int:
    """Remove one stored credential; idempotent like pi's ``auth logout``."""
    canonical = _auth_provider_id(provider)
    store = _auth_store()
    removed = store.delete(canonical)
    payload: dict[str, object] = {"status": "ok", "provider": canonical, "removed": removed}
    _emit_payload(payload, mode=mode, render_text=lambda p, c: render_auth_mutation_human(p, color=c))
    return 0


def _inspect_provider_credential(
    workspace: Path,
    provider: str,
    *,
    config: Config | None = None,
    stored_credentials: Mapping[str, Credential] | None = None,
    allow_non_store_id: bool = False,
) -> tuple[int, dict[str, object]]:
    """Inspect a frozen snapshot for offline reports. Only auth check can refresh a login."""
    from .capabilities.providers.native.credentials import (
        AuthStoreError,
        OAuthCredential,
        canonical_provider_id,
        credential_type,
    )
    from .capabilities.providers.native.oauth_common import OAuthLoginError
    from .capabilities.providers.native.oauth_flows import oauth_expired
    from .config import load_config, provider_env_vars

    raw_id = provider.strip().lower()
    try:
        canonical = canonical_provider_id(provider)
        store_supported = True
    except AuthStoreError as exc:
        if not allow_non_store_id:
            return 2, {"status": "invalid", "provider": raw_id, "type": None, "source": None, "error": str(exc)}
        canonical = raw_id
        store_supported = False

    # Resolve explicit workspace credentials before consulting or refreshing a
    # stored login. Match live admission: an explicit key (including false)
    # and nested auth prevent store/environment fallback.
    loaded_cfg = load_config(workspace, allow_missing=True) if config is None else config
    entry = loaded_cfg.providers.get(canonical)
    if entry is not None:
        explicit_key = "api_key" in entry.model_fields_set
        if explicit_key and entry.api_key:
            return 0, {"status": "ready", "provider": canonical, "type": "api_key", "source": "voidcode.toml"}
        if "auth" in entry.extra:
            auth = entry.extra.get("auth")
            kind = "oauth" if isinstance(auth, Mapping) and auth.get("method") == "oauth" else "api_key"
            return 0, {"status": "ready", "provider": canonical, "type": kind, "source": "voidcode.toml"}
        if explicit_key:
            return 1, {
                "status": "not_ready",
                "provider": canonical,
                "type": None,
                "source": "voidcode.toml (api_key=false)",
                "error": "API key explicitly disabled; stored and environment credentials are ignored",
            }

    stored = None
    if store_supported and stored_credentials is not None:
        stored = stored_credentials.get(canonical)
    elif store_supported:
        active_store = _auth_store()
        try:
            stored = active_store.read(canonical)
            if isinstance(stored, OAuthCredential) and oauth_expired(stored):
                from .capabilities.providers.native.oauth_flows import refresh_credential

                refreshed = refresh_credential(active_store, canonical)
                stored = refreshed if refreshed is not None else stored
        except AuthStoreError as exc:
            return 2, {"status": "invalid", "provider": canonical, "type": None, "source": None, "error": str(exc)}
        except OAuthLoginError as exc:
            return 2, {"status": "invalid", "provider": canonical, "type": "oauth", "source": "stored credential", "error": str(exc)}
    if stored is not None:
        payload: dict[str, object] = {
            "status": "ready",
            "provider": canonical,
            "type": credential_type(stored),
            "source": "stored credential",
        }
        if isinstance(stored, OAuthCredential):
            payload["expires"] = stored.expires
        return 0, payload

    variables = provider_env_vars(canonical) + (f"{canonical.upper().replace('-', '_')}_API_KEY",)
    for variable in variables:
        value = os.environ.get(variable)
        if value is not None and value.strip():
            return 0, {"status": "ready", "provider": canonical, "type": "api_key", "source": variable}

    from .capabilities.providers.registry import PROVIDER_TABLE_BY_ID

    if canonical not in PROVIDER_TABLE_BY_ID and canonical not in loaded_cfg.providers:
        return 1, {
            "status": "unknown_provider",
            "provider": canonical,
            "type": None,
            "source": None,
            "error": f"unknown provider {canonical!r}: not in built-in provider table or voidcode.toml",
        }
    return 1, {"status": "not_ready", "provider": canonical, "type": None, "source": None}


def _auth_check(workspace: Path, provider: str, *, mode: CliOutputMode = "json") -> int:
    """Resolve readiness without opening a core: 0 ready, 1 not ready, 2 invalid store."""
    code, payload = _inspect_provider_credential(workspace, provider)
    _emit_payload(payload, mode=mode, render_text=lambda p, c: render_auth_check_human(p, color=c))
    return code


def _auth_status(workspace: Path, *, mode: CliOutputMode = "json") -> int:
    """Summarize all configured, stored, and shipped providers cleanly without secrets."""
    from .capabilities.providers.registry import PROVIDER_TABLE, PROVIDER_TABLE_BY_ID
    from .config import load_config

    cfg = load_config(workspace, allow_missing=True)
    store = _auth_store()
    stored_credentials = store.read_snapshot()
    stored_ids = tuple(sorted(stored_credentials))
    configured_ids = tuple(cfg.providers)
    model_provider = (cfg.model.model.partition("/")[0],) if cfg.model.model and "/" in cfg.model.model else ()

    ordered_ids: list[str] = []
    seen: set[str] = set()
    for candidate in (*model_provider, *configured_ids, *stored_ids, *(row.id for row in PROVIDER_TABLE)):
        if candidate not in seen:
            seen.add(candidate)
            ordered_ids.append(candidate)

    entries: list[dict[str, object]] = []
    for pid in ordered_ids:
        code, info = _inspect_provider_credential(
            workspace,
            pid,
            config=cfg,
            stored_credentials=stored_credentials,
            allow_non_store_id=True,
        )
        row = PROVIDER_TABLE_BY_ID.get(pid)
        is_relevant = code != 1 or pid in configured_ids or pid in stored_ids or pid in model_provider
        if not is_relevant:
            continue
        entries.append(
            {
                **info,
                "label": row.label if row is not None else pid,
                "exit_code": code,
            }
        )

    payload: dict[str, object] = {"auth_path": str(store.path), "providers": entries}
    _emit_payload(payload, mode=mode, render_text=lambda p, c: render_auth_status_human(p, color=c))
    return 0


def _doctor(workspace: Path, directory: Path, *, mode: CliOutputMode = "json", plugins: bool = False) -> int:
    from ._cli_doctor import inspect_doctor

    report = inspect_doctor(workspace, directory, plugins=plugins)
    _emit_payload(report, mode=mode, render_text=lambda p, c: render_doctor_human(p, color=c))
    return 1 if report.get("status") == "error" else 0


def _run_exit_code(result: CoreResult) -> int:
    if result.status == "failed":
        return 1
    if result.status == "interrupted":
        return 1 if result.stop_cause == "limit_reached" else 130
    if result.status == "waiting":
        return 2
    return 0


def _emit_waiting_notice(
    result: CoreResult,
    *,
    mode: CliOutputMode,
    quiet: bool,
    ephemeral: bool,
    recovery_prefix: Sequence[str] = ("voidcode",),
) -> None:
    """Describe recovery from a parked run, including temporary-state loss."""
    if ephemeral and (result.status == "waiting" or result.budget_exhaustion is not None):
        # Quiet suppresses routine progress, not an unusable continuation.
        print(
            "This run used --ephemeral; temporary state is deleted on exit and cannot be resumed. "
            "Use a persistent run (without --ephemeral) when approval, input or continuation is needed. "
            "Review any effects already performed before rerunning.",
            file=sys.stderr,
        )
        return
    if quiet or mode != "json":
        return
    hints = render_recovery_hints(result.as_payload(), recovery_prefix)
    for kind, hint in hints.items():
        print(f"Continue with: {hint}" if kind == "budget" else hint, file=sys.stderr)


def _latest_session_from_core(core: Core) -> str:
    return core.store.resolve_session_reference(str(core.workspace), "latest", include_archived=False)


def _dispatch(core: Core, args: argparse.Namespace) -> int | tuple[int, dict[str, object]]:
    mode: CliOutputMode = getattr(args, "_output_mode", "json")
    quiet: bool = bool(getattr(args, "_quiet", False))
    err_color = should_colorize(sys.stderr, mode=mode)
    recovery_prefix: Sequence[str] = getattr(args, "_recovery_prefix", ("voidcode",))

    if args.command == "run":
        prompt = args.prompt
        images: tuple[ImageAttachment, ...] = tuple(getattr(args, "images_loaded", ()))
        output_schema: Mapping[str, object] | None = getattr(args, "output_schema_loaded", None)
        target_session_id: str | None = args.session_id
        if getattr(args, "continue_latest", False):
            target_session_id = getattr(args, "resolved_continue_session_id", None) or _latest_session_from_core(core)

        is_ephemeral = bool(getattr(args, "ephemeral", False))
        t0 = time.perf_counter()
        if getattr(args, "stream_jsonl", False):
            result = _run_stream_jsonl(
                core,
                prompt,
                session_id=target_session_id,
                max_steps=args.max_steps,
                root_action_budget=args.root_action_budget,
                interaction=None,
                images=images,
                output_schema=output_schema,
            )
            _emit_waiting_notice(result, mode="json", quiet=quiet, ephemeral=is_ephemeral, recovery_prefix=recovery_prefix)
            return _run_exit_code(result), _run_cli_payload(result, ephemeral=is_ephemeral)

        if mode == "text" and not quiet and hasattr(core, "events_after") and hasattr(core, "commit_generation"):

            def _emit_progress(_sid: str, ev: StoredEvent) -> None:
                line = render_run_progress_event(str(ev.event_type), ev.payload, color=err_color)
                if line:
                    print(line, file=sys.stderr, flush=True)

            result = _execute_run_streaming(
                core,
                prompt,
                session_id=target_session_id,
                max_steps=args.max_steps,
                root_action_budget=args.root_action_budget,
                images=images,
                output_schema=output_schema,
                interaction=None,
                on_event=_emit_progress,
            )
        else:
            initial = _call_core_run(
                core,
                prompt,
                session_id=target_session_id,
                max_steps=args.max_steps,
                root_action_budget=args.root_action_budget,
                images=images,
                output_schema=output_schema,
                interaction=None,
            )
            result = core.await_foreground_composition(initial)

        elapsed_ms = max(0, int((time.perf_counter() - t0) * 1000))
        payload = _run_cli_payload(result, ephemeral=is_ephemeral)
        if mode == "json":
            emit_json(payload)
        else:
            usage_payload: Mapping[str, object] | None = None
            reports = getattr(core, "reports", None)
            if reports is not None and result.session_id:
                try:
                    usage_payload = reports.usage(result.session_id).as_payload()
                except Exception:
                    usage_payload = None
            stdout_text, footer_text = render_run_result_human(
                payload,
                usage=usage_payload,
                elapsed_ms=elapsed_ms,
                err_color=err_color,
                quiet=quiet,
                recovery_prefix=recovery_prefix,
            )
            if stdout_text:
                print(stdout_text)
            if footer_text:
                print(footer_text, file=sys.stderr)
        _emit_waiting_notice(result, mode=mode, quiet=quiet, ephemeral=is_ephemeral, recovery_prefix=recovery_prefix)
        return _run_exit_code(result)

    if args.command == "resume":
        t0 = time.perf_counter()
        if getattr(args, "stream_jsonl", False):
            cursor = core.session(args.session_id).last_event_sequence
            result = _execute_streaming_operation(
                core,
                session_id=args.session_id,
                cursor=cursor,
                operation=lambda: core.resume(args.session_id, args.resume_request.spec),
                on_event=_emit_stream_event,
            )
            _emit_waiting_notice(result, mode="json", quiet=quiet, ephemeral=False, recovery_prefix=recovery_prefix)
            return _run_exit_code(result), result.as_payload()
        result = core.await_foreground_composition(core.resume(args.session_id, args.resume_request.spec))
        elapsed_ms = max(0, int((time.perf_counter() - t0) * 1000))
        payload = result.as_payload()
        if mode == "json":
            emit_json(payload)
        else:
            stdout_text, footer_text = render_run_result_human(
                payload, elapsed_ms=elapsed_ms, err_color=err_color, quiet=quiet, recovery_prefix=recovery_prefix
            )
            if stdout_text:
                print(stdout_text)
            if footer_text:
                print(footer_text, file=sys.stderr)
        _emit_waiting_notice(result, mode=mode, quiet=quiet, ephemeral=False, recovery_prefix=recovery_prefix)
        return _run_exit_code(result)

    if args.command == "session":
        return _dispatch_session(core, args, mode=mode)
    if args.command == "rpc":
        return _dispatch_rpc(core, args, mode=mode)
    raise AssertionError(f"unhandled command: {args.command}")


def _dispatch_session(core: Core, args: argparse.Namespace, *, mode: CliOutputMode = "json") -> int:
    if args.session_command == "new":
        record = core.create_session(args.session_id)
        payload = core.session_row(record.session_id).as_payload()
        _emit_payload(payload, mode=mode, render_text=lambda p, c: render_session_mutation_human("new", p, color=c))
        return 0
    if args.session_command == "rewind":
        if args.points:
            points = core.rewind_points(args.session_id)
            payload: dict[str, object] = {"session_id": args.session_id, "points": [pt.as_payload() for pt in points]}
            _emit_payload(payload, mode=mode, render_text=lambda p, c: render_session_mutation_human("rewind_points", p, color=c))
            return 0
        if args.plan:
            plan = core.rewind_plan(
                args.session_id,
                before_sequence=args.before_sequence,
                through_sequence=args.through_sequence,
            )
            payload = plan.as_payload()
            _emit_payload(payload, mode=mode, render_text=lambda p, c: render_session_mutation_human("rewind_plan", p, color=c))
            return 0
        if args.include_conflicts and not args.restore_files:
            raise ValueError("--include-conflicts requires --restore-files")
        from ._rewind_restore import core_rewind_client, rewind_with_file_restore

        outcome = rewind_with_file_restore(
            core_rewind_client(core),
            session_id=args.session_id,
            before_sequence=args.before_sequence,
            through_sequence=args.through_sequence,
            new_session_id=args.new_session_id,
            carry_summary=bool(getattr(args, "carry_summary", False)),
            restore_files=args.restore_files,
            include_conflicts=args.include_conflicts,
            # --restore-files is the consent; still surface what is about to happen.
            on_confirmation_preview=lambda confirmation: (
                emit_json(confirmation.as_payload(), stream=sys.stderr)
                if mode == "json"
                else print(
                    render_rewind_restore_preview_human(
                        confirmation.as_payload(),
                        color=should_colorize(sys.stderr, mode=mode),
                    ),
                    file=sys.stderr,
                )
            ),
        )
        payload = outcome.receipt.as_payload()
        if outcome.restore_error is not None:
            payload["file_restore"] = {"status": "error", "error": outcome.restore_error}
        elif outcome.restore_result is not None:
            restore_res = outcome.restore_result
            payload["file_restore"] = (
                json_wire_object(restore_res.data) if restore_res.data is not None else {"status": restore_res.status, "error": restore_res.error}
            )
        _emit_payload(payload, mode=mode, render_text=lambda p, c: render_session_mutation_human("rewind", p, color=c))
        return 0
    if args.session_command == "usage":
        report = core.reports.usage(args.session_id, since_sequence=args.since_sequence, until_sequence=args.until_sequence)
        payload = report.as_payload()
        _emit_payload(payload, mode=mode, render_text=lambda p, c: render_session_usage_human(p, color=c))
        return 0
    if args.session_command == "trace":
        report = core.reports.trace(
            args.session_id,
            since_sequence=args.since_sequence,
            until_sequence=args.until_sequence,
            include_children=not args.no_children,
        )
        payload = report.as_payload()
        _emit_payload(payload, mode=mode, render_text=lambda p, c: render_session_trace_human(p, color=c))
        return 0
    raise AssertionError(f"unhandled session command: {args.session_command}")


def _emit_rpc(rpc_command: str, payload: object, *, mode: CliOutputMode, color: bool, recovery_prefix: Sequence[str] = ("voidcode",)) -> None:
    if mode == "json":
        emit_json(payload)
        return
    print(render_rpc_human(rpc_command, payload, color=color, recovery_prefix=recovery_prefix))


def _dispatch_rpc(core: Core, args: argparse.Namespace, *, mode: CliOutputMode = "json") -> int:
    color = should_colorize(sys.stdout, mode=mode)
    recovery_prefix: Sequence[str] = getattr(args, "_recovery_prefix", ("voidcode",))
    if args.rpc_command == "answer-ask":
        result = core.await_foreground_composition(
            core.answer_ask(
                args.session_id,
                args.request_id,
                args.parsed_values,
                expected_revision=args.expected_revision,
            )
        )
        _emit_rpc("answer-ask", result.as_payload(), mode=mode, color=color, recovery_prefix=recovery_prefix)
        _emit_waiting_notice(result, mode=mode, quiet=bool(getattr(args, "_quiet", False)), ephemeral=False, recovery_prefix=recovery_prefix)
        return _run_exit_code(result)
    if args.rpc_command == "cancel-ask":
        result = core.await_foreground_composition(
            core.cancel_ask(
                args.session_id,
                args.request_id,
                expected_revision=args.expected_revision,
            )
        )
        _emit_rpc("cancel-ask", result.as_payload(), mode=mode, color=color, recovery_prefix=recovery_prefix)
        _emit_waiting_notice(result, mode=mode, quiet=bool(getattr(args, "_quiet", False)), ephemeral=False, recovery_prefix=recovery_prefix)
        return _run_exit_code(result)
    if args.rpc_command == "approval-policies":
        if args.revoke:
            revoked = core.revoke_approval_policy(args.session_id, args.revoke)
            _emit_rpc("approval-policies", {"revoked": revoked}, mode=mode, color=color)
            return 0 if revoked else 1
        policies = [p.as_payload() for p in core.list_approval_policies(args.session_id)]
        _emit_rpc("approval-policies", policies, mode=mode, color=color)
        return 0
    if args.rpc_command == "catalog":
        _emit_rpc("catalog", core.command_catalog().as_payload(), mode=mode, color=color)
        return 0
    if args.rpc_command in ("invoke", "confirm"):
        result = (
            core.invoke_command(
                args.session_id,
                _resolve_command_name(core, args.name),
                args.parsed_arguments,
                expected_revision=args.expected_revision,
            )
            if args.rpc_command == "invoke"
            else core.confirm_action(
                args.session_id,
                args.request_id,
                args.decision,
                expected_revision=args.expected_revision,
            )
        )
        _emit_rpc(args.rpc_command, result.as_payload(), mode=mode, color=color)
        return 0 if result.status == "ok" else 2 if result.status == "pending_confirmation" else 1
    if args.rpc_command == "views":
        _emit_rpc("views", core.plugin_views(args.session_id).as_payload(), mode=mode, color=color)
        return 0
    if args.rpc_command == "drain":
        results = core.drain_continuations(args.session_id, limit=args.limit)
        _emit_rpc("drain", {"continuations": [item.as_payload() for item in results]}, mode=mode, color=color)
        return 0
    raise AssertionError(f"unhandled rpc command: {args.rpc_command}")
