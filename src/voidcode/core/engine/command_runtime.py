"""One planned command invocation: validation, dispatch, and typed commit.

The core owns catalog resolution, session truth, invocation identity, and the
durable commit authority. This module owns what happens to one admitted plan:
core-command handlers, policy and schema checks for plugin commands, the
synchronous plugin invocation, pending-confirmation staging, and the final
public commit with its completion fact.
"""

from __future__ import annotations

from collections.abc import Generator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import uuid4

import jsonschema
from pydantic import ValidationError

from ...sdk._client_run_models import ResumeSpec
from ...sdk.arguments import NoArguments
from ...sdk.command_help import command_detail_lines, grouped_help_entries
from ...sdk.commands import (
    CommandCatalog,
    CommandDescriptor,
    CommandInputSnapshot,
    CommandResult,
    ConfirmationRequest,
    PluginCatalogEntry,
)
from ...sdk.invocation import ToolContext
from ...sdk.json_values import json_wire_object
from ...sdk.observed_effects import MAX_OBSERVED_CHANGES
from ...sdk.result_schema import schema_validator
from ...sdk.services import ContinuationResult, StateConflict
from ...sdk.tools import ToolEffect, denied_under_restriction
from ...sdk.views import PluginViewDescriptor, ViewsSnapshot
from .._snapshot_contracts import ToolSnapshot
from ..activation import Admission, ExecutionConfig
from ..cancellation import Cancellation, CancellationCoordinator
from ..commit_pipeline import CommitPipeline
from ..coverage import canonical_path
from ..events import EventType
from ..log_context import bind_log_context
from ..plugins import CommandInvocationOutcome
from ..storage.store import (
    ActionConfirmationRecord,
    ConfirmationStatus,
    EventDraft,
    SessionRecord,
    SessionStatus,
    SqliteStore,
    StagedCancellation,
    StagedConfirmation,
    StaleRevision,
    StoreConflict,
)
from ._arguments import HelpCommandArgs, ResumeCommandArgs
from .generation import RELOAD_COMMAND

if TYPE_CHECKING:
    from .governance import ToolGovernance
    from .reload import ReloadManager
    from .turn_execution import CoreResult

#: Session states in which a busy-gated command may run.
_OPEN_STATUSES = frozenset({SessionStatus.IDLE, SessionStatus.COMPLETED, SessionStatus.FAILED})
#: Bounded re-runs for a command that opted into owner-state conflict recovery.
_COMMAND_STATE_CONFLICT_ATTEMPTS = 4


@dataclass(frozen=True, slots=True)
class CommandPlan:
    """One command invocation captured before any policy check or plugin lease."""

    descriptor: CommandDescriptor
    arguments: Mapping[str, object]
    expected_revision: str
    effects: frozenset[ToolEffect]
    read_only: bool
    session: SessionRecord
    root_action_id: str | None
    initial_root_budget: int | None
    context: ToolContext


@dataclass(frozen=True, slots=True)
class CommandOutcome:
    """A terminal command result plus the plugin events that reached the commit."""

    result: CommandResult
    staged_events: tuple[EventDraft, ...] = ()

    def needs_deferred_drain(self) -> bool:
        """Whether the committed invocation staged a deferred request its caller now owns."""
        return any(event.event_type == EventType.TOOL_DEFERRED for event in self.staged_events)


class CommandSnapshot(ToolSnapshot, Protocol):
    """The one capability generation a command dispatch may use."""

    @property
    def commands(self) -> tuple[CommandDescriptor, ...]: ...

    @property
    def admission(self) -> Admission | None: ...

    def command_of(self, name: str) -> CommandDescriptor | None: ...


