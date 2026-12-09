"""Read-only state maintenance plans exposed by session clients."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum

from pydantic import TypeAdapter

from ._client_common import _decode


class PruneBlockerKind(StrEnum):
    BRANCH_MEMBER = "branch_member"
    CHECKPOINT = "checkpoint"
    CONFIRMATION = "confirmation"
    CONTINUATION = "continuation"
    BACKGROUND_ACTION = "background_action"
    WAKEUP = "wakeup"
    REWIND_SOURCE = "rewind_source"
    CHILD_BINDING = "child_binding"
    CHILD_SESSION = "child_session"
    PERSISTED_REFERENCE = "persisted_reference"
    STATE_FILE_REFERENCE = "state_file_reference"


@dataclass(frozen=True, slots=True)
class PruneBlocker:
    kind: PruneBlockerKind
    session_id: str | None
    reference_id: str | None
    state_file: str | None = None


@dataclass(frozen=True, slots=True)
class PrunePlan:
    session_id: str
    archived_at: int
    session_count: int
    event_count: int
    event_payload_bytes: int
    known_blockers: tuple[PruneBlocker, ...]

    def as_payload(self) -> dict[str, object]:
        return asdict(self)

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> PrunePlan:
        return _decode(_PRUNE_PLAN_ADAPTER, payload, "prune plan")


_PRUNE_PLAN_ADAPTER: TypeAdapter[PrunePlan] = TypeAdapter(PrunePlan)


@dataclass(frozen=True, slots=True)
class ArtifactGarbage:
    sha256: str
    files: int
    bytes: int


@dataclass(frozen=True, slots=True)
class SpoolGarbage:
    process_id: str
    files: int
    bytes: int


@dataclass(frozen=True, slots=True)
class StateGcPlan:
    artifacts: tuple[ArtifactGarbage, ...] = ()
    applied: bool = False
    process_spool: tuple[SpoolGarbage, ...] = ()

    def as_payload(self) -> dict[str, object]:
        return asdict(self)

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> StateGcPlan:
        return _decode(_STATE_GC_PLAN_ADAPTER, payload, "state garbage collection plan")


_STATE_GC_PLAN_ADAPTER: TypeAdapter[StateGcPlan] = TypeAdapter(StateGcPlan)
