"""Optional native sandbox. Only the product layer loads this module."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from ..config import SandboxConfig
from ..core.processes import ProcessLaunch
from ..sdk.observed_effects import ObservedEffects
from ..sdk.services import ProcessFailure

SANDBOX_HELPER_HINT = (
    "Rebuild with `mise run build:sandbox` or install the matching voidcode-sandbox-helper and set VOIDCODE_SANDBOX_HELPER to its absolute path."
)
_PROTOCOL = 2
ENV_BASELINE_KEYS: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "TMPDIR",
    "TZ",
    "LANG",
    "LC_ALL",
    "SYSTEMROOT",
    "COMSPEC",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
    "TEMP",
    "TMP",
    "PATHEXT",
    "WINDIR",
)
_DROPPED_ENV_KEYS: frozenset[str] = frozenset(
    {"LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "LD_CONFIG_FILE", "PYTHONPATH", "PYTHONHOME", "PYTHONSAFEPATH"}
)


def probe_helper() -> tuple[Path, str]:
    helper = Path(os.environ.get("VOIDCODE_SANDBOX_HELPER", ""))
    if not helper.is_absolute() or not helper.is_file():
        raise ValueError("sandbox is configured but the native helper is missing. " + SANDBOX_HELPER_HINT)
    try:
        result = subprocess.run([str(helper), "probe"], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        report = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ValueError(f"sandbox helper probe failed ({helper}): {exc}") from exc
    protocol = report.get("protocol") if isinstance(report, dict) else None
    if not isinstance(report, dict) or type(protocol) is not int or protocol != _PROTOCOL:
        raise ValueError(f"incompatible sandbox helper ({helper}): expected protocol {_PROTOCOL}, got {protocol!r}. " + SANDBOX_HELPER_HINT)
    backend = report.get("native_backend")
    if result.returncode or report.get("usable") is not True or not isinstance(backend, str) or not backend:
        raise ValueError(f"sandbox confinement is unavailable on this host ({helper}): {report}")
    return helper.resolve(strict=True), backend


def scratch_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR", "").strip() or tempfile.gettempdir()
    return Path(base).resolve() / f"voidcode-sandbox-{uuid4().hex}"


def _relative_change_path(raw: str, workspace_root: Path) -> str:
    candidate = Path(raw)
    if not candidate.is_absolute():
        return raw
    resolved = candidate.resolve(strict=False)
    if resolved.is_relative_to(workspace_root):
        rel = resolved.relative_to(workspace_root)
        return rel.as_posix() if rel.parts else "."
    return raw


def _normalize_effects(effects: ObservedEffects, workspace: Path) -> ObservedEffects:
    if not effects.changes:
        return effects
    workspace_root = workspace.resolve()
    normalized = tuple(
        change
        if change.scratch
        else replace(
            change,
            path=_relative_change_path(change.path, workspace_root),
            old_path=None if change.old_path is None else _relative_change_path(change.old_path, workspace_root),
        )
        for change in effects.changes
    )
    return effects if normalized == effects.changes else replace(effects, changes=normalized)


def _collect(scratch: Path, *, workspace: Path | None = None) -> ObservedEffects | None:
    """The helper owns one private directory per child and publishes its final diff atomically."""
    path = scratch / "effects.json"
    try:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(mode):
            raise ValueError("expected a regular file")
        payload = json.loads(path.read_bytes())
        if not isinstance(payload, dict) or not {"changes", "denials", "network", "backend", "helper"} <= payload.keys():
            raise ValueError("incomplete sandbox report")
        effects = ObservedEffects.from_payload(payload)
        return effects if workspace is None else _normalize_effects(effects, workspace)
    except (OSError, ValueError) as exc:
        raise ProcessFailure("sandbox_failed", f"invalid sandbox report {path}: {exc}") from exc
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


@dataclass(frozen=True, slots=True)
class NativeSandbox:
    policy: SandboxConfig
    helper: Path
    protected_paths: tuple[Path, ...]
    baseline: tuple[tuple[str, str], ...]

    @classmethod
    def configure(cls, policy: SandboxConfig, protected: tuple[Path, ...]) -> NativeSandbox:
        helper, _ = probe_helper()
        baseline = tuple((key, value) for key in ENV_BASELINE_KEYS if (value := os.environ.get(key)))
        return cls(policy, helper, tuple(dict.fromkeys(protected)), baseline)

    def prepare(self, argv: tuple[str, ...], *, workspace: Path, cwd: Path, env: Mapping[str, str], read_only: bool) -> ProcessLaunch:
        scratch = scratch_dir()
        child_env = dict(self.baseline)
        child_env.setdefault("PATH", os.defpath)
        child_env.setdefault("TERM", "xterm-256color")
        child_env["HOME"] = str(cwd)
        for key, value in env.items():
            if key not in _DROPPED_ENV_KEYS and (not key.startswith("PYTHON") or key == "PYTHONIOENCODING"):
                child_env[key] = value
        child_env["TMPDIR"] = str(scratch)
        if os.name == "nt":
            child_env["TMP"] = child_env["TEMP"] = str(scratch)
        payload = {
            "policy": {
                "mode": "read-only" if read_only else self.policy.mode,
                "network": self.policy.effective_network,
                "workspace": str(workspace),
                "writable_roots": () if read_only else self.policy.writable_roots,
                "protected_paths": [str(path) for path in self.protected_paths],
                "scratch": str(scratch),
            },
            "argv": argv,
            "cwd": str(cwd),
        }
        frame = json.dumps(payload, allow_nan=False).encode("utf-8")
        if len(frame) > 4 * 1024 * 1024:
            raise ProcessFailure("start_failed", "sandbox launch parameters exceed 4 MiB")
        return ProcessLaunch(
            argv=(str(self.helper), "exec"),
            cwd=workspace,
            env=child_env,
            stdin_prefix=len(frame).to_bytes(8, "big") + frame,
            collect=lambda: _collect(scratch, workspace=workspace),
        )