class CommandHost(Protocol):
    """The core primitives the command runtime may use, stated explicitly."""

    @property
    def governance(self) -> ToolGovernance: ...

    @property
    def commit_pipeline(self) -> CommitPipeline: ...

    @property
    def store(self) -> SqliteStore: ...

    @property
    def workspace(self) -> Path: ...

    @property
    def revision_id(self) -> str: ...

    @property
    def auto_drain(self) -> bool: ...

    @property
    def snapshot(self) -> CommandSnapshot | None: ...

    def dispatch(self, description: str, *, session_id: str | None = None) -> AbstractContextManager[CommandSnapshot]: ...

    def check_session(self, session: SessionRecord) -> None: ...

    def session_read_only(self, session_id: str) -> bool: ...

    def capture_root_authorization(self, session: SessionRecord) -> tuple[str, int | None]: ...

    @property
    def config(self) -> ExecutionConfig: ...

    @property
    def reload_manager(self) -> ReloadManager | None: ...

    @property
    def cancellations(self) -> CancellationCoordinator: ...

    def ensure_open(self) -> None: ...

    def session(self, session_id: str) -> SessionRecord: ...

    def session_lock(self, session_id: str, *, blocking: bool = True) -> AbstractContextManager[None]: ...

    def check_expected_revision(self, expected_revision: str) -> None: ...

    def resume(self, session_id: str, spec: ResumeSpec) -> CoreResult: ...

    def admits_fresh_work(self, session: SessionRecord) -> bool: ...

    def drain_continuations(self, session_id: str) -> tuple[ContinuationResult, ...]: ...

    def drain_deferred_requests(self, session_id: str) -> None: ...

    def owner_cancel_claimed_work(self, session_id: str, cancellations: Sequence[StagedCancellation], reason: str) -> None: ...


def _plugin_catalog_entries(snapshot: CommandSnapshot) -> tuple[PluginCatalogEntry, ...]:
    """Catalog display entries from the snapshot's recorded plugin source records."""
    recorded: Mapping[str, object] = {}
    admission = snapshot.admission
    if admission is not None:
        raw = admission.revision_payload.get("plugin_metadata")
        if isinstance(raw, Mapping):
            recorded = raw

    def _text(record: Mapping[str, object], key: str) -> str | None:
        value = record.get(key)
        return value if isinstance(value, str) else None

    entries: list[PluginCatalogEntry] = []
    for plugin_id in snapshot.plugin_runtime.plugin_ids:
        raw_record = recorded.get(plugin_id)
        record = raw_record if isinstance(raw_record, Mapping) else {}
        entries.append(
            PluginCatalogEntry(
                id=plugin_id,
                name=_text(record, "name"),
                version=_text(record, "version"),
                description=_text(record, "description"),
            )
        )
    return tuple(entries)


def core_command_result(result: CoreResult) -> CommandResult:
    """Map a native run result into the command variant contract."""
    if result.status in ("completed", "idle", "waiting"):
        return CommandResult(status="ok", output=result.output, data=result.as_payload())
    return CommandResult(
        status="error",
        output=result.output,
        error=result.error or f"run {result.status}",
        data=result.as_payload(),
    )


def command_completion_event(
    workspace: Path,
    name: str,
    owner: str,
    context: ToolContext,
    outcome: CommandInvocationOutcome,
) -> EventDraft:
    """One completion fact, keeping supervisor observations even after a throw or cancel."""
    changes: list[dict[str, object]] = []
    seen: set[tuple[str, str, str | None]] = set()
    for observed in outcome.staged.observations or ():
        path = canonical_path(workspace, observed.path)
        old_path = canonical_path(workspace, observed.old_path) if observed.old_path is not None else None
        key = (path, observed.operation, old_path)
        if key in seen:
            continue
        seen.add(key)
        changes.append({**observed.as_payload(), "path": path, **({"old_path": old_path} if old_path is not None else {})})
        if len(changes) >= MAX_OBSERVED_CHANGES:
            break
    return EventDraft(
        EventType.COMMAND_COMPLETED,
        f"plugin.{owner}",
        context.actor,
        {
            "name": name,
            "invocation_id": context.invocation_id,
            "result": outcome.result.as_payload(),
            "observed_changes": changes if outcome.staged.observations is not None else None,
            "cancelled": outcome.cancelled,
        },
    )


