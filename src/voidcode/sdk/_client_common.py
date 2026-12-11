"""Shared client wire codecs, session rows, health status, and stream event models."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Final

from pydantic import Base64Bytes, BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from .codec import decode_payload as _decode
from .json_values import own_json_object
from .services import ArtifactPage, ArtifactReference
from .services.common import SHA256_PATTERN
from .transcript import TranscriptEntry

SESSION_ID_PATTERN: Final = r"^[^/\x00]+$"
SESSION_ID_MAX_LENGTH: Final = 128
type SessionId = Annotated[str, Field(min_length=1, max_length=SESSION_ID_MAX_LENGTH, pattern=SESSION_ID_PATTERN)]
_SESSION_ID_ADAPTER: TypeAdapter[SessionId] = TypeAdapter(SessionId)


def validated_session_id(value: str) -> str:
    """Validate the session token shared by CLI, RPC, local, and Core ingresses."""
    return _SESSION_ID_ADAPTER.validate_python(value)


class ArtifactPageWire(BaseModel):
    """JSON-RPC artifact page; ``data`` is base64 on the wire and bytes in Python."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    artifact: ArtifactReference
    offset: int = Field(ge=0)
    data: Base64Bytes
    eof: bool

    @field_validator("data", mode="before")
    @classmethod
    def validate_base64(cls, value: object) -> object:
        if not isinstance(value, str):
            raise ValueError("artifact page data must be a base64 string")
        try:
            base64.b64decode(value, validate=True)
        except (ValueError, TypeError) as exc:
            raise ValueError("artifact page data is not valid base64") from exc
        return value.encode("ascii")

    @model_validator(mode="after")
    def validate_page(self) -> ArtifactPageWire:
        reference = self.artifact
        if SHA256_PATTERN.fullmatch(reference.sha256) is None:
            raise ValueError("artifact page has an invalid sha256 digest")
        if type(reference.bytes) is not int or reference.bytes < 0:
            raise ValueError("artifact page has an invalid total byte count")
        end = self.offset + len(self.data)
        if self.data and end > reference.bytes:
            raise ValueError("artifact page exceeds the source byte range")
        if self.offset < reference.bytes and not self.data:
            raise ValueError("non-final artifact page must make positive progress")
        if self.eof is not (end >= reference.bytes):
            raise ValueError("artifact page eof does not match the source byte range")
        return self

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> ArtifactPageWire:
        return _decode(_ARTIFACT_PAGE_WIRE_ADAPTER, payload, "artifact page")

    @classmethod
    def from_page(cls, page: ArtifactPage) -> ArtifactPageWire:
        return cls(
            artifact=page.artifact,
            offset=page.offset,
            data=base64.b64encode(page.data).decode("ascii"),
            eof=page.eof,
        )

    def as_page(self) -> ArtifactPage:
        return ArtifactPage(artifact=self.artifact, offset=self.offset, data=bytes(self.data), eof=self.eof)


_ARTIFACT_PAGE_WIRE_ADAPTER: TypeAdapter[ArtifactPageWire] = TypeAdapter(ArtifactPageWire)


@dataclass(frozen=True, slots=True)
class SessionRow:
    """One workspace session as clients list it."""

    session_id: str
    workspace: str
    status: str
    active_revision_id: str
    run_id: str | None
    turn: int
    last_event_sequence: int
    summary: str | None = None
    created_at: int | None = None
    updated_at: int | None = None
    forked_from_session_id: str | None = None
    forked_through_sequence: int | None = None
    archived_at: int | None = None

    def __post_init__(self) -> None:
        for name in ("session_id", "workspace", "status", "active_revision_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"session row requires a non-empty {name}")
        for name in ("turn", "last_event_sequence"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"session row {name} must be a non-negative integer")
        for name in ("summary", "forked_from_session_id"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"session row {name} must be a string or null")
        for name in ("created_at", "updated_at", "forked_through_sequence", "archived_at"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"session row {name} must be a non-negative integer or null")

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> SessionRow:
        return _decode(_SESSION_ROW_ADAPTER, payload, "session")

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "session_id": self.session_id,
            "workspace": self.workspace,
            "status": self.status,
            "active_revision_id": self.active_revision_id,
            "run_id": self.run_id,
            "turn": self.turn,
            "last_event_sequence": self.last_event_sequence,
        }
        if self.summary is not None:
            payload["summary"] = self.summary
        if self.created_at is not None:
            payload["created_at"] = self.created_at
        if self.updated_at is not None:
            payload["updated_at"] = self.updated_at
        if self.forked_from_session_id is not None:
            payload["forked_from_session_id"] = self.forked_from_session_id
        if self.forked_through_sequence is not None:
            payload["forked_through_sequence"] = self.forked_through_sequence
        if self.archived_at is not None:
            payload["archived_at"] = self.archived_at
        return payload


