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
    from contextlib import closing

    from .core.storage import DATABASE_FILENAME, open_read_only
    from .core.storage.event_stream import read_session_snapshot
    from .projections.session import session_details

    database = _inspection_directory(workspace, directory) / DATABASE_FILENAME
    if not database.is_file():
        raise FileNotFoundError("database does not exist")
    with closing(open_read_only(database)) as connection:
        snapshot = read_session_snapshot(connection, session_id, workspace=str(workspace), events=events)
    payload = session_details(snapshot)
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

    directory = _inspection_directory(workspace, directory)
    entries = inspect_session_list(directory / DATABASE_FILENAME, str(workspace), limit=limit, include_archived=include_archived)
    payloads = [row.as_payload() for row in entries]
    print(json.dumps({"sessions": payloads}, ensure_ascii=False, allow_nan=False))
    return 0


def _search_sessions(workspace: Path, directory: Path, query: str, *, limit: int, include_archived: bool) -> int:
    from .core.storage import DATABASE_FILENAME
    from .core.storage.session_queries import inspect_session_search

    directory = _inspection_directory(workspace, directory)
    hits = inspect_session_search(directory / DATABASE_FILENAME, str(workspace), query, limit=limit, include_archived=include_archived)
    print(json.dumps({"query": query, "hits": [hit.as_payload() for hit in hits]}, ensure_ascii=False, allow_nan=False))
    return 0


def _state_usage(workspace: Path, directory: Path, *, artifact_references: bool) -> int:
    from .core.state_usage import inspect_state_usage

    report = inspect_state_usage(_inspection_directory(workspace, directory), include_artifact_mentions=artifact_references)
    print(json.dumps(asdict(report), allow_nan=False))
    return 0


def _prune_plan(workspace: Path, directory: Path, session_id: str) -> int:
    from .core.storage import DATABASE_FILENAME
    from .core.storage.prune_plan import inspect_prune_plan
    from .sdk._client_common import validated_session_id

    database = _inspection_directory(workspace, directory) / DATABASE_FILENAME
    plan = inspect_prune_plan(database, workspace=str(workspace), session_id=validated_session_id(session_id))
    print(json.dumps(asdict(plan), ensure_ascii=False, allow_nan=False))
    return 0


def _prune_branch(workspace: Path, directory: Path, session_id: str) -> int:
    from .core.storage.pruning import PruneBlocked
    from .core.storage.store import prune_state_branch
    from .sdk._client_common import validated_session_id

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
    from .sdk._client_common import validated_session_id

    validated_session_id(session_id)
    database = _inspection_directory(workspace, directory) / DATABASE_FILENAME
    if not database.is_file():
        raise FileNotFoundError("database does not exist")
    with state_directory_lease(database.parent), workspace_lease(workspace), SqliteStore(database, create=False) as store:
        record = store.set_session_archived(session_id, workspace=str(workspace), archived=archived)
        payload = store.session_row(record.session_id).as_payload()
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
            initial = core.run(
                prompt,
                session_id=target_session_id,
                max_steps=max_steps,
                root_action_budget=root_action_budget,
                interaction=interaction,
            )
            result_box.append(core.await_foreground_composition(initial))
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
    if args.command == "run":
        prompt = _resolve_run_prompt(args.prompt)
        if getattr(args, "stream_jsonl", False):
            result = _run_stream_jsonl(
                core,
                prompt,
                session_id=args.session_id,
                max_steps=args.max_steps,
                root_action_budget=args.root_action_budget,
                interaction=None,
            )
        else:
            result = core.await_foreground_composition(
                core.run(
                    prompt,
                    session_id=args.session_id,
                    max_steps=args.max_steps,
                    root_action_budget=args.root_action_budget,
                    interaction=None,
                )
            )
            print(json.dumps(result.as_payload(), ensure_ascii=False, allow_nan=False))
        return 130 if result.status == "interrupted" else 1 if result.status == "failed" else 0
    if args.command == "resume":
        result = core.await_foreground_composition(core.resume(args.session_id, args.resume_request.spec))
        print(json.dumps(result.as_payload(), ensure_ascii=False, allow_nan=False))
        return 130 if result.status == "interrupted" else 1 if result.status == "failed" else 0
    if args.command == "session":
        return _dispatch_session(core, args)
    if args.command == "rpc":
        return _dispatch_rpc(core, args)
    raise AssertionError(f"unhandled command: {args.command}")


