"""CLI subcommand execution, streaming runner, and rescue read-only inspection."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import threading
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from .sdk.json_values import json_wire_object

if TYPE_CHECKING:
    from .auth_store import AuthStore
    from .core.engine import Core, CoreResult
    from .sdk.commands import CommandResult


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


def _show(workspace: Path, directory: Path, session_id: str, *, events: bool) -> int:
    from .core.storage import DATABASE_FILENAME, open_read_only

    database = directory / DATABASE_FILENAME
    if not database.is_file():
        raise FileNotFoundError("database does not exist")
    connection = open_read_only(database)
    try:
        row = connection.execute(
            """
            SELECT session_id, workspace, status, active_revision_id, run_id, turn, last_event_sequence, archived_at
            FROM sessions
            WHERE session_id = ?
            """,
            (session_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown session: {session_id}")
        if str(row["workspace"]) != str(workspace):
            raise ValueError("session belongs to another workspace")
        checkpoint_row = connection.execute(
            "SELECT kind, payload_json FROM checkpoints WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if checkpoint_row is None:
            checkpoint = None
        else:
            checkpoint_payload = json.loads(str(checkpoint_row["payload_json"]))
            if not isinstance(checkpoint_payload, dict):
                raise ValueError("checkpoint payload is not an object")
            checkpoint = {"kind": str(checkpoint_row["kind"]), "payload": json_wire_object(checkpoint_payload)}
        payload: dict[str, object] = {
            "session_id": str(row["session_id"]),
            "status": str(row["status"]),
            "run_id": None if row["run_id"] is None else str(row["run_id"]),
            "revision_id": str(row["active_revision_id"]),
            "turn": int(row["turn"]),
            "last_event_sequence": int(row["last_event_sequence"]),
            "checkpoint": checkpoint,
        }
        if row["archived_at"] is not None:
            payload["archived_at"] = int(row["archived_at"])
        if events:
            payload["events"] = [
                {
                    "sequence": int(event_row["sequence"]),
                    "type": str(event_row["event_type"]),
                    "run_id": str(event_row["run_id"]),
                    "revision_id": str(event_row["revision_id"]),
                    "source": str(event_row["source"]),
                    "actor": str(event_row["actor"]),
                    "payload": json_wire_object(json.loads(str(event_row["payload_json"]))),
                }
                for event_row in connection.execute(
                    """
                    SELECT sequence, event_type, run_id, revision_id, source, actor, payload_json
                    FROM session_events
                    WHERE session_id = ?
                    ORDER BY sequence ASC
                    """,
                    (session_id,),
                ).fetchall()
            ]
    finally:
        connection.close()
    print(json.dumps(payload, ensure_ascii=False, allow_nan=False))
    return 0


def _inspection_directory(workspace: Path, directory: Path) -> Path:
    if not workspace.is_dir():
        raise ValueError("workspace must be a directory")
    directory = directory.resolve()
    if directory.is_relative_to(workspace):
        raise ValueError("state directory must be outside the workspace writable by file tools")
    return directory


def _list_sessions(workspace: Path, directory: Path, *, limit: int, include_archived: bool) -> int:
    from .core.storage import DATABASE_FILENAME
    from .core.storage.session_queries import inspect_session_list
    from .transport.session_projection import session_payload

    directory = _inspection_directory(workspace, directory)
    entries = inspect_session_list(directory / DATABASE_FILENAME, str(workspace), limit=limit, include_archived=include_archived)
    payloads = [
        session_payload(
            entry.record,
            summary=entry.summary,
            created_at=entry.created_at,
            updated_at=entry.updated_at,
            forked_from_session_id=None if entry.fork_origin is None else entry.fork_origin[0],
            forked_through_sequence=None if entry.fork_origin is None else entry.fork_origin[1],
        )
        for entry in entries
    ]
    print(json.dumps({"sessions": payloads}, ensure_ascii=False, allow_nan=False))
    return 0


def _state_usage(workspace: Path, directory: Path, *, artifact_references: bool) -> int:
    from .core.state_usage import inspect_state_usage

    report = inspect_state_usage(_inspection_directory(workspace, directory), include_artifact_mentions=artifact_references)
    print(json.dumps(asdict(report), allow_nan=False))
    return 0


def _prune_plan(workspace: Path, directory: Path, session_id: str) -> int:
    from .core.storage import DATABASE_FILENAME
    from .core.storage.prune_plan import inspect_prune_plan
    from .sdk.client import validated_session_id

    database = _inspection_directory(workspace, directory) / DATABASE_FILENAME
    plan = inspect_prune_plan(database, workspace=str(workspace), session_id=validated_session_id(session_id))
    print(json.dumps(asdict(plan), ensure_ascii=False, allow_nan=False))
    return 0


def _prune_branch(workspace: Path, directory: Path, session_id: str) -> int:
    from .core.storage.pruning import PruneBlocked
    from .core.storage.store import prune_state_branch
    from .sdk.client import validated_session_id

    state_dir = _inspection_directory(workspace, directory)
    try:
        receipt = prune_state_branch(state_dir, workspace=str(workspace), session_id=validated_session_id(session_id))
    except PruneBlocked as exc:
        print(json.dumps({"status": "failed", "error": str(exc), "plan": asdict(exc.plan)}, ensure_ascii=False, allow_nan=False))
        return 1
    print(json.dumps(asdict(receipt), ensure_ascii=False, allow_nan=False))
    return 0


def _state_compact(workspace: Path, directory: Path) -> int:
    from .core.storage.store import compact_state_database

    report = compact_state_database(_inspection_directory(workspace, directory))
    print(json.dumps(asdict(report), allow_nan=False))
    return 0


def _state_gc(workspace: Path, directory: Path, *, spool_age_days: int | None, apply: bool) -> int:
    from .core.state_gc import collect_state_garbage

    plan = collect_state_garbage(_inspection_directory(workspace, directory), spool_age_days=spool_age_days, apply=apply)
    print(json.dumps(plan.as_payload(), ensure_ascii=False, allow_nan=False))
    return 0


def _change_session_archive(workspace: Path, directory: Path, session_id: str, *, archived: bool) -> int:
    from .core.state_lock import state_directory_lease
    from .core.storage.store import DATABASE_FILENAME, SqliteStore
    from .core.workspace_lock import workspace_lease
    from .sdk.client import validated_session_id
    from .transport.session_projection import session_payload

    validated_session_id(session_id)
    database = _inspection_directory(workspace, directory) / DATABASE_FILENAME
    if not database.is_file():
        raise FileNotFoundError("database does not exist")
    with state_directory_lease(database.parent), workspace_lease(workspace), SqliteStore(database, create=False) as store:
        record = store.set_session_archived(session_id, workspace=str(workspace), archived=archived)
        summary, created_at, updated_at = store.session_meta(record.session_id)
        origin = store.session_fork_origin(record.session_id)
        payload = session_payload(
            record,
            summary=summary,
            created_at=created_at,
            updated_at=updated_at,
            forked_from_session_id=None if origin is None else origin[0],
            forked_through_sequence=None if origin is None else origin[1],
        )
    print(json.dumps(payload, ensure_ascii=False, allow_nan=False))
    return 0


def _resolve_run_prompt(raw: str) -> str:
    """Resolve '-' sentinel to UTF-8 stdin text, refusing empty/whitespace stdin visibly."""
    if raw != "-":
        return raw
    text = sys.stdin.read()
    if not text.strip():
        raise ValueError("stdin prompt must not be empty when PROMPT is '-'")
    return text


def _run_stream_jsonl(
    core: Core,
    prompt: str,
    *,
    session_id: str | None,
    max_steps: int | None,
    root_action_budget: int | None,
    interaction: Literal["interactive", "unattended"] | None,
) -> CoreResult:
    """Execute one ``core.run`` while streaming committed session events as flushed JSON lines."""
    from .core.storage.store import UnknownSession
    from .transport.projection import event_payload

    if session_id is None:
        target_session_id = core.create_session().session_id
        cursor = 0
    else:
        target_session_id = session_id
        try:
            cursor = core.session(target_session_id).last_event_sequence
        except UnknownSession:
            cursor = 0
    result_box: list[CoreResult] = []
    error_box: list[BaseException] = []
    done = threading.Event()

    def _worker() -> None:
        try:
            result_box.append(
                core.run(
                    prompt,
                    session_id=target_session_id,
                    max_steps=max_steps,
                    root_action_budget=root_action_budget,
                    interaction=interaction,
                )
            )
        except BaseException as exc:
            error_box.append(exc)
        finally:
            done.set()
            core.notify_commit()

    def _flush_events() -> None:
        nonlocal cursor
        while True:
            try:
                batch = core.events_after(target_session_id, after_sequence=cursor, limit=100)
            except UnknownSession:
                return
            if not batch:
                return
            for event in batch:
                print(json.dumps(event_payload(target_session_id, event), ensure_ascii=False, allow_nan=False), flush=True)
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
    result = result_box[0]
    print(json.dumps({"type": "run_result", "result": result.as_payload()}, ensure_ascii=False, allow_nan=False), flush=True)
    return result


def _waited_background(core: Core, args: argparse.Namespace, result: CommandResult) -> list[dict[str, object]] | None:
    """Wait after the command already committed, following the receipt's action when it has one."""
    if not getattr(args, "wait_background", False):
        return None
    timeout = float(args.wait_timeout)
    # Only an ok receipt names the action to follow; anything else waits on nothing stale.
    action_id: str | None = None
    if result.status == "ok" and isinstance(result.data, Mapping):
        candidate = result.data.get("action_id")
        if isinstance(candidate, str) and candidate:
            action_id = candidate
    if result.status != "ok":
        return []
    try:
        settled = core.wait_background_actions(args.session_id, action_id=action_id, timeout_seconds=float(timeout))
    except RuntimeError as exc:
        return [{"action_id": action_id or "", "status": "failed", "error": str(exc)}]
    return [item.as_payload() for item in settled]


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
    except Exception:
        pass


