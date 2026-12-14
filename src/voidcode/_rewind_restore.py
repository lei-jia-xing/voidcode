"""The one rewind-plus-file-restore choreography shared by CLI and TUI.

Rewinding forks the session; restoring workspace files then invokes the
snapshots plugin's restore command on the new session and auto-confirms it
(the caller's explicit restore request is the consent). That sequence used to
be hand-copied in the CLI and TUI operation layers with divergent revision
sources and error mapping — clients knew about child-cut extraction and
confirmation plumbing. Here it exists once, over the ``SessionClient``
surface both arms already implement; ``core_rewind_client`` adapts a direct
``Core`` (whose method names differ: ``rewind_session``/``confirm_action``)
to that same surface for the CLI.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from .sdk._client_rewind_models import RewindReceipt
from .sdk.commands import CommandCatalog, CommandResult, ConfirmationRequest

if TYPE_CHECKING:
    from .core.engine import Core

#: The bundled plugin command that applies tracked-file restore. Product-layer
#: knowledge (core stays plugin-name free); a missing command is a visible
#: pre-rewind refusal, never a post-fork surprise.
SNAPSHOTS_RESTORE_COMMAND = "snapshots.restore"


class _RewindRestoreClient(Protocol):
    """The ``SessionClient`` slice the choreography needs."""

    def command_catalog(self) -> CommandCatalog: ...

    def rewind(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
        new_session_id: str | None = None,
        cancel_active: bool = True,
        carry_summary: bool = False,
        branch_summary: str | None = None,
    ) -> RewindReceipt: ...

    def invoke_command(
        self,
        session_id: str,
        name: str,
        arguments: Mapping[str, object] | None = None,
        expected_revision: str = "",
    ) -> CommandResult: ...

    def confirm(
        self,
        session_id: str,
        request_id: str,
        decision: Literal["allow", "deny"],
        expected_revision: str = "",
    ) -> CommandResult: ...


@dataclass(frozen=True, slots=True)
class RewindRestoreOutcome:
    """One rewind and its optional file-restore settlement.

    ``restore_result`` is the final invoke/confirm result when restore ran;
    ``restore_error`` carries an invoke/confirm exception instead — a restore
    failure never rewrites the fact that the rewind itself committed.
    """

    receipt: RewindReceipt
    restore_result: CommandResult | None = None
    restore_error: str | None = None


def rewind_with_file_restore(
    client: _RewindRestoreClient,
    *,
    session_id: str,
    before_sequence: int | None = None,
    through_sequence: int | None = None,
    new_session_id: str | None = None,
    cancel_active: bool = True,
    carry_summary: bool = False,
    branch_summary: str | None = None,
    restore_files: bool = False,
    include_conflicts: bool = False,
    on_confirmation_preview: Callable[[ConfirmationRequest], None] | None = None,
) -> RewindRestoreOutcome:
    """Rewind one session and optionally restore its tracked workspace files.

    Availability is checked against the current catalog before the fork, and
    that same catalog revision authorizes the restore invoke/confirm — the
    revision a rewind forks within does not change underneath the call.
    """
    catalog = client.command_catalog()
    if restore_files and not any(cmd.name == SNAPSHOTS_RESTORE_COMMAND for cmd in catalog.commands):
        raise ValueError("snapshots.restore command unavailable: enable the snapshots plugin to restore workspace files")
    receipt = client.rewind(
        session_id,
        before_sequence=before_sequence,
        through_sequence=through_sequence,
        new_session_id=new_session_id,
        cancel_active=cancel_active,
        carry_summary=carry_summary,
        branch_summary=branch_summary,
    )
    if not restore_files:
        return RewindRestoreOutcome(receipt=receipt)
    child_cuts = {child.source_child_id: child.through_sequence for child in receipt.effects.forked_children} if receipt.effects is not None else {}
    try:
        result = client.invoke_command(
            receipt.session.session_id,
            SNAPSHOTS_RESTORE_COMMAND,
            {
                "source_session_id": receipt.source_session_id,
                "through_sequence": receipt.through_sequence,
                "include_conflicts": include_conflicts,
                **({"child_cuts": child_cuts} if child_cuts else {}),
            },
            expected_revision=catalog.revision_id,
        )
        if result.status == "pending_confirmation" and result.confirmation is not None:
            if on_confirmation_preview is not None:
                on_confirmation_preview(result.confirmation)
            result = client.confirm(
                receipt.session.session_id,
                result.confirmation.request_id,
                "allow",
                expected_revision=catalog.revision_id,
            )
    except Exception as exc:
        return RewindRestoreOutcome(receipt=receipt, restore_error=str(exc))
    return RewindRestoreOutcome(receipt=receipt, restore_result=result)


class _CoreRewindClient:
    """Adapt a direct ``Core`` to the client surface (CLI dispatch owns a core)."""

    def __init__(self, core: Core) -> None:
        self._core = core

    def command_catalog(self) -> CommandCatalog:
        return self._core.command_catalog()

    def rewind(
        self,
        session_id: str,
        *,
        before_sequence: int | None = None,
        through_sequence: int | None = None,
        new_session_id: str | None = None,
        cancel_active: bool = True,
        carry_summary: bool = False,
        branch_summary: str | None = None,
    ) -> RewindReceipt:
        from .projections.rewind import prepare_branch_summary

        effective_summary = prepare_branch_summary(
            self._core,
            session_id,
            before_sequence=before_sequence,
            through_sequence=through_sequence,
            carry_summary=carry_summary,
            branch_summary=branch_summary,
        )
        return self._core.rewind_session(
            session_id,
            before_sequence=before_sequence,
            through_sequence=through_sequence,
            new_session_id=new_session_id,
            cancel_active=cancel_active,
            branch_summary=effective_summary,
        )

    def invoke_command(
        self,
        session_id: str,
        name: str,
        arguments: object = None,
        expected_revision: str = "",
    ) -> CommandResult:
        from collections.abc import Mapping

        if arguments is not None and not isinstance(arguments, Mapping):
            raise ValueError("arguments must be an object")
        return self._core.invoke_command(session_id, name, dict(arguments or {}), expected_revision=expected_revision)

    def confirm(
        self,
        session_id: str,
        request_id: str,
        decision: str,
        expected_revision: str = "",
    ) -> CommandResult:
        if decision not in ("allow", "deny"):
            raise ValueError("decision must be 'allow' or 'deny'")
        return self._core.confirm_action(session_id, request_id, decision, expected_revision=expected_revision)


def core_rewind_client(core: Core) -> _RewindRestoreClient:
    """The CLI's direct core, seen through the session-client surface."""
    return _CoreRewindClient(core)
