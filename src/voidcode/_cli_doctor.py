"""Offline read-only environment diagnostics for ``voidcode doctor``."""

from __future__ import annotations

import os
import platform
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from . import __version__

if TYPE_CHECKING:
    from .config import Config

type DoctorStatus = Literal["ok", "warn", "error"]


def _locate_sandbox_helper() -> Path | None:
    override = os.environ.get("VOIDCODE_SANDBOX_HELPER")
    if override:
        candidate = Path(override)
        return candidate if candidate.is_file() else None
    package_root = Path(__file__).resolve().parent
    suffix = "voidcode-sandbox-helper.exe" if os.name == "nt" else "voidcode-sandbox-helper"
    for candidate in (package_root / "bin" / suffix, package_root / "native" / suffix):
        if candidate.is_file():
            return candidate
    return None


def _check_entry(name: str, status: DoctorStatus, summary: str, *, hint: str | None = None) -> dict[str, object]:
    item: dict[str, object] = {"name": name, "status": status, "summary": summary}
    if hint:
        item["hint"] = hint
    return item


def _check_runtime() -> dict[str, object]:
    return _check_entry(
        "runtime",
        "ok",
        f"voidcode {__version__} · Python {platform.python_version()} ({platform.system()})",
    )


def _check_workspace(workspace: Path) -> dict[str, object]:
    is_git = (workspace / ".git").exists()
    kind = "git workspace" if is_git else "directory"
    return _check_entry("workspace", "ok", f"{workspace} ({kind})")


def _check_config(workspace: Path) -> tuple[Config | None, dict[str, object]]:
    from .config import CONFIG_FILE_NAME, load_config

    cfg_path = workspace / CONFIG_FILE_NAME
    if not cfg_path.exists():
        return None, _check_entry(
            "config",
            "ok",
            f"no {CONFIG_FILE_NAME} found (using defaults)",
            hint=f"Create {CONFIG_FILE_NAME} to pin default model, providers, or policies.",
        )
    try:
        cfg = load_config(workspace, allow_missing=False)
    except (OSError, ValueError) as exc:
        return None, _check_entry("config", "error", f"{CONFIG_FILE_NAME}: {exc}")
    model_name = cfg.model.model or "(unset)"
    return cfg, _check_entry(
        "config",
        "ok",
        f"{CONFIG_FILE_NAME} valid · model={model_name} · approval={cfg.policy.approval_mode}",
    )


def _check_credentials(workspace: Path, cfg: Config | None) -> dict[str, object]:
    from ._cli_commands import _auth_store, _inspect_provider_credential
    from .capabilities.providers.native.credentials import AuthStoreError

    store = _auth_store()
    try:
        stored_map = store.read_all()
        stored_count = len(stored_map)
        store_err: str | None = None
    except AuthStoreError as exc:
        stored_count = 0
        store_err = str(exc)

    if store_err is not None:
        return _check_entry(
            "credentials",
            "error",
            f"auth store unreadable ({store.path}): {store_err}",
            hint="Fix or remove the corrupted credential store entry before authenticating.",
        )

    configured_model = cfg.model.model if cfg is not None else None
    if not configured_model:
        return _check_entry(
            "credentials",
            "warn",
            f"no default [model].model configured ({stored_count} stored login(s) in {store.path})",
            hint='Set `[model] model = "provider/model"` in voidcode.toml.',
        )

    provider_id = configured_model.partition("/")[0] if "/" in configured_model else configured_model
    code, payload = _inspect_provider_credential(
        workspace,
        provider_id,
        store=store,
        refresh_oauth=False,
        allow_non_store_id=True,
    )
    status_str = str(payload.get("status", "not_ready"))
    source = str(payload.get("source") or "none")
    if code == 0:
        return _check_entry(
            "credentials",
            "ok",
            f"provider {provider_id!r} ready via {source} ({stored_count} stored login(s))",
        )
    if code == 2:
        return _check_entry(
            "credentials",
            "error",
            f"provider {provider_id!r} credential invalid: {payload.get('error', 'unknown error')}",
            hint=f"Run `voidcode auth login {provider_id}` to replace the stored credential.",
        )
    return _check_entry(
        "credentials",
        "warn",
        f"provider {provider_id!r} has no credential configured ({status_str})",
        hint=f"Run `voidcode auth login {provider_id}` or export its API key environment variable.",
    )