def _auth_login(workspace: Path, provider: str, *, use_api_key: bool = False, browser: bool = True) -> int:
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
        print(
            json.dumps(
                {
                    "status": "ok",
                    "provider": canonical,
                    "method": "oauth",
                    "credential_type": "oauth",
                    "expires": credential.expires,
                    "auth_path": str(store.path),
                    "note": "stored in the private auth store; run /reload in a VoidCode session to adopt it",
                },
                ensure_ascii=False,
                allow_nan=False,
            )
        )
        return 0
    row = PROVIDER_TABLE_BY_ID.get(canonical)
    label = row.label if row is not None else canonical
    entered = getpass.getpass(f"Enter {label} API key for '{canonical}': ")
    key = entered.strip()
    if not key:
        raise ValueError("API key must not be empty")
    store.put(canonical, ApiKeyCredential(key=key))
    print(
        json.dumps(
            {
                "status": "ok",
                "provider": canonical,
                "method": "api_key",
                "auth_path": str(store.path),
                "note": "stored in the private auth store; run /reload in a VoidCode session to adopt it",
            },
            ensure_ascii=False,
            allow_nan=False,
        )
    )
    return 0


def _auth_logout(provider: str) -> int:
    """Remove one stored credential; idempotent like pi's ``auth logout``."""
    canonical = _auth_provider_id(provider)
    store = _auth_store()
    removed = store.delete(canonical)
    print(
        json.dumps(
            {"status": "ok", "provider": canonical, "removed": removed},
            ensure_ascii=False,
            allow_nan=False,
        )
    )
    return 0


