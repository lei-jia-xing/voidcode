"""Typed models, strict workspace state schema, and bounded pre-image path helpers."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from urllib.request import url2pathname

from pydantic import BaseModel, ConfigDict, Field

from voidcode.capabilities.plugin_state import require_keys
from voidcode.sdk.plugin import strict_plugin_config
from voidcode.sdk.services import ArtifactReference, StateServices

SCHEMA_VERSION = 1
DEFAULT_MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_ENTRIES = 400

_PATH_FIELD_KEYS: frozenset[str] = frozenset(
    {
        "path",
        "file_path",
        "target_path",
        "old_path",
        "new_path",
        "source",
        "destination",
        "target",
        "uri",
        "oldUri",
        "newUri",
    }
)
_NESTED_COLLECTION_KEYS: frozenset[str] = frozenset(
    {
        "edits",
        "files",
        "changes",
        "paths",
        "targets",
        "workspace_edit",
        "documentChanges",
        "textDocument",
        "expected_hashes",
    }
)
_MAP_KEY_PATH_KEYS: frozenset[str] = frozenset({"changes", "expected_hashes"})

SnapshotOperation = Literal["create", "update", "delete", "move"]
PlanStatus = Literal["restore", "delete", "clean", "conflict", "uncaptured"]

_STATE_KEYS: frozenset[str] = frozenset({"schema_version", "file_entries", "external_entries", "fork_links", "child_links", "disk_baselines"})

_ARTIFACT_SCHEMA: Mapping[str, object] = {
    "type": ["object", "null"],
    "properties": {
        "sha256": {"type": "string", "minLength": 64, "maxLength": 64},
        "bytes": {"type": "integer", "minimum": 0},
        "media_type": {"type": "string", "minLength": 1},
    },
    "required": ["sha256", "bytes", "media_type"],
    "additionalProperties": False,
}

STATE_SCHEMA: Mapping[str, object] = {
    "type": "object",
    "properties": {
        "schema_version": {"type": "integer", "const": SCHEMA_VERSION},
        "file_entries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "minLength": 1},
                    "run_id": {"type": "string"},
                    "sequence": {"type": "integer", "minimum": 1},
                    "path": {"type": "string", "minLength": 1},
                    "operation": {"type": "string", "enum": ["create", "update", "delete", "move"]},
                    "old_path": {"type": ["string", "null"]},
                    "existed_before": {"type": "boolean"},
                    "before_artifact": _ARTIFACT_SCHEMA,
                    "after_sha256": {"type": ["string", "null"]},
                    "uncaptured_reason": {"type": ["string", "null"]},
                },
                "required": [
                    "session_id",
                    "run_id",
                    "sequence",
                    "path",
                    "operation",
                    "old_path",
                    "existed_before",
                    "before_artifact",
                    "after_sha256",
                    "uncaptured_reason",
                ],
                "additionalProperties": False,
            },
        },
        "external_entries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "minLength": 1},
                    "run_id": {"type": "string"},
                    "sequence": {"type": "integer", "minimum": 1},
                    "tool_name": {"type": "string", "minLength": 1},
                },
                "required": ["session_id", "run_id", "sequence", "tool_name"],
                "additionalProperties": False,
            },
        },
        "fork_links": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "source_session_id": {"type": "string", "minLength": 1},
                    "through_sequence": {"type": "integer", "minimum": 0},
                },
                "required": ["source_session_id", "through_sequence"],
                "additionalProperties": False,
            },
        },
        "child_links": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "parent_session_id": {"type": "string", "minLength": 1},
                    "parent_sequence": {"type": "integer", "minimum": 1},
                },
                "required": ["parent_session_id", "parent_sequence"],
                "additionalProperties": False,
            },
        },
        "disk_baselines": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "existed": {"type": "boolean"},
                    "sha256": {"type": ["string", "null"]},
                },
                "required": ["existed", "sha256"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["schema_version", "file_entries", "external_entries", "fork_links", "child_links", "disk_baselines"],
    "additionalProperties": False,
}


class SnapshotsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_file_bytes: int = Field(default=DEFAULT_MAX_FILE_BYTES, ge=1024, le=20 * 1024 * 1024)
    max_entries: int = Field(default=DEFAULT_MAX_ENTRIES, ge=10, le=5000)


def parse_config(raw: Mapping[str, object] | None) -> SnapshotsConfig:
    if raw is None:
        return SnapshotsConfig()
    if not isinstance(raw, Mapping):
        raise ValueError("snapshots plugin config must be a mapping")
    return SnapshotsConfig.model_validate(strict_plugin_config(raw, "snapshots", allowed=tuple(SnapshotsConfig.model_fields)))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _decode_file_uri(trimmed: str) -> str | None:
    parsed = urlsplit(trimmed)
    if parsed.scheme.lower() != "file":
        return trimmed
    if parsed.netloc not in {"", "localhost"}:
        return None
    decoded = url2pathname(parsed.path)
    return decoded or None


def normalize_workspace_relative(raw_path: str, workspace_root: Path) -> tuple[Path, str] | None:
    """Resolve ``raw_path`` inside ``workspace_root`` while rejecting escapes and ``.git``."""
    trimmed = raw_path.strip()
    if not trimmed or "\0" in trimmed:
        return None
    decoded = _decode_file_uri(trimmed)
    if decoded is None or "\0" in decoded:
        return None
    requested = Path(decoded)
    unresolved = requested if requested.is_absolute() else workspace_root / requested
    # Check both unresolved relative position and symlink-resolved location.
    try:
        resolved = unresolved.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(workspace_root):
        return None
    if resolved == workspace_root:
        return None
    # Reject symlinks whose parent or target escapes workspace.
    if unresolved.is_symlink():
        try:
            if not unresolved.resolve(strict=True).is_relative_to(workspace_root):
                return None
        except OSError:
            return None
    rel = resolved.relative_to(workspace_root)
    if rel.parts and rel.parts[0] == ".git":
        return None
    return resolved, rel.as_posix()


def extract_candidate_paths(arguments: Mapping[str, object], workspace_root: Path) -> tuple[tuple[Path, str], ...]:
    """Extract unique workspace-confined paths named by tool arguments."""
    seen: dict[str, Path] = {}
    max_depth = 5
    max_paths = 128

    def _record_raw(raw: object) -> None:
        if not isinstance(raw, str) or len(seen) >= max_paths:
            return
        resolved = normalize_workspace_relative(raw, workspace_root)
        if resolved is not None and resolved[1] not in seen:
            seen[resolved[1]] = resolved[0]

    def _collect(node: object, depth: int) -> None:
        if depth > max_depth or len(seen) >= max_paths:
            return
        if isinstance(node, Mapping):
            for key, value in node.items():
                if len(seen) >= max_paths:
                    return
                key_s = str(key)
                if key_s in _PATH_FIELD_KEYS:
                    _record_raw(value)
                elif key_s in _NESTED_COLLECTION_KEYS:
                    if key_s in _MAP_KEY_PATH_KEYS and isinstance(value, Mapping):
                        for raw_path_key in value:
                            if len(seen) >= max_paths:
                                return
                            _record_raw(raw_path_key)
                    _collect(value, depth + 1)
        elif isinstance(node, (list, tuple)):
            for item in node[:max_paths]:
                if len(seen) >= max_paths:
                    return
                if isinstance(item, str):
                    _record_raw(item)
                elif isinstance(item, Mapping):
                    _collect(item, depth + 1)

    _collect(arguments, 0)
    return tuple((path_obj, rel) for rel, path_obj in seen.items())


@dataclass(frozen=True, slots=True)
class CapturedPreImage:
    """In-memory file pre-image taken before a `WRITE` tool runs."""

    rel_path: str
    existed: bool
    data: bytes | None
    sha256: str | None
    skipped_reason: str | None = None


def capture_workspace_file(resolved: Path, rel_path: str, *, max_file_bytes: int) -> CapturedPreImage:
    """Read bounded regular-file bytes or record absence/skip reason."""
    if resolved.is_symlink():
        return CapturedPreImage(rel_path, True, None, None, "symlink")
    if not resolved.exists():
        return CapturedPreImage(rel_path, False, None, None, None)
    if not resolved.is_file():
        return CapturedPreImage(rel_path, True, None, None, "non_regular_file")
    try:
        size = resolved.stat().st_size
    except OSError:
        return CapturedPreImage(rel_path, True, None, None, "stat_failed")
    if size > max_file_bytes:
        return CapturedPreImage(rel_path, True, None, None, "too_large")
    try:
        raw = resolved.read_bytes()
    except OSError:
        return CapturedPreImage(rel_path, True, None, None, "read_failed")
    return CapturedPreImage(rel_path, True, raw, sha256_bytes(raw), None)


def _decode_artifact(raw: object) -> ArtifactReference | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("snapshot artifact must be an object or null")
    sha = raw.get("sha256")
    byte_count = raw.get("bytes")
    media_type = raw.get("media_type")
    if not isinstance(sha, str) or len(sha) != 64:
        raise ValueError("snapshot artifact sha256 must be a 64-char hex digest")
    if type(byte_count) is not int or byte_count < 0:
        raise ValueError("snapshot artifact bytes must be a non-negative integer")
    if not isinstance(media_type, str) or not media_type:
        raise ValueError("snapshot artifact media_type must be a non-empty string")
    return ArtifactReference(sha256=sha, bytes=byte_count, media_type=media_type)


@dataclass(frozen=True, slots=True)
class SnapshotFileEntry:
    session_id: str
    run_id: str
    sequence: int
    path: str
    operation: SnapshotOperation
    old_path: str | None
    existed_before: bool
    before_artifact: ArtifactReference | None
    after_sha256: str | None
    uncaptured_reason: str | None = None

    def as_payload(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "run_id": self.run_id,
            "sequence": self.sequence,
            "path": self.path,
            "operation": self.operation,
            "old_path": self.old_path,
            "existed_before": self.existed_before,
            "before_artifact": None if self.before_artifact is None else self.before_artifact.as_payload(),
            "after_sha256": self.after_sha256,
            "uncaptured_reason": self.uncaptured_reason,
        }

    @staticmethod
    def from_payload(raw: Mapping[str, object]) -> SnapshotFileEntry:
        raw_op = raw.get("operation")
        if raw_op == "create":
            op: SnapshotOperation = "create"
        elif raw_op == "update":
            op = "update"
        elif raw_op == "delete":
            op = "delete"
        elif raw_op == "move":
            op = "move"
        else:
            raise ValueError(f"invalid snapshot operation: {raw_op!r}")
        seq = raw.get("sequence")
        if type(seq) is not int or seq < 1:
            raise ValueError("snapshot sequence must be a positive integer")
        existed = raw.get("existed_before")
        if type(existed) is not bool:
            raise ValueError("snapshot existed_before must be a boolean")
        session_id = raw.get("session_id")
        path = raw.get("path")
        run_id = raw.get("run_id")
        if not isinstance(session_id, str) or not session_id or not isinstance(path, str) or not path:
            raise ValueError("snapshot entry requires session_id and path")
        if not isinstance(run_id, str):
            raise ValueError("snapshot run_id must be a string")
        old_path = raw.get("old_path")
        after_sha = raw.get("after_sha256")
        reason = raw.get("uncaptured_reason")
        return SnapshotFileEntry(
            session_id=session_id,
            run_id=run_id,
            sequence=seq,
            path=path,
            operation=op,
            old_path=old_path if isinstance(old_path, str) else None,
            existed_before=existed,
            before_artifact=_decode_artifact(raw.get("before_artifact")),
            after_sha256=after_sha if isinstance(after_sha, str) else None,
            uncaptured_reason=reason if isinstance(reason, str) else None,
        )


@dataclass(frozen=True, slots=True)
class SnapshotExternalEntry:
    session_id: str
    run_id: str
    sequence: int
    tool_name: str

    def as_payload(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "run_id": self.run_id,
            "sequence": self.sequence,
            "tool_name": self.tool_name,
        }

    @staticmethod
    def from_payload(raw: Mapping[str, object]) -> SnapshotExternalEntry:
        session_id = raw.get("session_id")
        run_id = raw.get("run_id")
        seq = raw.get("sequence")
        tool_name = raw.get("tool_name")
        if not isinstance(session_id, str) or not session_id or not isinstance(tool_name, str) or not tool_name:
            raise ValueError("snapshot external entry requires session_id and tool_name")
        if not isinstance(run_id, str):
            raise ValueError("snapshot external entry run_id must be a string")
        if type(seq) is not int or seq < 1:
            raise ValueError("snapshot external entry sequence must be a positive integer")
        return SnapshotExternalEntry(session_id=session_id, run_id=run_id, sequence=seq, tool_name=tool_name)


@dataclass(frozen=True, slots=True)
class SessionForkLink:
    source_session_id: str
    through_sequence: int

    def as_payload(self) -> dict[str, object]:
        return {
            "source_session_id": self.source_session_id,
            "through_sequence": self.through_sequence,
        }

    @staticmethod
    def from_payload(raw: Mapping[str, object]) -> SessionForkLink:
        src = raw.get("source_session_id")
        seq = raw.get("through_sequence")
        if not isinstance(src, str) or not src or type(seq) is not int or seq < 0:
            raise ValueError("invalid session fork link in snapshots state")
        return SessionForkLink(source_session_id=src, through_sequence=seq)


@dataclass(frozen=True, slots=True)
class ChildSessionLink:
    parent_session_id: str
    parent_sequence: int

    def as_payload(self) -> dict[str, object]:
        return {
            "parent_session_id": self.parent_session_id,
            "parent_sequence": self.parent_sequence,
        }

    @staticmethod
    def from_payload(raw: Mapping[str, object]) -> ChildSessionLink:
        parent_id = raw.get("parent_session_id")
        seq = raw.get("parent_sequence")
        if not isinstance(parent_id, str) or not parent_id or type(seq) is not int or seq < 1:
            raise ValueError("invalid child session link in snapshots state")
        return ChildSessionLink(parent_session_id=parent_id, parent_sequence=seq)


@dataclass(frozen=True, slots=True)
class DiskBaseline:
    """Last verified on-disk file state established by `snapshots.restore` until a tracked write supersedes it."""

    existed: bool
    sha256: str | None

    def as_payload(self) -> dict[str, object]:
        return {"existed": self.existed, "sha256": self.sha256}

    @staticmethod
    def from_payload(raw: Mapping[str, object]) -> DiskBaseline:
        existed = raw.get("existed")
        sha = raw.get("sha256")
        if type(existed) is not bool or (sha is not None and not isinstance(sha, str)):
            raise ValueError("invalid disk baseline in snapshots state")
        return DiskBaseline(existed=existed, sha256=sha)


@dataclass(frozen=True, slots=True)
class SnapshotsState:
    """Durable workspace-scoped ledger of pre-change CAS snapshots and external effect markers."""

    schema_version: int = SCHEMA_VERSION
    file_entries: tuple[SnapshotFileEntry, ...] = ()
    external_entries: tuple[SnapshotExternalEntry, ...] = ()
    fork_links: Mapping[str, SessionForkLink] = field(default_factory=dict)
    child_links: Mapping[str, ChildSessionLink] = field(default_factory=dict)
    disk_baselines: Mapping[str, DiskBaseline] = field(default_factory=dict)

    def with_bounded(self, *, max_entries: int) -> SnapshotsState:
        trimmed_files = self.file_entries[-max_entries:]
        trimmed_ext = self.external_entries[-max_entries:]
        return SnapshotsState(
            schema_version=SCHEMA_VERSION,
            file_entries=trimmed_files,
            external_entries=trimmed_ext,
            fork_links=dict(self.fork_links),
            child_links=dict(self.child_links),
            disk_baselines=dict(self.disk_baselines),
        )

    def as_payload(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "file_entries": [entry.as_payload() for entry in self.file_entries],
            "external_entries": [entry.as_payload() for entry in self.external_entries],
            "fork_links": {sid: link.as_payload() for sid, link in self.fork_links.items()},
            "child_links": {cid: link.as_payload() for cid, link in self.child_links.items()},
            "disk_baselines": {path: base.as_payload() for path, base in self.disk_baselines.items()},
        }


def parse_state(data: Mapping[str, object]) -> SnapshotsState:
    require_keys(
        data,
        _STATE_KEYS,
        unknown=lambda extras: f"snapshots state contains unexpected key(s): {', '.join(extras)}",
        missing=lambda missing: f"snapshots state missing required key(s): {', '.join(missing)}",
    )
    if data["schema_version"] != SCHEMA_VERSION:
        raise ValueError(f"unsupported snapshots state version: {data['schema_version']!r}")
    raw_files = data["file_entries"]
    raw_external = data["external_entries"]
    raw_forks = data["fork_links"]
    raw_children = data["child_links"]
    raw_baselines = data["disk_baselines"]
    if not isinstance(raw_files, (list, tuple)) or not isinstance(raw_external, (list, tuple)):
        raise ValueError("snapshots entries must be lists")
    if not isinstance(raw_forks, Mapping) or not isinstance(raw_children, Mapping) or not isinstance(raw_baselines, Mapping):
        raise ValueError("snapshots links and baselines must be objects")
    files = tuple(SnapshotFileEntry.from_payload(_req_map(item, "file entry")) for item in raw_files)
    external = tuple(SnapshotExternalEntry.from_payload(_req_map(item, "external entry")) for item in raw_external)
    forks = {str(k): SessionForkLink.from_payload(_req_map(v, "fork link")) for k, v in raw_forks.items()}
    children = {str(k): ChildSessionLink.from_payload(_req_map(v, "child link")) for k, v in raw_children.items()}
    baselines = {str(k): DiskBaseline.from_payload(_req_map(v, "disk baseline")) for k, v in raw_baselines.items()}
    return SnapshotsState(
        schema_version=SCHEMA_VERSION,
        file_entries=files,
        external_entries=external,
        fork_links=forks,
        child_links=children,
        disk_baselines=baselines,
    )


def _req_map(raw: Any, label: str) -> Mapping[str, object]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"snapshots {label} must be an object")
    return raw


def load_workspace_state(services: StateServices) -> tuple[SnapshotsState, int]:
    raw, version = services.get_state("workspace")
    if raw is None:
        return SnapshotsState(), version
    return parse_state(raw), version


def save_workspace_state(services: StateServices, state: SnapshotsState, *, expected_version: int, max_entries: int) -> int:
    bounded = state.with_bounded(max_entries=max_entries)
    return services.replace_state(bounded.as_payload(), expected_version=expected_version, scope="workspace")
