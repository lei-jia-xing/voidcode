"""Session, run, resume, transcript, usage, follow-up, ask, and approval entry points.

Every method resolves session truth and revision eligibility before delegating to
the runtime component that owns the work. The lifecycle base supplies state,
locks, and the dispatch fence. Run/resume, rewind, reads, and follow-up clusters
live in the sibling ``_session_*`` mixins composed alongside this one.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from ...sdk._client_run_models import ApprovalPolicyRule
from ...sdk.services import ArtifactPage, PluginBudget
from ..storage.store import SessionRecord
from ._lifecycle import CoreLifecycle


class CoreSessions(CoreLifecycle):
    """Approval-policy entry points and thin session delegates."""

    def has_approval_policy(
        self,
        session_id: str,
        tool_name: str,
        arguments: Mapping[str, object],
        *,
        definition_digest: str = "",
        target_id: str = "",
    ) -> bool:
        for policy in self.store.approval_policies(session_id):
            if policy.tool_name not in ("*", tool_name):
                continue
            if policy.definition_digest and policy.definition_digest != definition_digest:
                continue
            if policy.target_id and policy.target_id != target_id:
                continue
            if policy.pattern is None:
                return True
            path = arguments.get("path")
            if isinstance(path, str) and (path.startswith(policy.pattern) or path == policy.pattern):
                return True
            command = arguments.get("command")
            if isinstance(command, str) and (command.startswith(policy.pattern) or command == policy.pattern):
                return True
            for val in arguments.values():
                if isinstance(val, str) and (val.startswith(policy.pattern) or val == policy.pattern):
                    return True
        return False

    def list_approval_policies(self, session_id: str) -> list[ApprovalPolicyRule]:
        self.session(session_id)
        return [
            ApprovalPolicyRule(
                rule_id=record.rule_id,
                tool_name=record.tool_name,
                pattern=record.pattern,
                created_at=record.created_at,
            )
            for record in self.store.approval_policies(session_id)
        ]

    def revoke_approval_policy(self, session_id: str, rule_id: str) -> bool:
        with self._session_lock(session_id):
            self.session(session_id).require_unarchived()
            revoked = self.store.revoke_approval_policy(session_id, rule_id, revision_id=self.revision_id)
            if revoked:
                self.notify_commit()
            return revoked

    def session_budgets(self, session_id: str) -> Sequence[PluginBudget]:
        return self.store.session_budgets(session_id)

    def cancel_pending_continuations(self, session_id: str, reason: str) -> None:
        self.store.cancel_pending_continuations(session_id, reason)

    def artifact_page(self, digest: str, offset: int, limit: int) -> ArtifactPage:
        return self._projection.page(digest, offset, limit)

    def create_session_row(self, session_id: str) -> SessionRecord:
        return self._create_session_row(session_id)