def _auth_check(workspace: Path, provider: str) -> int:
    """Resolve readiness without opening a core: 0 ready, 1 not ready, 2 invalid store."""
    from .capabilities.providers.native.credentials import AuthStoreError, OAuthCredential, credential_type
    from .capabilities.providers.native.oauth_common import OAuthLoginError
    from .capabilities.providers.native.oauth_flows import oauth_expired
    from .config import load_config, provider_env_vars

    canonical = _auth_provider_id(provider)
    store = _auth_store()
    try:
        stored = store.read(canonical)
        if isinstance(stored, OAuthCredential) and oauth_expired(stored):
            from .capabilities.providers.native.oauth_flows import refresh_credential

            refreshed = refresh_credential(store, canonical)
            stored = refreshed if refreshed is not None else stored
    except AuthStoreError as exc:
        print(
            json.dumps(
                {"status": "invalid", "provider": canonical, "type": None, "source": None, "error": str(exc)},
                ensure_ascii=False,
                allow_nan=False,
            )
        )
        return 2
    except OAuthLoginError as exc:
        print(
            json.dumps(
                {"status": "invalid", "provider": canonical, "type": "oauth", "source": "stored credential", "error": str(exc)},
                ensure_ascii=False,
                allow_nan=False,
            )
        )
        return 2
    if stored is not None:
        payload: dict[str, object] = {
            "status": "ready",
            "provider": canonical,
            "type": credential_type(stored),
            "source": "stored credential",
        }
        if isinstance(stored, OAuthCredential):
            payload["expires"] = stored.expires
        print(json.dumps(payload, ensure_ascii=False, allow_nan=False))
        return 0
    entry = load_config(workspace, allow_missing=True).providers.get(canonical)
    if entry is not None and "api_key" in entry.model_fields_set and entry.api_key:
        print(
            json.dumps(
                {"status": "ready", "provider": canonical, "type": "api_key", "source": "voidcode.toml"},
                ensure_ascii=False,
                allow_nan=False,
            )
        )
        return 0
    if entry is not None and "auth" in entry.extra:
        auth = entry.extra.get("auth")
        kind = "oauth" if isinstance(auth, Mapping) and auth.get("method") == "oauth" else "api_key"
        print(
            json.dumps(
                {"status": "ready", "provider": canonical, "type": kind, "source": "voidcode.toml"},
                ensure_ascii=False,
                allow_nan=False,
            )
        )
        return 0
    variables = provider_env_vars(canonical) + (f"{canonical.upper().replace('-', '_')}_API_KEY",)
    for variable in variables:
        value = os.environ.get(variable)
        if value is not None and value.strip():
            print(
                json.dumps(
                    {"status": "ready", "provider": canonical, "type": "api_key", "source": variable},
                    ensure_ascii=False,
                    allow_nan=False,
                )
            )
            return 0
    print(
        json.dumps(
            {"status": "not_ready", "provider": canonical, "type": None, "source": None},
            ensure_ascii=False,
            allow_nan=False,
        )
    )
    return 1


