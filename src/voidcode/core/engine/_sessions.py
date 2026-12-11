"""Session, run, resume, transcript, usage, follow-up, ask, and approval entry points.

Every method resolves session truth and revision eligibility before delegating to
the runtime component that owns the work. The lifecycle base supplies state,
locks, and the dispatch fence. Run/resume, rewind, reads, and follow-up clusters
live in the sibling ``_session_*`` mixins composed alongside this one.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from ...sdk.client import (
    ApprovalPolicyRule,
)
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
        policies = self.store.approval_policies(session_id)
        for policy in policies:
            target_tool = policy.get("tool_name")
            if target_tool not in ("*", tool_name):
                continue
            policy_digest = policy.get("definition_digest")
            policy_target = policy.get("target_id")
            if isinstance(policy_digest, str) and policy_digest and policy_digest != definition_digest:
                continue
            if isinstance(policy_target, str) and policy_target and policy_target != target_id:
                continue
            pattern = policy.get("pattern")
            if pattern is None:
                return True
            pattern_str = str(pattern)
            path = arguments.get("path")
            if isinstance(path, str) and (path.startswith(pattern_str) or path == pattern_str):
                return True
            command = arguments.get("command")
            if isinstance(command, str) and (command.startswith(pattern_str) or command == pattern_str):
                return True
            for val in arguments.values():
                if isinstance(val, str) and (val.startswith(pattern_str) or val == pattern_str):
                    return True
        return False

    def list_approval_policies(self, session_id: str) -> list[ApprovalPolicyRule]:
        self.session(session_id)
        raw_list = self.store.approval_policies(session_id)
        res: list[ApprovalPolicyRule] = []
        for item in raw_list:
            raw_created = item.get("created_at")
            created_at = int(raw_created) if isinstance(raw_created, (int, float, str)) else 0
            res.append(
                ApprovalPolicyRule(
                    rule_id=str(item["rule_id"]),
                    tool_name=str(item["tool_name"]),
                    pattern=str(item["pattern"]) if item.get("pattern") is not None else None,
                    created_at=created_at,
                )
            )
        return res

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
