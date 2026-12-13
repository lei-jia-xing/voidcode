"""Execution policy, plugin admission and the private snapshot contract."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from ..sdk.json_values import own_json_object
from ..sdk.provider import ProviderReasoningEffort
from .plugins import PluginSource

__all__ = [
    "Admission",
    "ExecutionConfig",
    "ExecutionPolicy",
    "PRIVATE_DIR_NAME",
    "PrivateSnapshotStore",
    "SandboxPolicy",
]

PRIVATE_DIR_NAME = "private"


@dataclass(frozen=True, slots=True)
class ExecutionPolicy:
    """Execution policy governing approval and read-only constraints."""

    approval_mode: Literal["ask", "write", "yolo"] = "ask"
    read_only: bool = False


@dataclass(frozen=True, slots=True)
class SandboxPolicy:
    """Neutral confinement for registry children. None (absent) means unconfined host exec.

    No reload gate: new spawns use the current policy; old jobs keep the enforcement argv
    fixed at their spawn. Model-editing-config plus yolo reload is out of threat model.
    """

    mode: Literal["workspace-write", "read-only", "danger-full-access"] = "workspace-write"
    network: bool = False
    writable_roots: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "writable_roots", tuple(self.writable_roots))


@dataclass(frozen=True, slots=True)
class ExecutionConfig:
    """Core execution options for model selection and policy."""

    model: str | None = None
    reasoning_effort: ProviderReasoningEffort | None = None
    policy: ExecutionPolicy = ExecutionPolicy()
    #: How many child sessions one chain root may hold; the single governed spawn quota.
    max_root_children: int = 4

    def __post_init__(self) -> None:
        if type(self.max_root_children) is not int or not 1 <= self.max_root_children <= 64:
            raise ValueError("max_root_children must be an integer within 1..64")


@dataclass(frozen=True, slots=True)
class Admission:
    """One immutable capability generation: opaque id, runtime inputs, payload, private configuration."""

    revision_id: str
    plugins: tuple[PluginSource, ...]
    revision_payload: Mapping[str, object]
    private_snapshot: Mapping[str, object]
    config: ExecutionConfig
    validate: Callable[[Sequence[str]], None] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.revision_id, str) or not self.revision_id:
            raise ValueError("admission needs a non-empty generation id")
        # Own read-only snapshots: callers cannot mutate the generation they were handed.
        object.__setattr__(self, "revision_payload", own_json_object(self.revision_payload))
        object.__setattr__(self, "private_snapshot", own_json_object(self.private_snapshot))

    @property
    def plugin_ids(self) -> frozenset[str]:
        return frozenset(plugin.plugin_id for plugin in self.plugins)


class PrivateSnapshotStore(Protocol):
    """Credential-bearing configuration snapshots, owned by the product layer.

    The core names the layout (`PRIVATE_DIR_NAME`) and consumes snapshots through
    this protocol; file IO, permissions, and write-once semantics live outside.
    """

    def write(self, revision_id: str, snapshot: Mapping[str, object]) -> Path: ...

    def load(self, revision_id: str) -> Mapping[str, object]: ...