_SESSION_ROW_ADAPTER: TypeAdapter[SessionRow] = TypeAdapter(SessionRow)


@dataclass(frozen=True, slots=True)
class HealthModel:
    """Admitted model identity plus supported thinking levels for the footer."""

    raw: str | None
    provider: str | None
    model: str | None
    reasoning_effort: str | None
    reasoning_levels: tuple[str, ...]
    context_window: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reasoning_levels", tuple(self.reasoning_levels))
        if self.context_window is not None and (type(self.context_window) is not int or self.context_window <= 0):
            raise ValueError("health model context_window must be a positive integer or null")

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> HealthModel:
        return _decode(_HEALTH_MODEL_ADAPTER, payload, "health model")


_HEALTH_MODEL_ADAPTER: TypeAdapter[HealthModel] = TypeAdapter(HealthModel)


@dataclass(frozen=True, slots=True)
class HealthStatus:
    """Core health and identity: the stable surface clients poll."""

    status: str
    stage: str
    pid: int
    workspace: str
    revision_id: str
    launch_protocol: int
    core_version: str
    generation: int
    active_upgrade: Mapping[str, object] | None
    model: HealthModel | None = None

    def __post_init__(self) -> None:
        for name in ("status", "stage", "workspace", "revision_id", "core_version"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"health status requires a non-empty {name}")
        for name in ("pid", "launch_protocol", "generation"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"health status {name} must be a non-negative integer")
        if self.active_upgrade is not None:
            object.__setattr__(self, "active_upgrade", own_json_object(self.active_upgrade))

    @property
    def fenced(self) -> bool:
        """Whether business writes are refused while an upgrade drains."""
        return self.stage != "serving"

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> HealthStatus:
        return _decode(_HEALTH_ADAPTER, payload, "health")


_HEALTH_ADAPTER: TypeAdapter[HealthStatus] = TypeAdapter(HealthStatus)


@dataclass(frozen=True, slots=True)
class ErrorEnvelope:
    """One transport refusal: message plus optional machine code."""

    error: str
    code: str | None = None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> ErrorEnvelope:
        return _decode(_ERROR_ADAPTER, payload, "error")


_ERROR_ADAPTER: TypeAdapter[ErrorEnvelope] = TypeAdapter(ErrorEnvelope)


class CoreClientError(ValueError):
    """One failed client call: the decoded official refusal plus its HTTP status.

    ``str(exc)`` is the server's message verbatim; ``code`` is its machine
    code (``stale_revision``, ``invalid_params``, ``upgrade_pending``, ...),
    ``status_code`` the HTTP status. A refusal body that is not the official
    ``{"error", "code?"}`` shape raises ``ValueError`` naming the malformation
    instead of hiding it.
    """

    def __init__(self, message: str, *, status_code: int = 0, code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code

    @staticmethod
    def from_refusal(payload: object, *, status_code: int) -> CoreClientError:
        """Decode one official refusal body; malformed bodies fail visibly."""
        if not isinstance(payload, Mapping):
            raise ValueError(f"refusal body must be an object, got {type(payload).__name__}")
        envelope = ErrorEnvelope.from_payload(payload)
        return CoreClientError(envelope.error, status_code=status_code, code=envelope.code)


@dataclass(frozen=True, slots=True)
class StreamEvent:
    """One stored session event as session event frames carry it.

    ``transcript`` preserves the server's conversation projection as a typed
    ``TranscriptEntry`` (``None`` for bookkeeping events); the wire shape is
    ``StreamEventWire``, always discriminated — this module knows no event vocabulary.
    """

    session_id: str
    sequence: int
    type: str
    run_id: str
    revision_id: str
    source: str
    actor: str
    payload: Mapping[str, object]
    transcript: TranscriptEntry | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", own_json_object(self.payload))

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> StreamEvent:
        from .transcript import decode_transcript_entry

        if not isinstance(payload, Mapping):
            raise ValueError("stream event payload must be an object")
        raw_transcript = payload.get("transcript")
        entry: TranscriptEntry | None = None
        if raw_transcript is not None:
            if not isinstance(raw_transcript, Mapping):
                raise ValueError("stream event transcript must be an object or null")
            entry = decode_transcript_entry(raw_transcript)
        body = {key: value for key, value in payload.items() if key != "transcript"}
        decoded = _decode(_STREAM_EVENT_ADAPTER, body, "stream event")
        object.__setattr__(decoded, "transcript", entry)
        return decoded


_STREAM_EVENT_ADAPTER: TypeAdapter[StreamEvent] = TypeAdapter(StreamEvent)
