"""Inputs for the existing process entry points, prepared once per child."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from voidcode.sdk.observed_effects import ObservedEffects


@dataclass(frozen=True, slots=True)
class ProcessLaunch:
    argv: tuple[str, ...]
    cwd: Path | None
    env: Mapping[str, str] | None
    stdin_prefix: bytes = b""
    collect: Callable[[], ObservedEffects | None] | None = None


class Sandbox(Protocol):
    """Prepare a launch for this generation. Core owns the child and its pipes."""

    def prepare(self, argv: tuple[str, ...], *, workspace: Path, cwd: Path, env: Mapping[str, str], read_only: bool) -> ProcessLaunch: ...


def prepare_launch(
    argv: Sequence[str],
    *,
    caller: str,
    workspace: Path | None,
    cwd: Path | None,
    env: Mapping[str, str] | None,
    sandbox: Sandbox | None,
    read_only: bool = False,
) -> ProcessLaunch:
    if isinstance(argv, (str, bytes)) or not argv:
        raise ValueError(f"{caller} requires a non-empty argv sequence of strings")
    command = tuple(argv)
    if any(not isinstance(item, str) or not item for item in command):
        raise ValueError(f"{caller} argv entries must be non-empty strings")
    if sandbox is not None:
        root = (workspace or cwd or Path.cwd()).resolve()
        return sandbox.prepare(command, workspace=root, cwd=root if cwd is None else cwd.resolve(), env=env or {}, read_only=read_only)
    return ProcessLaunch(command, cwd, None if env is None else {**os.environ, **env})
