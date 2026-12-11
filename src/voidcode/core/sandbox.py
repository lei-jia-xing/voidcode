"""Transparent exec backend: process confinement and filesystem policy for child processes."""

import base64
import hashlib
import json
import os
import subprocess
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from voidcode.sdk.observed_effects import ObservedEffects

if TYPE_CHECKING:
    from .activation import SandboxPolicy

#: Variables the child inherits from the deliberate baseline only — never the parent env.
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
_ENV_BASELINE_KEYS: tuple[str, ...] = ENV_BASELINE_KEYS
#: Loader/injection variables dropped even from explicit overrides.
_DROPPED_ENV_KEYS: frozenset[str] = frozenset(
    {"LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "LD_CONFIG_FILE", "PYTHONPATH", "PYTHONHOME", "PYTHONSAFEPATH"}
)


@dataclass(frozen=True, slots=True)
class SandboxBackend:
    """Neutral confinement inputs for one runtime generation. None means unconfined."""

    policy: SandboxPolicy
    helper_path: str
    protected_paths: tuple[str, ...]
    env_baseline: tuple[tuple[str, str], ...] = ()


def check_helper(helper: Path) -> dict[str, object]:
    """Availability probe: the helper runs and reports a usable native backend.

    Bootstrap runs this when a sandbox section is configured; a missing backend
    refuses open with a clear error naming the missing piece. No silent degrade.
    """
    try:
        completed = subprocess.run(
            [str(helper), "probe"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"sandbox helper probe failed to run ({helper}): {exc}") from exc
    try:
        report = json.loads(completed.stdout.decode("utf-8"))
    except ValueError as exc:
        raise ValueError(f"sandbox helper probe returned invalid JSON ({helper}): {exc}") from exc
    if not isinstance(report, dict) or not report.get("usable"):
        raise ValueError(
            f"sandbox confinement is unavailable on this host ({helper}): {report}. Remove the sandbox section to run without confinement."
        )
    return {str(key): value for key, value in report.items()}


def native_backend() -> str:
    if os.name == "nt":
        return "processcontainer"
    import sys

    if sys.platform == "darwin":
        return "seatbelt"
    return "bubblewrap"


def build_plan(
    backend: SandboxBackend,
    *,
    argv: tuple[str, ...],
    cwd: str,
    env_overrides: dict[str, str],
    workspace: str,
    scratch: str,
    stdin: bytes | None = None,
    effects_path: str | None = None,
) -> tuple[tuple[str, ...], str, dict[str, str], bytes]:
    """Build helper argv + cwd + explicit full env + framed stdin payload for one exec.

    Pure data: enforcement happens inside the helper child after spawn.
    """
    policy = backend.policy
    env = _child_env(dict(backend.env_baseline), env_overrides, scratch=scratch, cwd=cwd)
    # The helper binary stays EXECUTABLE inside the sandbox (it re-runs as the
    # supervisor): protected by the read-only bind of its own directory, not by the
    # denied-path mask (which would make it un-executable).
    denied = [path for path in backend.protected_paths if path != backend.helper_path]
    payload = {
        "policy": {
            "mode": policy.mode,
            "network": policy.network,
            "workspace": workspace,
            "writable_roots": list(policy.writable_roots),
            "protected_paths": denied,
            "scratch": scratch,
        },
        "argv": list(argv),
        "cwd": cwd,
        "env": env,
        "stdin_b64": None if stdin is None else base64.b64encode(stdin).decode("ascii"),
        "effects_path": effects_path,
    }
    frame = json.dumps(payload, allow_nan=False).encode("utf-8")
    return ((backend.helper_path, "exec"), workspace, env, len(frame).to_bytes(8, "big") + frame)


def scratch_dir(workspace: str) -> str:
    """Stable runtime-owned scratch, derived from the anchor (never the user cwd)."""
    digest = hashlib.sha256(workspace.encode("utf-8")).hexdigest()[:16]
    runtime_root = os.environ.get("XDG_RUNTIME_DIR", "").strip() or tempfile.gettempdir()
    return str(Path(runtime_root) / f"voidcode-sandbox-{digest}")


def read_effects_file(path: Path, *, backend: str) -> ObservedEffects | None:
    """Decode one supervisor sidecar; None only when the sidecar is absent.

    A present-but-malformed sidecar is a supervisor bug and fails visibly: silently
    treating it as "no effects" would under-report a confined tool's writes.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"sandbox effects sidecar {path} is malformed JSON: {exc}") from exc
    if isinstance(raw, dict) and not raw.get("backend"):
        raw = {**raw, "backend": backend}
    try:
        return ObservedEffects.from_payload(raw)
    except ValueError as exc:
        raise ValueError(f"sandbox effects sidecar {path} does not match its schema: {exc}") from exc


def sandbox_stage_dir(helper_pid: int, helper_env: Mapping[str, str] | None) -> Path:
    """Resolve the pid-keyed sandbox helper staging directory for a confined helper."""
    env = helper_env or {}
    temp_base = Path(env.get("TMPDIR") or env.get("TEMP") or tempfile.gettempdir())
    return temp_base / f"voidcode-sandbox-{helper_pid}"


def _reap_sandbox_stage(stage: Path) -> None:
    with suppress(OSError):
        for child in stage.iterdir():
            with suppress(OSError):
                child.unlink()
        stage.rmdir()


def read_sandbox_report(
    stage: Path,
    *,
    fallback_effects: Path | None,
    backend: str,
    reap: bool = True,
) -> tuple[ObservedEffects | None, int | None]:
    """Read a settled sandbox stage ``report.json``; reap stage if requested and fall back cleanly."""
    report_path = stage / "report.json"
    try:
        text = report_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if reap:
            _reap_sandbox_stage(stage)
        return (None if fallback_effects is None else read_effects_file(fallback_effects, backend=backend)), None
    if reap:
        _reap_sandbox_stage(stage)
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"sandbox report {report_path} is malformed JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"sandbox report {report_path} is not a JSON object")
    exit_code = payload.get("exit_code")
    if exit_code is not None and type(exit_code) is not int:
        raise ValueError(f"sandbox report {report_path} has a non-integer exit_code: {exit_code!r}")
    raw_effects = payload.get("effects", {})
    if isinstance(raw_effects, dict) and not raw_effects.get("backend"):
        raw_effects = {**raw_effects, "backend": backend}
    try:
        effects = ObservedEffects.from_payload(raw_effects)
    except ValueError as exc:
        raise ValueError(f"sandbox report {report_path} effects do not match their schema: {exc}") from exc
    return effects, exit_code


def _child_env(baseline: dict[str, str], overrides: dict[str, str], *, scratch: str, cwd: str) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _ENV_BASELINE_KEYS:
        value = baseline.get(key)
        if value is not None:
            env[key] = value
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.setdefault("TERM", "xterm-256color")
    env["TMPDIR"] = scratch
    if os.name == "nt":
        env["TMP"] = scratch
        env["TEMP"] = scratch
    env["HOME"] = cwd
    for key, value in overrides.items():
        if key in _DROPPED_ENV_KEYS or key == "PYTHONSTARTUP" or (key.startswith("PYTHON") and key != "PYTHONIOENCODING"):
            continue
        env[key] = value
    return env
