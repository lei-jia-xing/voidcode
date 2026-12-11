"""Observed true effects of confined execution: the sandbox's deliverable.

Confinement is the means; these bounded reports are what callers map into
``ToolSuccess``/``ToolFailure.changes``, ``coverage``, and ``diagnostics``.
Contracts only: no I/O, no subprocess, no backend knowledge.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from pydantic import TypeAdapter

from .json_values import decode_payload
from .tools import Change, required_str

#: Per-execution bound on reported changes; excess sets ``truncated=True``.
MAX_OBSERVED_CHANGES: Final[int] = 256
#: Bound on reported denials per execution.
MAX_OBSERVED_DENIALS: Final[int] = 64


@dataclass(frozen=True, slots=True)
class ObservedDenial:
    """A policy refusal the helper computed itself: exact operation, target, and reason."""

    operation: str
    path: str | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.operation, str) or not self.operation:
            raise ValueError("observed denial requires a non-empty operation")
        if self.path is not None and (not isinstance(self.path, str) or not self.path):
            raise ValueError("denial path must be a non-empty string or None")
        if not isinstance(self.reason, str) or not self.reason:
            raise ValueError("observed denial requires a non-empty reason")

    def as_payload(self) -> dict[str, object]:
        """THE shared denial serialization; every tool uses this shape."""
        payload: dict[str, object] = {"operation": self.operation, "reason": self.reason}
        if self.path is not None:
            payload["path"] = self.path
        return payload

    @classmethod
    def from_payload(cls, payload: object) -> ObservedDenial:
        if not isinstance(payload, Mapping):
            raise ValueError("observed denial payload must be an object")
        return decode_payload(_OBSERVED_DENIAL_ADAPTER, payload, "observed denial")


_OBSERVED_DENIAL_ADAPTER: TypeAdapter[ObservedDenial] = TypeAdapter(ObservedDenial)


@dataclass(frozen=True, slots=True)
class NetworkObservation:
    """Enforced network posture for one execution; per-attempt tracing is never invented."""

    allowed: bool
    detail: str
    attempts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.allowed) is not bool:
            raise ValueError("network observation allowed must be a boolean")
        if not isinstance(self.detail, str) or not self.detail:
            raise ValueError("network observation requires a non-empty detail")
        object.__setattr__(self, "attempts", tuple(self.attempts))

    def as_payload(self) -> dict[str, object]:
        return {"allowed": self.allowed, "detail": self.detail, "attempts": list(self.attempts)}

    @classmethod
    def from_payload(cls, payload: object) -> NetworkObservation:
        if not isinstance(payload, Mapping):
            raise ValueError("network observation payload must be an object")
        return decode_payload(_NETWORK_OBSERVATION_ADAPTER, payload, "network observation")


_NETWORK_OBSERVATION_ADAPTER: TypeAdapter[NetworkObservation] = TypeAdapter(NetworkObservation)


@dataclass(frozen=True, slots=True)
class ObservedEffects:
    """Bounded observed-effects report for one sandboxed exec or fs-op."""

    changes: tuple[Change, ...] = ()
    denials: tuple[ObservedDenial, ...] = ()
    network: NetworkObservation | None = None
    backend: str = "unconfined"
    helper: str = ""
    truncated: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "changes", tuple(self.changes))
        object.__setattr__(self, "denials", tuple(self.denials))
        if len(self.changes) > MAX_OBSERVED_CHANGES:
            raise ValueError(f"observed changes exceed the {MAX_OBSERVED_CHANGES} bound")
        if len(self.denials) > MAX_OBSERVED_DENIALS:
            raise ValueError(f"observed denials exceed the {MAX_OBSERVED_DENIALS} bound")
        if not isinstance(self.backend, str) or not self.backend:
            raise ValueError("observed effects require a non-empty backend identity")
        if not isinstance(self.helper, str):
            raise ValueError("observed effects helper must be a string")
        if type(self.truncated) is not bool:
            raise ValueError("observed effects truncated must be a boolean")

    def as_payload(self) -> dict[str, object]:
        return {
            "changes": [change.as_payload() for change in self.changes],
            "denials": [denial.as_payload() for denial in self.denials],
            "network": None if self.network is None else self.network.as_payload(),
            "backend": self.backend,
            "helper": self.helper,
            "truncated": self.truncated,
        }

    @classmethod
    def from_payload(cls, payload: object) -> ObservedEffects:
        if not isinstance(payload, Mapping):
            raise ValueError("observed effects must be an object")
        unknown = sorted(set(payload) - {"changes", "denials", "network", "backend", "helper", "truncated"})
        if unknown:
            raise ValueError("observed effects contains unknown field(s): " + ", ".join(unknown))
        changes = payload.get("changes", ())
        denials = payload.get("denials", ())
        if not isinstance(changes, (list, tuple)):
            raise ValueError("observed changes must be a list")
        if not isinstance(denials, (list, tuple)):
            raise ValueError("observed denials must be a list")
        network = payload.get("network")
        truncated = payload.get("truncated", False)
        if type(truncated) is not bool:
            raise ValueError("observed effects truncated must be a boolean")
        helper = payload.get("helper", "")
        if not isinstance(helper, str):
            raise ValueError("observed effects helper must be a string")
        return cls(
            changes=tuple(Change.from_payload(item) for item in changes),
            denials=tuple(ObservedDenial.from_payload(item) for item in denials),
            network=None if network is None else NetworkObservation.from_payload(network),
            backend=required_str(payload.get("backend"), "backend"),
            helper=helper,
            truncated=truncated,
        )
