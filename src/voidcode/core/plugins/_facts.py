"""Deliver and page the same typed facts from committed events."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING
from uuid import uuid4

from voidcode.sdk.hooks import FactPage, PluginFact
from voidcode.sdk.invocation import ToolContext

from ..events import EventType
from ..facts import fact_for_event
from ..services import RuntimeServices
from ..storage.store import (
    EventDraft,
    StagedBudgetUpdate,
    StagedCancellation,
    StagedContinuationDraft,
    StagedStateUpdate,
)
from ._contracts import CallbackChanges
from ._dispatch import PluginDispatch

if TYPE_CHECKING:
    from . import PluginRuntime


class PluginFacts(PluginDispatch):
    def fact_page(self, session_id: str, after: int, limit: int) -> FactPage:
        store = self.require_store()
        source = store.events(session_id, after_sequence=after, limit=limit + 1)
        page = source[:limit]
        facts: list[PluginFact] = []
        for event in page:
            context = page
            if event.event_type in (EventType.MODEL_TURN, EventType.PROVIDER_INTERRUPTED):
                dispatch = event.payload.get("dispatch_sequence")
                if type(dispatch) is int and 0 < dispatch <= after:
                    context = store.events(session_id, after_sequence=dispatch - 1, limit=1)
            fact = fact_for_event(event, context)
            if fact is not None:
                facts.append(fact)
        return FactPage(tuple(facts), page[-1].sequence if page else after, len(source) > limit)

    def notify_fact(
        self: PluginRuntime,
        fact: PluginFact,
        *,
        owners: Sequence[str],
        root_action_id: str,
        initial_root_budget: int | None,
    ) -> CallbackChanges:
        """Deliver one fact to the registered owners selected by the receipt check."""
        all_state_updates: list[StagedStateUpdate] = []
        all_events: list[EventDraft] = []
        all_conts: list[StagedContinuationDraft] = []
        all_cancels: list[StagedCancellation] = []
        all_budgets: list[StagedBudgetUpdate] = []
        all_errors: list[dict[str, str]] = []

        for owner in owners:
            lease = self._open_lease(
                owner=owner,
                session_id=fact.session_id,
                run_id=fact.run_id,
                invocation_id=uuid4().hex,
                readonly=False,
                actor="plugin",
                root_action_id=root_action_id,
                initial_root_budget=initial_root_budget,
            )
            context = ToolContext(
                workspace=self.workspace,
                session_id=fact.session_id,
                run_id=fact.run_id,
                invocation_id=lease.identity.invocation_id,
                revision_id=fact.revision_id,
                actor="plugin",
                logical_turn=fact.logical_turn,
            )
            services = RuntimeServices(self, lease)
            try:
                for entry in self._observers:
                    if entry.owner != owner or fact.kind not in entry.kinds:
                        continue
                    try:
                        entry.callback(fact, context, services)
                    except Exception as exc:
                        # A raised observer callback invalidates every proposal it staged:
                        # truth (bill/fact) stays, its partial side effects do not.
                        all_errors.append({"owner": entry.owner, "error": f"{type(exc).__name__}: {exc}"})
                        break
                else:
                    frozen = self.freeze_staged(lease)
                    all_state_updates.extend(frozen.state)
                    all_events.extend(frozen.events)
                    all_conts.extend(frozen.continuations)
                    all_cancels.extend(frozen.cancellations)
                    all_budgets.extend(frozen.budget_updates(default_owner=lease.identity.owner))
                    continue
            finally:
                self._revoke_lease(lease)

        return CallbackChanges(
            staged_state=tuple(all_state_updates),
            staged_events=tuple(all_events),
            staged_continuations=tuple(all_conts),
            staged_cancellations=tuple(all_cancels),
            staged_budgets=tuple(all_budgets),
            errors=tuple(all_errors),
        )
