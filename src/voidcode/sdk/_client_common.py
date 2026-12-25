"""Shared client wire codecs, session rows, health status, and stream event models."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import Base64Bytes, BaseModel, ConfigDict, Field, field_validator, model_validator

from ._session_row import (
    SESSION_ID_MAX_LENGTH as SESSION_ID_MAX_LENGTH,
)
from ._session_row import (
    SESSION_ID_PATTERN as SESSION_ID_PATTERN,
)
from ._session_row import (
    SessionId as SessionId,
)
from ._session_row import (
    SessionRow as SessionRow,
)
from ._session_row import (
    SessionSearchHit as SessionSearchHit,
)
from ._session_row import (
    validated_session_id as validated_session_id,
)
from .json_values import decode_payload as _decode
from .json_values import own_json_object
from .services import ArtifactPage, ArtifactReference
from .services.common import SHA256_PATTERN
from .transcript import TranscriptEntry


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
        return _decode(ArtifactPageWire, payload, "artifact page")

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
        return _decode(HealthModel, payload, "health model")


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
        return _decode(HealthStatus, payload, "health")


@dataclass(frozen=True, slots=True)
class ErrorEnvelope:
    """One transport refusal: message plus optional machine code."""

    error: str
    code: str | None = None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> ErrorEnvelope:
        return _decode(ErrorEnvelope, payload, "error")


class ClientError(ValueError):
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
        self.code: str = code or {
            0: "transport_error",
            400: "invalid_params",
            401: "unauthorized",
            403: "permission_denied",
            404: "not_found",
            409: "conflict",
            500: "internal_error",
            502: "protocol_error",
            503: "service_unavailable",
        }.get(status_code, "client_error")

    @property
    def outcome_unknown(self) -> bool:
        """The operation may have committed; inspect durable state before retrying."""
        return self.code == "outcome_unknown"

    @staticmethod
    def from_refusal(payload: object, *, status_code: int) -> ClientError:
        """Decode one official refusal body; malformed bodies fail visibly."""
        if not isinstance(payload, Mapping):
            raise ValueError(f"refusal body must be an object, got {type(payload).__name__}")
        envelope = ErrorEnvelope.from_payload(payload)
        return ClientError(envelope.error, status_code=status_code, code=envelope.code)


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
        decoded = _decode(StreamEvent, body, "stream event")
        object.__setattr__(decoded, "transcript", entry)
        return decoded