def _check_sandbox(cfg: Config | None) -> dict[str, object]:
    from .core.sandbox import check_helper, native_backend

    if cfg is None or cfg.sandbox is None:
        return _check_entry("sandbox", "ok", f"unconfined (no [sandbox] section · host backend={native_backend()})")
    helper = _locate_sandbox_helper()
    if helper is None:
        return _check_entry(
            "sandbox",
            "error",
            f"sandbox mode={cfg.sandbox.mode!r} configured but native helper is missing",
            hint="Install or build `voidcode-sandbox-helper`, or remove `[sandbox]` from voidcode.toml.",
        )
    try:
        report: Mapping[str, object] = check_helper(helper)
    except ValueError as exc:
        return _check_entry("sandbox", "error", str(exc))
    backend_name = report.get("backend") or native_backend()
    return _check_entry(
        "sandbox",
        "ok",
        f"mode={cfg.sandbox.mode} · network={cfg.sandbox.effective_network} · backend={backend_name}",
    )


def _check_state(workspace: Path, state_dir: Path) -> dict[str, object]:
    from contextlib import closing

    from .core.storage import DATABASE_FILENAME, open_read_only
    from .core.storage._database import SCHEMA_VERSION, ForeignDatabaseError

    resolved_state = state_dir.resolve()
    if resolved_state.is_relative_to(workspace):
        return _check_entry(
            "state",
            "error",
            f"state directory ({resolved_state}) must be outside workspace ({workspace})",
            hint="Pass `--state-dir` outside the workspace directory.",
        )
    db_path = resolved_state / DATABASE_FILENAME
    if not db_path.exists():
        return _check_entry("state", "ok", f"{resolved_state} (database not initialized yet)")
    try:
        with closing(open_read_only(db_path)) as conn:
            row = conn.execute("SELECT COUNT(*) FROM sessions WHERE workspace = ?", (str(workspace),)).fetchone()
            total_sessions = int(row[0]) if row is not None else 0
    except (ForeignDatabaseError, sqlite3.Error, OSError) as exc:
        return _check_entry("state", "error", f"{db_path}: {exc}")
    size_bytes = db_path.stat().st_size
    return _check_entry(
        "state",
        "ok",
        f"{db_path} · schema v{SCHEMA_VERSION} · {total_sessions} session(s) · {size_bytes:,} bytes",
    )


def _check_plugins(workspace: Path, cfg: Config | None) -> dict[str, object]:
    from .config import PLUGIN_ID_PATTERN

    local_dir = workspace / ".voidcode" / "plugins"
    discovered: list[str] = []
    if local_dir.is_dir():
        for child in sorted(local_dir.iterdir()):
            if not child.is_dir() or not (child / "__init__.py").is_file():
                continue
            if PLUGIN_ID_PATTERN.fullmatch(child.name) is None:
                return _check_entry(
                    "plugins",
                    "error",
                    f"invalid discovered plugin directory name: {child.name!r}",
                )
            discovered.append(child.name)

    if cfg is not None:
        for plugin_id, entry in sorted(cfg.plugins.items()):
            if entry.enabled and entry.path is not None:
                target = workspace / entry.path
                if not target.is_dir() or not (target / "__init__.py").is_file():
                    return _check_entry(
                        "plugins",
                        "error",
                        f"configured plugin {plugin_id!r} missing package at {target}",
                    )
    local_note = f"{len(discovered)} workspace plugin(s): {', '.join(discovered)}" if discovered else "0 workspace plugins"
    return _check_entry("plugins", "ok", f"bundled defaults + {local_note}")


def inspect_doctor(workspace: Path, state_dir: Path) -> dict[str, object]:
    """Run offline read-only diagnostic checks for the workspace and state directory."""
    resolved_ws = workspace.resolve(strict=True)
    checks: list[dict[str, object]] = [
        _check_runtime(),
        _check_workspace(resolved_ws),
    ]
    cfg, cfg_check = _check_config(resolved_ws)
    checks.append(cfg_check)
    checks.append(_check_credentials(resolved_ws, cfg))
    checks.append(_check_sandbox(cfg))
    checks.append(_check_state(resolved_ws, state_dir))
    checks.append(_check_plugins(resolved_ws, cfg))

    statuses = {str(chk["status"]) for chk in checks}
    overall: DoctorStatus = "error" if "error" in statuses else "warn" if "warn" in statuses else "ok"
    return {
        "status": overall,
        "workspace": str(resolved_ws),
        "state_dir": str(state_dir.resolve()),
        "checks": checks,
    }
