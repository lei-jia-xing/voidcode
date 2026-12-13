"""Session-scoped projection windows and read-only overlays."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Literal

from ...sdk.provider import ProviderReasoningEffort
from ...sdk.services import ActiveOverlayEntry, OverlayState
from ..events import EventType
from ..local_store import session_local_dir as _resolve_session_local_dir
from ._lease import ServiceLease


class SessionServices(ServiceLease):
    """Window projections, overlays, and the caller's read-only stance."""

    def project_window(self, *, covered_from_sequence: int, covered_to_sequence: int, replacement: str) -> None:
        lease = self._active_lease()
        self._check_hook("project_window")
        if lease.identity.internal_restricted:
            raise PermissionError("Cannot project a session window from a read-only service lease")
        if type(covered_from_sequence) is not int or type(covered_to_sequence) is not int:
            raise ValueError("projection boundaries must be integers")
        self._runtime.store_window_projection(lease, covered_from_sequence, covered_to_sequence, str(replacement))

    def window_projection(self) -> Mapping[str, object] | None:
        lease = self._active_lease()
        for event in reversed(lease.staging.events):
            if event.event_type == EventType.WINDOW_PROJECTED:
                return dict(event.payload)
        record = self._runtime.require_store().window_projection(lease.identity.session_id)
        return None if record is None else asdict(record)

    def set_overlay(
        self,
        tier: Literal["read-only"] = "read-only",
        *,
        model: str | None = None,
        reasoning_effort: ProviderReasoningEffort | None = None,
    ) -> None:
        lease = self._active_lease()
        self._check_hook("set_overlay")
        validated = OverlayState(tier=tier, model=model, reasoning_effort=reasoning_effort)
        if validated.model is not None:
            validator = self._runtime.validate_model_callback
            if validator is not None:
                validator(validated.model)
            else:
                provider_name, _sep, _model_name = validated.model.partition("/")
                if provider_name not in self._runtime.providers:
                    raise ValueError("overlay model must name a configured provider/model")
        self._runtime.require_store().set_session_overlay(
            lease.identity.session_id,
            lease.identity.owner,
            validated.tier,
            model=validated.model,
            reasoning_effort=validated.reasoning_effort,
        )

    def clear_overlay(self) -> bool:
        lease = self._active_lease()
        self._check_hook("clear_overlay")
        return self._runtime.require_store().clear_session_overlay(lease.identity.session_id, lease.identity.owner)

    def overlay_active(self) -> bool:
        lease = self._active_lease()
        self._check_hook("overlay_active")
        return self._runtime.require_store().session_overlay(lease.identity.session_id, lease.identity.owner) is not None

    def overlay_state(self) -> OverlayState | None:
        lease = self._active_lease()
        self._check_hook("overlay_state")
        row = self._runtime.require_store().session_overlay_record(lease.identity.session_id, lease.identity.owner)
        if row is None:
            return None
        return OverlayState(tier=row.tier, model=row.model_override, reasoning_effort=row.reasoning_effort_override)

    def list_overlays(self) -> tuple[ActiveOverlayEntry, ...]:
        lease = self._active_lease()
        self._check_hook("list_overlays")
        rows = self._runtime.require_store().session_overlay_records(lease.identity.session_id)
        return tuple(
            ActiveOverlayEntry(
                owner=row.owner,
                tier=row.tier,
                model=row.model_override,
                reasoning_effort=row.reasoning_effort_override,
            )
            for row in rows
        )

    def session_read_only(self) -> bool:
        lease = self._active_lease()
        self._check_hook("session_read_only")
        callback = self._runtime.session_read_only_callback
        if callback is None:
            return bool(self._runtime.require_store().session_overlays(lease.identity.session_id))
        return callback(lease.identity.session_id)

    def session_local_dir(self, *, create: bool = False) -> Path:
        lease = self._active_lease()
        if create and lease.identity.hook:
            raise PermissionError("hook leases cannot create session local storage")
        local_root = self._runtime._local_root
        if local_root is None:
            raise RuntimeError("session local storage is unavailable")
        return _resolve_session_local_dir(local_root, lease.identity.session_id, create=create)