def _dispatch(core: Core, args: argparse.Namespace) -> int:
    from .transport.session_projection import session_payload

    if args.command == "run":
        prompt = _resolve_run_prompt(args.prompt)
        if getattr(args, "stream_jsonl", False):
            result = _run_stream_jsonl(
                core,
                prompt,
                session_id=args.session_id,
                max_steps=args.max_steps,
                root_action_budget=args.root_action_budget,
                interaction=args.interaction,
            )
        else:
            result = core.run(
                prompt,
                session_id=args.session_id,
                max_steps=args.max_steps,
                root_action_budget=args.root_action_budget,
                interaction=args.interaction,
            )
            print(json.dumps(result.as_payload(), ensure_ascii=False, allow_nan=False))
        return 130 if result.status == "interrupted" else 1 if result.status == "failed" else 0
    if args.command == "resume":
        result = core.resume(args.session_id, args.resume_request.spec)
        print(json.dumps(result.as_payload(), ensure_ascii=False, allow_nan=False))
        return 130 if result.status == "interrupted" else 1 if result.status == "failed" else 0
    if args.command == "answer-ask":
        result = core.answer_ask(
            args.session_id,
            args.request_id,
            args.parsed_values,
            expected_revision=args.expected_revision,
        )
        print(json.dumps(result.as_payload(), ensure_ascii=False, allow_nan=False))
        return 130 if result.status == "interrupted" else 1 if result.status == "failed" else 0
    if args.command == "cancel-ask":
        result = core.cancel_ask(
            args.session_id,
            args.request_id,
            expected_revision=args.expected_revision,
        )
        print(json.dumps(result.as_payload(), ensure_ascii=False, allow_nan=False))
        return 130 if result.status == "interrupted" else 1 if result.status == "failed" else 0
    if args.command == "approval-policies":
        if args.revoke:
            revoked = core.revoke_approval_policy(args.session_id, args.revoke)
            print(json.dumps({"revoked": revoked}))
            return 0 if revoked else 1
        policies = core.list_approval_policies(args.session_id)
        print(json.dumps([p.as_payload() for p in policies], ensure_ascii=False))
        return 0
    if args.command == "create-session":
        record = core.create_session(args.session_id)
        print(json.dumps(session_payload(record), ensure_ascii=False, allow_nan=False))
        return 0
    if args.command == "rewind":
        if args.points:
            points = core.rewind_points(args.session_id)
            print(json.dumps({"session_id": args.session_id, "points": [pt.as_payload() for pt in points]}, ensure_ascii=False, allow_nan=False))
            return 0
        if args.plan:
            plan = core.rewind_plan(
                args.session_id,
                before_sequence=args.before_sequence,
                through_sequence=args.through_sequence,
            )
            print(json.dumps(plan.as_payload(), ensure_ascii=False, allow_nan=False))
            return 0
        if args.include_conflicts and not args.restore_files:
            raise ValueError("--include-conflicts requires --restore-files")
        catalog_snapshot = core.command_catalog()
        if args.restore_files and not any(cmd.name == "snapshots.restore" for cmd in catalog_snapshot.commands):
            raise ValueError("snapshots.restore command unavailable: enable the snapshots plugin to restore workspace files")
        receipt = core.rewind_session(
            args.session_id,
            before_sequence=args.before_sequence,
            through_sequence=args.through_sequence,
            new_session_id=args.new_session_id,
            cancel_active=not args.no_cancel_active,
        )
        payload = receipt.as_payload()
        if args.restore_files:
            child_cuts = (
                {child.source_child_id: child.through_sequence for child in receipt.effects.forked_children} if receipt.effects is not None else {}
            )
            restore_res = core.invoke_command(
                receipt.session.session_id,
                "snapshots.restore",
                {
                    "source_session_id": receipt.source_session_id,
                    "through_sequence": receipt.through_sequence,
                    "include_conflicts": args.include_conflicts,
                    **({"child_cuts": child_cuts} if child_cuts else {}),
                },
                expected_revision=catalog_snapshot.revision_id,
            )
            if restore_res.status == "pending_confirmation" and restore_res.confirmation is not None:
                # --restore-files is the consent; still surface what is about to happen.
                print(json.dumps(restore_res.confirmation.as_payload(), ensure_ascii=False, allow_nan=False), file=sys.stderr)
                restore_res = core.confirm_action(
                    receipt.session.session_id,
                    restore_res.confirmation.request_id,
                    "allow",
                    expected_revision=catalog_snapshot.revision_id,
                )
            payload["file_restore"] = (
                json_wire_object(restore_res.data) if restore_res.data is not None else {"status": restore_res.status, "error": restore_res.error}
            )
        print(json.dumps(payload, ensure_ascii=False, allow_nan=False))
        return 0
    if args.command == "catalog":
        catalog = core.command_catalog()
        print(json.dumps(catalog.as_payload(), ensure_ascii=False, allow_nan=False))
        return 0
    if args.command in ("invoke", "confirm"):
        result = (
            core.invoke_command(
                args.session_id,
                _resolve_command_name(core, args.name),
                args.parsed_arguments,
                expected_revision=args.expected_revision,
            )
            if args.command == "invoke"
            else core.confirm_action(
                args.session_id,
                args.request_id,
                args.decision,
                expected_revision=args.expected_revision,
            )
        )
        payload = result.as_payload()
        settled = _waited_background(core, args, result)
        if settled is not None:
            payload["background"] = settled
        print(json.dumps(payload, ensure_ascii=False, allow_nan=False))
        if settled is not None and any(item.get("status") in ("failed", "interrupted", "pending", "running", "claimed") for item in settled):
            return 1
        return 0 if result.status == "ok" else 2 if result.status == "pending_confirmation" else 1
    if args.command == "views":
        snapshot = core.plugin_views(args.session_id)
        print(json.dumps(snapshot.as_payload(), ensure_ascii=False, allow_nan=False))
        return 0
    if args.command == "drain":
        results = core.drain_continuations(args.session_id, limit=args.limit)
        print(json.dumps({"continuations": [item.as_payload() for item in results]}, ensure_ascii=False, allow_nan=False))
        return 0
    if args.command == "usage":
        report = core.usage(args.session_id, since_sequence=args.since_sequence, until_sequence=args.until_sequence)
        print(json.dumps(report.as_payload(), ensure_ascii=False, allow_nan=False))
        return 0
    if args.command == "trace":
        report = core.trace(
            args.session_id,
            since_sequence=args.since_sequence,
            until_sequence=args.until_sequence,
            include_children=not args.no_children,
        )
        print(json.dumps(report.as_payload(), ensure_ascii=False, allow_nan=False))
        return 0
    raise AssertionError(f"unhandled command: {args.command}")