def _dispatch_session(core: Core, args: argparse.Namespace) -> int:
    if args.session_command == "new":
        record = core.create_session(args.session_id)
        print(json.dumps(core.session_row(record.session_id).as_payload(), ensure_ascii=False, allow_nan=False))
        return 0
    if args.session_command == "rewind":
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
        from ._rewind_restore import core_rewind_client, rewind_with_file_restore

        outcome = rewind_with_file_restore(
            core_rewind_client(core),
            session_id=args.session_id,
            before_sequence=args.before_sequence,
            through_sequence=args.through_sequence,
            new_session_id=args.new_session_id,
            cancel_active=not args.no_cancel_active,
            carry_summary=bool(getattr(args, "carry_summary", False)),
            restore_files=args.restore_files,
            include_conflicts=args.include_conflicts,
            # --restore-files is the consent; still surface what is about to happen.
            on_confirmation_preview=lambda confirmation: print(
                json.dumps(confirmation.as_payload(), ensure_ascii=False, allow_nan=False), file=sys.stderr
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
        print(json.dumps(payload, ensure_ascii=False, allow_nan=False))
        return 0
    if args.session_command == "usage":
        report = core.reports.usage(args.session_id, since_sequence=args.since_sequence, until_sequence=args.until_sequence)
        print(json.dumps(report.as_payload(), ensure_ascii=False, allow_nan=False))
        return 0
    if args.session_command == "trace":
        report = core.reports.trace(
            args.session_id,
            since_sequence=args.since_sequence,
            until_sequence=args.until_sequence,
            include_children=not args.no_children,
        )
        print(json.dumps(report.as_payload(), ensure_ascii=False, allow_nan=False))
        return 0
    raise AssertionError(f"unhandled session command: {args.session_command}")


def _dispatch_rpc(core: Core, args: argparse.Namespace) -> int:
    if args.rpc_command == "answer-ask":
        result = core.await_foreground_composition(
            core.answer_ask(
                args.session_id,
                args.request_id,
                args.parsed_values,
                expected_revision=args.expected_revision,
            )
        )
        print(json.dumps(result.as_payload(), ensure_ascii=False, allow_nan=False))
        return 130 if result.status == "interrupted" else 1 if result.status == "failed" else 0
    if args.rpc_command == "cancel-ask":
        result = core.await_foreground_composition(
            core.cancel_ask(
                args.session_id,
                args.request_id,
                expected_revision=args.expected_revision,
            )
        )
        print(json.dumps(result.as_payload(), ensure_ascii=False, allow_nan=False))
        return 130 if result.status == "interrupted" else 1 if result.status == "failed" else 0
    if args.rpc_command == "approval-policies":
        if args.revoke:
            revoked = core.revoke_approval_policy(args.session_id, args.revoke)
            print(json.dumps({"revoked": revoked}))
            return 0 if revoked else 1
        policies = core.list_approval_policies(args.session_id)
        print(json.dumps([p.as_payload() for p in policies], ensure_ascii=False))
        return 0
    if args.rpc_command == "catalog":
        catalog = core.command_catalog()
        print(json.dumps(catalog.as_payload(), ensure_ascii=False, allow_nan=False))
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
        payload = result.as_payload()
        settled = _waited_background(core, args, result)
        if settled is not None:
            payload["background"] = settled
        print(json.dumps(payload, ensure_ascii=False, allow_nan=False))
        if settled is not None and any(item.get("status") in ("failed", "interrupted", "pending", "running", "claimed") for item in settled):
            return 1
        return 0 if result.status == "ok" else 2 if result.status == "pending_confirmation" else 1
    if args.rpc_command == "views":
        snapshot = core.plugin_views(args.session_id)
        print(json.dumps(snapshot.as_payload(), ensure_ascii=False, allow_nan=False))
        return 0
    if args.rpc_command == "drain":
        results = core.drain_continuations(args.session_id, limit=args.limit)
        print(json.dumps({"continuations": [item.as_payload() for item in results]}, ensure_ascii=False, allow_nan=False))
        return 0
    raise AssertionError(f"unhandled rpc command: {args.rpc_command}")
