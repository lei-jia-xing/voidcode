"""Session stream frames and their wire models."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from ._client_common import SessionRow, StreamEvent, _decode
from .json_values import own_json_object
from .services import SessionUsageReport
from .transcript import TranscriptEntryWire

DEFAULT_HEAD_TAIL_LIMIT: Final[int] = 200


@dataclass(frozen=True, slots=True)
class HeadHydration:
    """Summary metadata when a stream ``HeadFrame`` begins past sequence 0 via ``tail_limit``."""

    through_sequence: int
    skipped_events: int = 0
    prefix_usage: SessionUsageReport | None = None
    latest_input_tokens: int | None = None
    latest_output_tps: float | None = None
    recent_prompts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.through_sequence) is not int or self.through_sequence < 0:
            raise ValueError("head hydration through_sequence must be a non-negative integer")
        if type(self.skipped_events) is not int or self.skipped_events < 0:
            raise ValueError("head hydration skipped_events must be a non-negative integer")
        if self.latest_input_tokens is not None and (type(self.latest_input_tokens) is not int or self.latest_input_tokens < 0):
            raise ValueError("head hydration latest_input_tokens must be a non-negative integer or null")
        if self.latest_output_tps is not None:
            if (
                isinstance(self.latest_output_tps, bool)
                or not isinstance(self.latest_output_tps, (int, float))
                or not math.isfinite(self.latest_output_tps)
                or self.latest_output_tps < 0.0
            ):
                raise ValueError("head hydration latest_output_tps must be a finite non-negative number or null")
            object.__setattr__(self, "latest_output_tps", float(self.latest_output_tps))
        prompts = tuple(self.recent_prompts)
        if any(not isinstance(item, str) or not item.strip() for item in prompts):
            raise ValueError("head hydration recent_prompts must hold non-empty text strings")
        object.__setattr__(self, "recent_prompts", prompts)

    def as_payload(self) -> dict[str, object]:
        return {
            "through_sequence": self.through_sequence,
            "skipped_events": self.skipped_events,
            "prefix_usage": None if self.prefix_usage is None else self.prefix_usage.as_payload(),
            "latest_input_tokens": self.latest_input_tokens,
            "latest_output_tps": self.latest_output_tps,
            "recent_prompts": list(self.recent_prompts),
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> HeadHydration:
        if not isinstance(payload, Mapping):
            raise ValueError("head hydration payload must be an object")
        raw_obj = own_json_object(payload)
        allowed = {"through_sequence", "skipped_events", "prefix_usage", "latest_input_tokens", "latest_output_tps", "recent_prompts"}
        unknown = sorted(set(raw_obj) - allowed)
        if unknown:
            raise ValueError(f"head hydration contains unknown field(s): {', '.join(unknown)}")
        if "through_sequence" not in raw_obj:
            raise ValueError("head hydration is missing required field 'through_sequence'")
        raw_usage = raw_obj.get("prefix_usage")
        usage: SessionUsageReport | None = None
        if raw_usage is not None:
            if not isinstance(raw_usage, Mapping):
                raise ValueError("head hydration prefix_usage must be an object or null")
            usage = SessionUsageReport.from_payload(raw_usage)
        raw_prompts = raw_obj.get("recent_prompts", ())
        if not isinstance(raw_prompts, (list, tuple)) or not all(isinstance(p, str) for p in raw_prompts):
            raise ValueError("head hydration recent_prompts must be a list of strings")
        raw_through = raw_obj["through_sequence"]
        raw_skipped = raw_obj.get("skipped_events", 0)
        raw_in = raw_obj.get("latest_input_tokens")
        raw_tps = raw_obj.get("latest_output_tps")
        if type(raw_through) is not int or type(raw_skipped) is not int:
            raise ValueError("head hydration through_sequence and skipped_events must be integers")
        if raw_in is not None and type(raw_in) is not int:
            raise ValueError("head hydration latest_input_tokens must be an integer or null")
        if raw_tps is not None and (isinstance(raw_tps, bool) or not isinstance(raw_tps, (int, float))):
            raise ValueError("head hydration latest_output_tps must be a number or null")
        return HeadHydration(
            through_sequence=raw_through,
            skipped_events=raw_skipped,
            prefix_usage=usage,
            latest_input_tokens=raw_in,
            latest_output_tps=None if raw_tps is None else float(raw_tps),
            recent_prompts=tuple(raw_prompts),
        )


@dataclass(frozen=True, slots=True)
class HeadFrame:
    """First frame of every stream: the session record plus replayed backlog."""

    session: SessionRow
    events: tuple[StreamEvent, ...]
    hydration: HeadHydration | None = None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> HeadFrame:
        if not isinstance(payload, Mapping):
            raise ValueError("head frame payload must be an object")
        raw_events = payload.get("events")
        if not isinstance(raw_events, (list, tuple)):
            raise ValueError("head frame must carry an events array")
        raw_session = payload.get("session")
        if not isinstance(raw_session, Mapping):
            raise ValueError("head frame must carry a session object")
        raw_hydration = payload.get("hydration")
        if raw_hydration is not None and not isinstance(raw_hydration, Mapping):
            raise ValueError("head frame hydration must be an object or null")
        hydration = None if raw_hydration is None else HeadHydration.from_payload(raw_hydration)
        return HeadFrame(
            session=SessionRow.from_payload(raw_session),
            events=tuple(StreamEvent.from_payload(item) for item in raw_events),
            hydration=hydration,
        )


@dataclass(frozen=True, slots=True)
class EventFrame:
    """One live event on a follow stream."""

    session_id: str
    event: StreamEvent

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> EventFrame:
        if not isinstance(payload, Mapping):
            raise ValueError("event frame payload must be an object")
        raw_event = payload.get("event")
        if not isinstance(raw_event, Mapping):
            raise ValueError("event frame must carry an event object")
        raw_session = payload.get("session_id")
        if not isinstance(raw_session, str):
            raise ValueError("event frame must carry a session_id")
        return EventFrame(session_id=raw_session, event=StreamEvent.from_payload(raw_event))


@dataclass(frozen=True, slots=True)
class ErrorFrame:
    """One terminal stream failure; the stream ends after it."""

    session_id: str
    error: str

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> ErrorFrame:
        return _decode(_ERROR_FRAME_ADAPTER, payload, "error frame")


_ERROR_FRAME_ADAPTER: TypeAdapter[ErrorFrame] = TypeAdapter(ErrorFrame)


@dataclass(frozen=True, slots=True)
class RestartFrame:
    """Upgrade-drain watermark; the client reconnects from its own applied cursor."""

    session_id: str
    cursor: int

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> RestartFrame:
        return _decode(_RESTART_ADAPTER, payload, "restart frame")


_RESTART_ADAPTER: TypeAdapter[RestartFrame] = TypeAdapter(RestartFrame)


type SessionFrame = HeadFrame | EventFrame | ErrorFrame | RestartFrame


def parse_session_frame(payload: Mapping[str, object]) -> SessionFrame:
    """Decode one raw session event frame into its typed variant, failing visibly."""
    if not isinstance(payload, Mapping):
        raise ValueError("session event frame must be an object")
    if "events" in payload or "session" in payload:
        return HeadFrame.from_payload(payload)
    kind = payload.get("kind")
    body = {key: value for key, value in payload.items() if key != "kind"}
    if kind == "event":
        return EventFrame.from_payload(body)
    if kind == "error":
        return ErrorFrame.from_payload(body)
    if kind == "server_restart":
        return RestartFrame.from_payload(body)
    raise ValueError(f"unknown session event frame kind: {kind!r}")


class ClientWireModel(BaseModel):
    """Strict wire-model base for the client-visible session event/OpenAPI schemas."""

    model_config = ConfigDict(extra="forbid", strict=True)


class StreamEventWire(ClientWireModel):
    """One stored session event as session event frames carry it; payload stays dynamic."""

    session_id: str
    sequence: int
    type: str
    run_id: str
    revision_id: str
    source: str
    actor: str
    payload: dict[str, Any]
    transcript: TranscriptEntryWire | None = None


class HeadHydrationWire(ClientWireModel):
    through_sequence: int
    skipped_events: int = 0
    prefix_usage: SessionUsageReport | None = None
    latest_input_tokens: int | None = None
    latest_output_tps: float | None = None
    recent_prompts: list[str] = Field(default_factory=list)


class HeadFrameWire(ClientWireModel):
    """First frame of every stream; head iff the frame carries events."""

    session: SessionRow
    events: list[StreamEventWire]
    hydration: HeadHydrationWire | None = None


class EventFrameWire(ClientWireModel):
    kind: Literal["event"]
    session_id: str
    event: StreamEventWire


class ErrorFrameWire(ClientWireModel):
    kind: Literal["error"]
    session_id: str
    error: str


class RestartFrameWire(ClientWireModel):
    kind: Literal["server_restart"]
    session_id: str
    cursor: int


SessionFrameWire = Annotated[HeadFrameWire | EventFrameWire | ErrorFrameWire | RestartFrameWire, Field(union_mode="left_to_right")]
