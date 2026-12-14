"""Client rewind-point, causal cascade effect summary, plan, and fork receipt models."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from pydantic import TypeAdapter

from ._client_common import SessionRow, _decode
from .provider import ImageAttachment


@dataclass(frozen=True, slots=True)
class RewindPoint:
    """One committed user turn where a session may fork backward."""

    sequence: int
    through_sequence: int
    turn_index: int
    prompt: str
    images: tuple[ImageAttachment, ...] = ()

    def __post_init__(self) -> None:
        if type(self.sequence) is not int or self.sequence < 1:
            raise ValueError("rewind point sequence must be an integer >= 1")
        if type(self.through_sequence) is not int or self.through_sequence != self.sequence - 1:
            raise ValueError("rewind point through_sequence must equal sequence - 1")
        if type(self.turn_index) is not int or self.turn_index < 1:
            raise ValueError("rewind point turn_index must be an integer >= 1")
        if not isinstance(self.prompt, str):
            raise ValueError("rewind point prompt must be a string")
        object.__setattr__(self, "images", tuple(self.images))

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "sequence": self.sequence,
            "through_sequence": self.through_sequence,
            "turn_index": self.turn_index,
            "prompt": self.prompt,
        }
        if self.images:
            payload["images"] = [image.as_payload() for image in self.images]
        return payload

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RewindPoint:
        return _decode(_REWIND_POINT_ADAPTER, payload, "rewind point")


_REWIND_POINT_ADAPTER: TypeAdapter[RewindPoint] = TypeAdapter(RewindPoint)


@dataclass(frozen=True, slots=True)
class ForkedChildReceipt:
    """One surviving delegated child session cascaded alongside its rewound parent."""

    logical_child_id: str
    physical_child_id: str
    source_child_id: str
    parent_session_id: str
    through_sequence: int
    status: str

    def __post_init__(self) -> None:
        for name in ("logical_child_id", "physical_child_id", "source_child_id", "parent_session_id", "status"):
            val = getattr(self, name)
            if not isinstance(val, str) or not val:
                raise ValueError(f"forked child {name} must be a non-empty string")
        if type(self.through_sequence) is not int or self.through_sequence < 0:
            raise ValueError("forked child through_sequence must be an integer >= 0")

    def as_payload(self) -> dict[str, object]:
        return {
            "logical_child_id": self.logical_child_id,
            "physical_child_id": self.physical_child_id,
            "source_child_id": self.source_child_id,
            "parent_session_id": self.parent_session_id,
            "through_sequence": self.through_sequence,
            "status": self.status,
        }


@dataclass(frozen=True, slots=True)
class RewindStateAction:
    """Disposition of one session-scoped plugin state snapshot across a rewind fork."""

    owner: str
    action: Literal["restored", "transformed", "omitted"]
    session_id: str
    version: int | None = None

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "owner": self.owner,
            "action": self.action,
            "session_id": self.session_id,
        }
        if self.version is not None:
            payload["version"] = self.version
        return payload


@dataclass(frozen=True, slots=True)
class IrreversibleEffectSummary:
    """Committed external execution or network effects occurring past the rewind cut."""

    session_id: str
    tool_name: str
    effects: tuple[str, ...]
    count: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "effects", tuple(self.effects))

    def as_payload(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "tool_name": self.tool_name,
            "effects": list(self.effects),
            "count": self.count,
        }


@dataclass(frozen=True, slots=True)
class RewindEffectSummary:
    """Managed effect breakdown for a rewind plan or committed derived-session fork."""

    forked_children: tuple[ForkedChildReceipt, ...] = ()
    pruned_children: tuple[str, ...] = ()
    cancelled_children: tuple[str, ...] = ()
    cancelled_processes: tuple[str, ...] = ()
    state_actions: tuple[RewindStateAction, ...] = ()
    irreversible_effects: tuple[IrreversibleEffectSummary, ...] = ()
    external_reads: tuple[IrreversibleEffectSummary, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "forked_children", tuple(self.forked_children))
        object.__setattr__(self, "pruned_children", tuple(self.pruned_children))
        object.__setattr__(self, "cancelled_children", tuple(self.cancelled_children))
        object.__setattr__(self, "cancelled_processes", tuple(self.cancelled_processes))
        object.__setattr__(self, "state_actions", tuple(self.state_actions))
        object.__setattr__(self, "irreversible_effects", tuple(self.irreversible_effects))
        object.__setattr__(self, "external_reads", tuple(self.external_reads))

    def has_side_effects(self) -> bool:
        return bool(
            self.forked_children
            or self.pruned_children
            or self.cancelled_children
            or self.cancelled_processes
            or self.state_actions
            or self.irreversible_effects
        )

    def as_payload(self) -> dict[str, object]:
        return {
            "forked_children": [child.as_payload() for child in self.forked_children],
            "pruned_children": list(self.pruned_children),
            "cancelled_children": list(self.cancelled_children),
            "cancelled_processes": list(self.cancelled_processes),
            "state_actions": [action.as_payload() for action in self.state_actions],
            "irreversible_effects": [item.as_payload() for item in self.irreversible_effects],
            "external_reads": [item.as_payload() for item in self.external_reads],
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RewindEffectSummary:
        return _decode(_REWIND_EFFECT_SUMMARY_ADAPTER, payload, "rewind effect summary")


_REWIND_EFFECT_SUMMARY_ADAPTER: TypeAdapter[RewindEffectSummary] = TypeAdapter(RewindEffectSummary)


@dataclass(frozen=True, slots=True)
class RewindPlanReceipt:
    """Read-only dry-run plan of conversation, subagent, state, and external effects for rewind."""

    session_id: str
    through_sequence: int
    rewound_user_sequence: int | None = None
    restored_prompt: str | None = None
    restored_images: tuple[ImageAttachment, ...] = ()
    effects: RewindEffectSummary = RewindEffectSummary()

    def __post_init__(self) -> None:
        if not isinstance(self.session_id, str) or not self.session_id:
            raise ValueError("rewind plan session_id must be a non-empty string")
        if type(self.through_sequence) is not int or self.through_sequence < 0:
            raise ValueError("rewind plan through_sequence must be an integer >= 0")
        object.__setattr__(self, "restored_images", tuple(self.restored_images))

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "session_id": self.session_id,
            "through_sequence": self.through_sequence,
            "rewound_user_sequence": self.rewound_user_sequence,
            "restored_prompt": self.restored_prompt,
            "effects": self.effects.as_payload(),
        }
        if self.restored_images:
            payload["restored_images"] = [image.as_payload() for image in self.restored_images]
        return payload

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RewindPlanReceipt:
        return _decode(_REWIND_PLAN_ADAPTER, payload, "rewind plan")


_REWIND_PLAN_ADAPTER: TypeAdapter[RewindPlanReceipt] = TypeAdapter(RewindPlanReceipt)


@dataclass(frozen=True, slots=True)
class RewindReceipt:
    """Durable derived-session fork created by rewinding a source session."""

    session: SessionRow
    source_session_id: str
    through_sequence: int
    rewound_user_sequence: int | None = None
    restored_prompt: str | None = None
    restored_images: tuple[ImageAttachment, ...] = ()
    effects: RewindEffectSummary | None = None
    branch_summary: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.source_session_id, str) or not self.source_session_id:
            raise ValueError("rewind receipt requires a non-empty source_session_id")
        if type(self.through_sequence) is not int or self.through_sequence < 0:
            raise ValueError("rewind receipt through_sequence must be an integer >= 0")
        if self.rewound_user_sequence is not None and (type(self.rewound_user_sequence) is not int or self.rewound_user_sequence < 1):
            raise ValueError("rewind receipt rewound_user_sequence must be an integer >= 1 or null")
        if self.restored_prompt is not None and not isinstance(self.restored_prompt, str):
            raise ValueError("rewind receipt restored_prompt must be a string or null")
        if self.branch_summary is not None and not isinstance(self.branch_summary, str):
            raise ValueError("rewind receipt branch_summary must be a string or null")
        object.__setattr__(self, "restored_images", tuple(self.restored_images))

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "session": self.session.as_payload(),
            "source_session_id": self.source_session_id,
            "through_sequence": self.through_sequence,
            "rewound_user_sequence": self.rewound_user_sequence,
            "restored_prompt": self.restored_prompt,
        }
        if self.restored_images:
            payload["restored_images"] = [image.as_payload() for image in self.restored_images]
        if self.effects is not None:
            payload["effects"] = self.effects.as_payload()
        if self.branch_summary is not None:
            payload["branch_summary"] = self.branch_summary
        return payload

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RewindReceipt:
        return _decode(_REWIND_RECEIPT_ADAPTER, payload, "rewind receipt")


_REWIND_RECEIPT_ADAPTER: TypeAdapter[RewindReceipt] = TypeAdapter(RewindReceipt)
