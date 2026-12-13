"""Session usage, budget admission and traces over committed events."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ...sdk.services import SessionUsageReport
from ...sdk.trace import SessionTraceReport
from ..budget import BudgetBlock, budget_block
from ..storage.store import SessionRecord, SqliteStore


class UsageProjectorPort(Protocol):
    """The product-layer usage projection the core reads through."""

    def report(self, session: SessionRecord, *, since_sequence: int = 0, until_sequence: int | None = None) -> SessionUsageReport: ...


class TraceProjectorPort(Protocol):
    """The product-layer trace projection the core reads through."""

    def report(
        self,
        session: SessionRecord,
        *,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        include_children: bool = True,
    ) -> SessionTraceReport: ...


class ReportHost(Protocol):
    @property
    def store(self) -> SqliteStore: ...

    def session(self, session_id: str) -> SessionRecord: ...


@dataclass(frozen=True, slots=True)
class SessionReports:
    host: ReportHost
    usage_projector: UsageProjectorPort
    trace_projector: TraceProjectorPort

    def usage(self, session_id: str, since_sequence: int = 0, until_sequence: int | None = None) -> SessionUsageReport:
        return self.usage_projector.report(self.host.session(session_id), since_sequence=since_sequence, until_sequence=until_sequence)

    def trace(
        self,
        session_id: str,
        since_sequence: int = 0,
        until_sequence: int | None = None,
        include_children: bool = True,
    ) -> SessionTraceReport:
        return self.trace_projector.report(
            self.host.session(session_id), since_sequence=since_sequence, until_sequence=until_sequence, include_children=include_children
        )

    def budget_block(self, session: SessionRecord) -> BudgetBlock | None:
        """Check each owner in order, sharing reports for identical usage windows."""
        reports: dict[int, SessionUsageReport] = {}
        for budget in self.host.store.session_budgets(session.session_id):
            start = budget.since_sequence
            if start not in reports:
                reports[start] = self.usage_projector.report(session, since_sequence=start)
            if block := budget_block(reports[start], budget):
                return block
        return None
