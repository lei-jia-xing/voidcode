"""Optional workspace query contracts, independent of their implementing plugins.

QueryUnavailable means no implementation; None means no matching resource.
Malformed answers are contract violations, never an unavailable resource.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal, TypeIs, get_args

from pydantic import BaseModel, ConfigDict, Field

from voidcode.capabilities._query import TypedQuery
from voidcode.sdk.services.common import SHA256_PATTERN

DOCUMENT_VERSION_QUERY = "workspace.document_version"

type PositionEncoding = Literal["utf-8", "utf-16", "utf-32"]
_POSITION_ENCODINGS: Final[frozenset[str]] = frozenset(value for value in get_args(PositionEncoding.__value__) if isinstance(value, str))


def is_position_encoding(value: object) -> TypeIs[PositionEncoding]:
    """Whether a wire token names one supported LSP position encoding."""
    return isinstance(value, str) and value in _POSITION_ENCODINGS


@dataclass(frozen=True, slots=True)
class DocumentState:
    path: str
    version: int
    content_hash: str
    position_encoding: PositionEncoding

    @classmethod
    def from_query(cls, value: Mapping[str, object], *, path: str) -> DocumentState | None:
        answered_path = value.get("path")
        version = value.get("version")
        content_hash = value.get("content_hash")
        encoding = value.get("position_encoding")
        if answered_path != path:
            return None
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            return None
        if not isinstance(content_hash, str) or SHA256_PATTERN.fullmatch(content_hash) is None:
            return None
        if not is_position_encoding(encoding):
            return None
        return cls(path=path, version=version, content_hash=content_hash, position_encoding=encoding)

    def as_payload(self) -> dict[str, object]:
        return {"path": self.path, "version": self.version, "content_hash": self.content_hash, "position_encoding": self.position_encoding}


class DocumentStateRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    path: str = Field(min_length=1)


DOCUMENT_STATES = TypedQuery(
    name=DOCUMENT_VERSION_QUERY,
    request_model=DocumentStateRequest,
    answer_from=lambda value, req: DocumentState.from_query(value, path=req.path),
)


FILE_RULES_MAX_PATHS = 4096


class FileRulesRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    paths: tuple[str, ...] = Field(max_length=FILE_RULES_MAX_PATHS)


@dataclass(frozen=True, slots=True)
class FileRulesAnswer:
    text: str

    def as_payload(self) -> dict[str, object]:
        return {"text": self.text}

    @classmethod
    def from_query(cls, value: Mapping[str, object]) -> FileRulesAnswer | None:
        text = value.get("text")
        return cls(text) if isinstance(text, str) and len(text.encode("utf-8")) <= 24 * 1024 else None


FILE_RULES = TypedQuery(
    name="workspace.file_rules",
    request_model=FileRulesRequest,
    answer_from=lambda value, _req: FileRulesAnswer.from_query(value),
    nullable=True,
)