class CommandRuntime:
    """Execute one planned command through the core host's existing primitives."""

    def __init__(self, host: CommandHost) -> None:
        self._host = host

    def invoke(self, plan: CommandPlan) -> CommandResult:
        outcome = self._dispatch(plan)
        if outcome.needs_deferred_drain():
            self._host.drain_deferred_requests(plan.session.session_id)
        return outcome.result

    def confirm(
        self,
        session: SessionRecord,
        request_id: str,
        decision: Literal["allow", "deny"],
        *,
        expected_revision: str,
    ) -> CommandResult:
        """Resolve one pending confirmation by exact ID and state version."""
        with self._host.dispatch("confirmation", session_id=session.session_id):
            outcome = self._confirm(session, request_id, decision, expected_revision=expected_revision)
        if outcome.needs_deferred_drain():
            self._host.drain_deferred_requests(session.session_id)
        return outcome.result

    def _confirm(
        self,
        session: SessionRecord,
        request_id: str,
        decision: Literal["allow", "deny"],
        *,
        expected_revision: str,
    ) -> CommandOutcome:
        self._require_revision(expected_revision)
        record = self._host.store.confirmation(request_id)
        session_id = session.session_id
        if record is None or record.session_id != session_id:
            raise ValueError(f"Confirmation request {request_id!r} not found for session {session_id!r}")
        if record.status is not ConfirmationStatus.PENDING:
            raise ValueError(f"Confirmation request {request_id!r} is not pending (status: {record.status.value})")
        if record.revision_id != self._host.revision_id:
            raise ValueError("Confirmation request belongs to another revision")

        if record.expected_state_version is not None:
            _, current_version = self._host.store.plugin_state(record.owner, "session", session_id)
            if current_version != record.expected_state_version:
                self._host.store.decide_confirmation(request_id, ConfirmationStatus.STALE)
                self._commit_confirmation_decision(session, request_id, record.command_name, "stale")
                raise ValueError(f"Confirmation request is stale: expected state version {record.expected_state_version}, got {current_version}")

        if decision == "deny":
            self._host.store.decide_confirmation(request_id, ConfirmationStatus.DENIED)
            self._commit_confirmation_decision(session, request_id, record.command_name, "deny")
            return CommandOutcome(CommandResult(status="ok", output="Action denied by user"))

        descriptor, snapshot = self._confirmation_command(record)
        self._host.check_session(session)
        read_only = self._host.session_read_only(session_id)
        effects = frozenset(descriptor.effects)
        # The confirmation is provenance, not privilege: the command's declared effects are
        # re-checked against the session's CURRENT stance. A pending write approved after the
        # session moved to read-only (e.g. /plan) must not mutate anything.
        if read_only and denied_under_restriction(effects):
            self._host.store.decide_confirmation(request_id, ConfirmationStatus.STALE)
            self._commit_confirmation_decision(session, request_id, record.command_name, "stale")
            return CommandOutcome(CommandResult(status="error", error="read-only policy denies command write effects"))
        self._host.store.decide_confirmation(request_id, ConfirmationStatus.ALLOWED)
        root_action_id, initial_root_budget = self._host.capture_root_authorization(session)
        context = ToolContext(
            workspace=self._host.workspace,
            session_id=session_id,
            run_id=session.run_id or uuid4().hex,
            invocation_id=uuid4().hex,
            revision_id=self._host.revision_id,
            actor="user",
            logical_turn=uuid4().hex,
            root_action_id=root_action_id,
            initial_root_budget=initial_root_budget,
            origin_visible_tools=self._host.governance.visible_tool_names_for_session(session_id, snapshot),
            origin_readonly=read_only,
        )
        plan = CommandPlan(
            descriptor=descriptor,
            arguments=record.arguments,
            expected_revision=expected_revision,
            effects=effects,
            read_only=read_only,
            session=session,
            root_action_id=root_action_id,
            initial_root_budget=initial_root_budget,
            context=context,
        )
        return self._run_plugin(
            plan,
            decision_event=EventDraft(
                EventType.CONFIRMATION_DECIDED,
                f"plugin.{descriptor.owner}",
                "user",
                {"request_id": request_id, "command_name": record.command_name, "decision": "allow"},
            ),
            stage_pending=False,
        )

    def _confirmation_command(self, record: ActionConfirmationRecord) -> tuple[CommandDescriptor, CommandSnapshot]:
        snapshot = self._host.snapshot
        if snapshot is None:
            raise RuntimeError("command runtime has no admitted capability snapshot")
        descriptor = snapshot.command_of(record.command_name)
        if descriptor is None:
            raise ValueError(f"Command '{record.command_name}' is not admitted")
        if record.owner != descriptor.owner:
            raise ValueError("Confirmation request owner does not match the admitted command owner")
        return descriptor, snapshot

    def _commit_confirmation_decision(
        self,
        session: SessionRecord,
        request_id: str,
        command_name: str,
        decision: Literal["deny", "stale"],
    ) -> None:
        """Record one decided confirmation durably, so clients can reduce a pending request."""
        try:
            self._host.commit_pipeline.commit_public_staged(
                session.session_id,
                run_id=session.run_id or request_id,
                status=session.status,
                events=(
                    EventDraft(
                        EventType.CONFIRMATION_DECIDED,
                        "core",
                        "user",
                        {"request_id": request_id, "command_name": command_name, "decision": decision},
                    ),
                ),
            )
        except StoreConflict:
            # The decision itself is durable; a concurrent writer only costs the audit fact.
            return

    def _dispatch(self, plan: CommandPlan) -> CommandOutcome:
        self._require_revision(plan.expected_revision)
        match plan.descriptor.owner:
            case "core":
                return self._invoke_core(plan)
            case _:
                return self._invoke_plugin(plan)

    def _require_revision(self, expected_revision: str) -> None:
        actual = self._host.revision_id
        if expected_revision != actual:
            # The public entrypoint checked before planning; this recheck closes the
            # gap between plan capture and dispatch, when activation may swap the snapshot.
            raise StaleRevision(
                f"displayed catalog revision {expected_revision} is stale; refresh the catalog",
                expected_revision,
                actual,
            )

    def _invoke_core(self, plan: CommandPlan) -> CommandOutcome:
        try:
            match plan.descriptor.name:
                case "resume":
                    resume_args = ResumeCommandArgs.model_validate(json_wire_object(plan.arguments))
                    return CommandOutcome(core_command_result(self._host.resume(plan.session.session_id, resume_args.to_spec())))
                case "help":
                    help_args = HelpCommandArgs.model_validate(json_wire_object(plan.arguments))
                    return CommandOutcome(self.command_help(help_args.name))
                case name:
                    raise ValueError(f"Unknown core command: {name}")
        except ValidationError as exc:
            detail = exc.errors(include_url=False)[0].get("msg", "invalid value")
            return CommandOutcome(CommandResult(status="error", error=f"Command arguments failed schema: {detail}"))

    def _invoke_plugin(self, plan: CommandPlan) -> CommandOutcome:
        if not plan.descriptor.busy_gate:
            denial = self._plugin_denial(plan)
            if denial is not None:
                return denial
            return self._run_plugin(plan)
        try:
            with self._host.session_lock(plan.session.session_id, blocking=False):
                # Re-read under session_lock so concurrent command/reload commits cannot race on sequence.
                locked_plan = replace(plan, session=self._host.session(plan.session.session_id))
                denial = self._plugin_denial(locked_plan)
                if denial is not None:
                    return denial
                outcome, should_drain, cancellations = self._run_plugin_locked(locked_plan)
        except StoreConflict as exc:
            return CommandOutcome(CommandResult(status="error", error=str(exc)))
        # Post-commit continuation draining re-acquires session_lock, so run it after releasing.
        self._post_commit_effects(locked_plan, should_drain=should_drain, cancellations=cancellations)
        return outcome

    def _plugin_denial(self, plan: CommandPlan) -> CommandOutcome | None:
        descriptor = plan.descriptor
        session_id = plan.session.session_id
        if descriptor.busy_gate and plan.session.status not in _OPEN_STATUSES:
            raise ValueError(f"Session {session_id} is busy and command '{descriptor.name}' requires an idle session")
        self._host.check_session(plan.session)
        if plan.read_only and denied_under_restriction(plan.effects):
            return CommandOutcome(CommandResult(status="error", error="read-only policy denies command write effects"))
        if descriptor.argument_schema:
            snapshot = self._host.snapshot
            validator = snapshot.plugin_runtime.command_validator(descriptor.name) if snapshot is not None else None
            if validator is None:
                validator = schema_validator(json_wire_object(descriptor.argument_schema))
            try:
                validator.validate(json_wire_object(plan.arguments))
            except jsonschema.ValidationError as val_err:
                return CommandOutcome(CommandResult(status="error", error=f"Command arguments failed schema: {val_err.message}"))
        return None

    def _run_plugin(
        self,
        plan: CommandPlan,
        *,
        decision_event: EventDraft | None = None,
        stage_pending: bool = True,
    ) -> CommandOutcome:
        outcome, should_drain, cancellations = self._run_plugin_locked(
            plan,
            decision_event=decision_event,
            stage_pending=stage_pending,
        )
        self._post_commit_effects(plan, should_drain=should_drain, cancellations=cancellations)
        return outcome

    def _run_plugin_locked(
        self,
        plan: CommandPlan,
        *,
        decision_event: EventDraft | None = None,
        stage_pending: bool = True,
    ) -> tuple[CommandOutcome, bool, Sequence[StagedCancellation]]:
        snapshot = self._host.snapshot
        retry = snapshot is not None and snapshot.plugin_runtime.command_retries_state_conflict(plan.descriptor.name)
        attempts = _COMMAND_STATE_CONFLICT_ATTEMPTS if retry else 1
        for attempt in range(attempts):
            try:
                return self._run_plugin_once(plan, decision_event=decision_event, stage_pending=stage_pending)
            except StateConflict:
                if attempt + 1 >= attempts:
                    raise
        raise AssertionError("command state-conflict retry exhausted without a result")

    def _run_plugin_once(
        self,
        plan: CommandPlan,
        *,
        decision_event: EventDraft | None = None,
        stage_pending: bool = True,
    ) -> tuple[CommandOutcome, bool, Sequence[StagedCancellation]]:
        descriptor = plan.descriptor
        session_id = plan.session.session_id
        with self._host.dispatch(f"command:{descriptor.name}", session_id=session_id) as snapshot, self.command_abort(plan.context) as context:
            outcome = snapshot.plugin_runtime.invoke_command(
                session_id,
                descriptor.name,
                plan.arguments,
                context=context,
                readonly=plan.read_only,
            )
            match outcome.result.status:
                case "pending_confirmation":
                    if not stage_pending:
                        # A confirmation never re-stages its own renewed request; it reports
                        # the pending result and leaves the recorded decision as it was.
                        return CommandOutcome(outcome.result, outcome.staged.events), False, ()
                    request = outcome.result.confirmation
                    if request is None:
                        raise ValueError("pending command result has no confirmation request")
                    self._stage_confirmation(plan, request)
                    return CommandOutcome(outcome.result), False, ()
                case "ok" | "error":
                    leading = () if decision_event is None else (decision_event,)
                    should_drain, cancellations = self._commit_plugin_outcome(plan, context, outcome, leading_events=leading)
                    return CommandOutcome(outcome.result, outcome.staged.events), should_drain, cancellations
                case _:
                    raise ValueError(f"unsupported command status: {outcome.result.status}")

    def _stage_confirmation(self, plan: CommandPlan, request: ConfirmationRequest) -> None:
        session_id = plan.session.session_id
        latest = self._host.store.session(session_id)
        descriptor = plan.descriptor
        self._host.commit_pipeline.commit_public_staged(
            session_id,
            run_id=latest.run_id or plan.context.run_id,
            status=latest.status,
            events=(EventDraft(EventType.CONFIRMATION_REQUESTED, f"plugin.{descriptor.owner}", "client", request.as_payload()),),
            staged_confirmations=(
                StagedConfirmation(
                    request_id=request.request_id,
                    owner=descriptor.owner,
                    command_name=descriptor.name,
                    arguments=request.arguments,
                    ui_type=request.ui_type,
                    ui_data=request.ui_data,
                    expected_state_version=request.expected_state_version,
                ),
            ),
            root_action_id=plan.root_action_id,
            initial_root_budget=plan.initial_root_budget,
        )

    def _commit_plugin_outcome(
        self,
        plan: CommandPlan,
        context: ToolContext,
        outcome: CommandInvocationOutcome,
        *,
        leading_events: Sequence[EventDraft] = (),
    ) -> tuple[bool, Sequence[StagedCancellation]]:
        descriptor = plan.descriptor
        session_id = plan.session.session_id
        latest = self._host.store.session(session_id)
        completion = command_completion_event(self._host.workspace, descriptor.name, descriptor.owner, context, outcome)
        staged = outcome.staged
        self._host.commit_pipeline.commit_public_staged(
            session_id,
            run_id=latest.run_id or plan.context.run_id,
            status=latest.status,
            events=(*leading_events, *staged.events, completion),
            staged_state=staged.state,
            staged_continuations=staged.continuations,
            staged_cancellations=staged.cancellations,
            staged_budgets=staged.budget_updates(default_owner=descriptor.owner),
            observer_receipts=staged.observer_receipts,
            root_action_id=plan.root_action_id,
            initial_root_budget=plan.initial_root_budget,
        )
        return bool(self._host.auto_drain and staged.continuations), staged.cancellations

    def _post_commit_effects(
        self,
        plan: CommandPlan,
        *,
        should_drain: bool,
        cancellations: Sequence[StagedCancellation],
    ) -> None:
        session_id = plan.session.session_id
        if should_drain:
            latest = self._host.store.session(session_id)
            if self._host.admits_fresh_work(latest):
                self._host.drain_continuations(session_id)
        if cancellations:
            self._host.owner_cancel_claimed_work(
                session_id,
                cancellations,
                f"owner {plan.descriptor.owner} cancelled its durable work",
            )

    def command_catalog(self) -> CommandCatalog:
        """Command catalog captured together with the revision that admits it.

        Descriptor list and revision come from ONE immutable snapshot, so a client can
        bind a later action to exactly the generation it displayed.
        """
        self._host.ensure_open()
        snapshot = self._host.snapshot
        if snapshot is None:
            raise RuntimeError("engine is closed")
        return CommandCatalog(
            revision_id=snapshot.revision_id,
            commands=snapshot.commands,
            plugins=_plugin_catalog_entries(snapshot),
        )

    def command_help(self, name: str | None = None) -> CommandResult:
        """Reserved help command: the attached revision's command catalog with usage.

        With a canonical ``name``, the single matching descriptor's detail projection.
        """
        catalog = self.command_catalog()
        if name is not None:
            descriptor = next((entry for entry in catalog.commands if entry.name == name), None)
            if descriptor is None:
                suggestions = sorted(entry.name for entry in catalog.commands if name.casefold() in entry.name.casefold())[:5]
                hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
                return CommandResult(
                    status="error",
                    error=f"Unknown command '{name}'.{hint}",
                    data={"revision_id": catalog.revision_id},
                )
            return CommandResult(
                status="ok",
                output="\n".join(command_detail_lines(descriptor)),
                data={"revision_id": catalog.revision_id, "command": descriptor.as_payload()},
            )
        lines = ["Available commands:"]
        for group, entries in grouped_help_entries(catalog.commands):
            lines.append("")
            lines.append(f"{group}:")
            for entry in entries:
                lines.append(f"  {'  ' * (entry.depth - 1)}{entry.usage} — {entry.description}")
        return CommandResult(status="ok", output="\n".join(lines), data=catalog.as_payload())

    @contextmanager
    def command_abort(self, context: ToolContext) -> Generator[ToolContext]:
        # Commands may run alongside a turn and other commands: each owns its signal.
        self._host.ensure_open()
        abort = Cancellation()
        self._host.cancellations.register_command(context.session_id, context.invocation_id, abort)
        try:
            yield replace(context, abort_signal=abort)
        finally:
            self._host.cancellations.unregister_command(context.session_id, context.invocation_id)

    def command_input(
        self, session_id: str, name: str, *, expected_revision: str, arguments: Mapping[str, object] | None = None
    ) -> CommandInputSnapshot:
        """Render optional plugin-owned input; never execute the command to discover values."""
        self._host.ensure_open()
        session = self._host.session(session_id)
        with self._host.dispatch("command_input") as snapshot:
            if expected_revision != snapshot.revision_id:
                raise StaleRevision("displayed catalog revision is stale; refresh the catalog", expected_revision, snapshot.revision_id)
            context = ToolContext(
                workspace=self._host.workspace,
                session_id=session_id,
                run_id=session.run_id or "",
                invocation_id=uuid4().hex,
                revision_id=snapshot.revision_id,
                actor="user",
            )
            presentation = snapshot.plugin_runtime.prepare_command_input(name, context=context, arguments=arguments)
            return CommandInputSnapshot(revision_id=snapshot.revision_id, presentation=presentation)

    def invoke_command(
        self,
        session_id: str,
        name: str,
        arguments: Mapping[str, object],
        *,
        expected_revision: str,
    ) -> CommandResult:
        """Capture one command plan and delegate its governed invocation to this runtime.

        Catalog resolution, session truth, invocation identity, and the reserved
        reload command stay at this entrypoint; policy checks, dispatch,
        confirmation staging, and the atomic public commit belong to the runtime.
        `expected_revision` is required and must be the revision the client
        displayed: a command advertised by one generation is never silently
        executed by another.
        """
        self._host.ensure_open()
        self._host.check_expected_revision(expected_revision)
        session = self._host.session(session_id)
        session.require_unarchived()

        with bind_log_context(session_id=session_id, revision_id=expected_revision, run_id=session.run_id):
            # Core reserved commands dispatch through the advertised typed contract.
            if name == RELOAD_COMMAND.name:
                try:
                    with self._host.session_lock(session_id, blocking=False):
                        self._host.check_expected_revision(expected_revision)
                        return self._invoke_reload_command(session_id, arguments)
                except StoreConflict as exc:
                    return CommandResult(status="error", error=str(exc))

            snapshot = self._host.snapshot
            descriptor = snapshot.command_of(name) if snapshot is not None else None
            if snapshot is None or descriptor is None:
                raise ValueError(f"Unknown command: {name}")
            read_only = self._host.session_read_only(session_id)
            core_command = descriptor.owner == "core"
            root_action_id: str | None = None
            initial_root_budget: int | None = None
            origin_visible_tools: tuple[str, ...] | None = None
            if not core_command:
                root_action_id, initial_root_budget = self._host.capture_root_authorization(session)
                origin_visible_tools = self._host.governance.visible_tool_names_for_session(session_id, snapshot)
            plan = CommandPlan(
                descriptor=descriptor,
                arguments=arguments,
                expected_revision=expected_revision,
                effects=frozenset(descriptor.effects),
                read_only=read_only,
                session=session,
                root_action_id=root_action_id,
                initial_root_budget=initial_root_budget,
                context=ToolContext(
                    workspace=self._host.workspace,
                    session_id=session_id,
                    run_id=session.run_id or uuid4().hex,
                    invocation_id=uuid4().hex,
                    revision_id=self._host.revision_id,
                    actor="client",
                    logical_turn=uuid4().hex,
                    root_action_id=root_action_id,
                    initial_root_budget=initial_root_budget,
                    origin_visible_tools=origin_visible_tools,
                    origin_readonly=None if core_command else read_only,
                ),
            )
            return self.invoke(plan)

    def _invoke_reload_command(self, session_id: str, arguments: Mapping[str, object]) -> CommandResult:
        """Reserved core command: activate the configured sources on explicit user request."""
        try:
            NoArguments.model_validate(json_wire_object(arguments))
        except ValidationError as exc:
            detail = exc.errors(include_url=False)[0].get("msg", "invalid value")
            return CommandResult(status="error", error=f"Command arguments failed schema: {detail}")
        reload_manager = self._host.reload_manager
        if reload_manager is None:
            return CommandResult(status="error", error="capability activation is unavailable")
        if self._host.config.policy.read_only:
            return CommandResult(status="error", error="read-only policy denies capability activation")
        session = self._host.session(session_id)
        if session.status not in {
            SessionStatus.IDLE,
            SessionStatus.COMPLETED,
            SessionStatus.FAILED,
            SessionStatus.INTERRUPTED,
        }:
            return CommandResult(
                status="error",
                error=f"session {session_id} is busy ({session.status.value}); activation requires an idle session",
            )
        return reload_manager.apply(session)

    def plugin_views(
        self,
        session_id: str,
    ) -> ViewsSnapshot:
        """Render declarative views contributed by admitted plugins for the session.

        The whole set renders under ONE captured generation and carries that revision,
        so a late view from an older revision is never relabelled with the new one.
        """
        self._host.ensure_open()
        session = self._host.session(session_id)
        with self._host.dispatch("views") as snapshot:
            views: list[PluginViewDescriptor] = []
            for view_name in snapshot.plugin_runtime.views:
                try:
                    v = snapshot.plugin_runtime.render_view(session_id, view_name, run_id=session.run_id or "")
                    views.append(v)
                except Exception as exc:
                    name, owner = snapshot.plugin_runtime.view_identity(view_name)
                    views.append(
                        PluginViewDescriptor(
                            owner=owner,
                            name=name,
                            title=f"{view_name} (error)",
                            view_type="notice",
                            data={"message": f"View {view_name} failed: {type(exc).__name__}", "level": "error"},
                        )
                    )
            return ViewsSnapshot(revision_id=snapshot.revision_id, views=tuple(views))
