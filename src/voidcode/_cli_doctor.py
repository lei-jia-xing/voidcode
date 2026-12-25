"""Offline read-only environment diagnostics for ``voidcode doctor``."""

from __future__ import annotations

import json
import os
import platform
import shutil
import sqlite3
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from . import __version__

if TYPE_CHECKING:
    from .config import Config

type DoctorStatus = Literal["ok", "warn", "error"]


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
        return None, _check_entry("config", "error", f"{CONFIG_FILE_NAME}: {' '.join(str(exc).split())}")
    model_name = cfg.model.model or "(unset)"
    return cfg, _check_entry(
        "config",
        "ok",
        f"{CONFIG_FILE_NAME} valid · model={model_name} · approval={cfg.policy.approval_mode}",
    )


def _check_credentials(workspace: Path, cfg: Config | None) -> dict[str, object]:
    from ._cli_commands import _auth_store, _inspect_provider_credential
    from .bootstrap import bundled_sources, discover_plugin_entries, merged_entries
    from .capabilities.providers.native.credentials import AuthStoreError
    from .capabilities.providers.registry import PROVIDER_TABLE_BY_ID
    from .config import resolve_providers

    store = _auth_store()
    try:
        stored_map = store.read_snapshot()
    except (AuthStoreError, OSError) as exc:
        return _check_entry(
            "credentials",
            "error",
            f"auth store unreadable ({store.path}): {exc}",
            hint="Fix or remove the corrupted credential store entry before authenticating.",
        )

    native_enabled = False
    if cfg is not None:
        try:
            resolve_providers(cfg, use_environment=True, discover=True, stored_credentials=stored_map)
        except ValueError as exc:
            return _check_entry(
                "credentials",
                "error",
                str(exc),
                hint="Fix the [providers.*] entry in voidcode.toml.",
            )
        targets: list[tuple[str, str]] = []
        if cfg.model.model is not None:
            targets.append(("model.model", cfg.model.model))
        for role, role_target in cfg.model.roles.as_mapping().items():
            targets.append((f"model.roles.{role}", role_target))
        try:
            discovered = discover_plugin_entries(workspace)
        except OSError, ValueError:
            # A separate doctor check describes invalid source discovery.
            discovered = {}
        entries = merged_entries(cfg, bundled_sources(), discovered)
        native_entry = entries.get("providers")
        native_enabled = native_entry is not None and native_entry.enabled and native_entry.path is None
        external_plugins = any(entry.enabled and entry.path is not None for entry in entries.values())
        if not external_plugins:
            unregistered = sorted(name for name in cfg.providers if not (native_enabled and name in PROVIDER_TABLE_BY_ID))
            if unregistered:
                return _check_entry(
                    "credentials",
                    "error",
                    f"configured provider {unregistered[0]!r} has no known registration",
                    hint="Enable a plugin that registers this provider, or remove its configuration.",
                )
        for field_name, target in targets:
            target_provider = target.partition("/")[0]
            builtin = native_enabled and target_provider in PROVIDER_TABLE_BY_ID
            if not builtin and target_provider not in cfg.providers and not external_plugins:
                return _check_entry(
                    "credentials",
                    "error",
                    f"{field_name} references unknown provider {target_provider!r}",
                    hint="Use a built-in provider id or configure a plugin that registers the custom provider.",
                )

    stored_count = len(stored_map)
    configured_model = cfg.model.model if cfg is not None else None
    if not configured_model:
        return _check_entry(
            "credentials",
            "warn",
            f"no default [model].model configured ({stored_count} stored login(s) in {store.path})",
            hint='Set `[model] model = "provider/model"` in voidcode.toml.',
        )

    provider_id = configured_model.partition("/")[0]
    if not native_enabled or provider_id not in PROVIDER_TABLE_BY_ID:
        return _check_entry(
            "credentials",
            "warn",
            f"custom provider {provider_id!r} readiness is not verified offline",
            hint="Provider registration and its declared configuration requirements are checked at actual admission.",
        )
    code, payload = _inspect_provider_credential(
        workspace,
        provider_id,
        config=cfg,
        stored_credentials=stored_map,
        allow_non_store_id=True,
    )
    status_str = str(payload.get("status", "not_ready"))
    source = str(payload.get("source") or "none")
    if code == 0:
        return _check_entry(
            "credentials",
            "ok",
            f"file provider {provider_id!r} credential available via {source} ({stored_count} stored login(s))",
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
    if cfg is None or cfg.sandbox is None:
        return _check_entry("sandbox", "ok", "unconfined (no [sandbox] section)")
    from .extensions.sandbox import SANDBOX_HELPER_HINT, probe_helper

    try:
        _, backend_name = probe_helper()
    except ValueError as exc:
        raw = str(exc)
        summary = raw.removesuffix(SANDBOX_HELPER_HINT).rstrip(" .") if raw.endswith(SANDBOX_HELPER_HINT) else raw
        return _check_entry("sandbox", "error", summary, hint=SANDBOX_HELPER_HINT)
    return _check_entry(
        "sandbox",
        "ok",
        f"mode={cfg.sandbox.mode} · network={cfg.sandbox.effective_network} · backend={backend_name}",
    )


def _check_state(workspace: Path, state_dir: Path) -> Iterator[dict[str, object]]:
    from .config_status import compare_workspace_config
    from .core.storage import DATABASE_FILENAME, inspect_database
    from .core.storage._database import SCHEMA_VERSION, DatabaseChangedError, StorageError, read_workspace_revision

    resolved_state = state_dir.resolve()
    if resolved_state.is_relative_to(workspace):
        yield _check_entry(
            "state",
            "error",
            f"state directory ({resolved_state}) must be outside workspace ({workspace})",
            hint="Pass `--state-dir` outside the workspace directory.",
        )
        return
    db_path = resolved_state / DATABASE_FILENAME
    if not db_path.exists():
        yield _check_entry("state", "ok", f"{resolved_state} (database not initialized yet)")
        return
    try:
        with inspect_database(db_path) as conn:
            total_sessions = conn.execute("SELECT COUNT(*) FROM sessions WHERE workspace = ?", (str(workspace),)).fetchone()[0]
            revision, payload, _ = read_workspace_revision(conn, str(workspace))
            size = db_path.stat().st_size
    except DatabaseChangedError as exc:
        yield _check_entry("state", "warn", str(exc), hint="Run doctor again for a consistent count.")
        return
    except (StorageError, sqlite3.Error, OSError) as exc:
        yield _check_entry("state", "error", f"{db_path}: {exc}")
        return
    yield _check_entry(
        "state",
        "ok",
        f"{db_path} · schema v{SCHEMA_VERSION} · {total_sessions} session(s) · {size:,} bytes",
    )
    if revision is not None and payload is not None:
        active = compare_workspace_config(workspace, revision, payload)
        status: DoctorStatus = "ok" if active.state == "current" else "error" if active.state == "unavailable" else "warn"
        yield _check_entry("active_config", status, active.summary, hint=active.hint)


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


def _browser_cache(workspace: Path, package: Path) -> Path:
    override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if override == "0":
        return package / ".local-browsers"
    if override:
        return workspace / override
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "ms-playwright"


def _headless_revision(package: Path) -> str:
    """The headless-only install has its own revision and executable."""
    manifest = json.loads((package / "browsers.json").read_bytes())
    if isinstance(manifest, dict) and isinstance(manifest.get("browsers"), list):
        for browser in manifest["browsers"]:
            if isinstance(browser, dict) and browser.get("name") == "chromium-headless-shell":
                revision = browser.get("revision")
                if isinstance(revision, str) and revision.isascii() and revision.isdecimal():
                    return revision
    raise ValueError("no Chromium headless shell revision in the Playwright manifest")


def _browser_checks(workspace: Path) -> Iterator[dict[str, object]]:
    install = "Run `python -m playwright install chromium --only-shell` in the VoidCode environment."
    try:
        from playwright import async_api
    except (ImportError, OSError) as exc:
        yield _check_entry("browser.playwright", "error", f"Playwright unavailable ({exc})", hint=f"Install the browser extra. {install}")
        return
    package = Path(async_api.__file__).resolve().parents[1] / "driver" / "package"
    yield _check_entry("browser.playwright", "ok", "Playwright installed")
    try:
        revision = _headless_revision(package)
    except (OSError, ValueError) as exc:
        yield _check_entry("browser.chromium", "error", f"Cannot determine the Chromium revision ({exc})", hint="Reinstall the browser extra.")
        return
    directory = _browser_cache(workspace, package) / f"chromium_headless_shell-{revision}"
    suffix = ".exe" if os.name == "nt" else ""
    for name in ("chrome-headless-shell", "headless_shell"):
        for executable in directory.glob(f"*/{name}{suffix}"):
            if executable.is_file() and os.access(executable, os.X_OK):
                yield _check_entry("browser.chromium", "ok", f"Chromium headless shell {revision} at {executable}")
                return
    yield _check_entry("browser.chromium", "error", f"Missing executable for Chromium headless shell {revision} in {directory}", hint=install)


def _grammar_check() -> dict[str, object]:
    try:
        import tree_sitter_language_pack as pack

        languages = pack.available_languages()
    except (ImportError, OSError, RuntimeError) as exc:
        return _check_entry("repo_map.grammars", "error", f"tree-sitter-language-pack unavailable ({exc})", hint="Install the syntax extra.")
    if not languages:
        return _check_entry(
            "repo_map.grammars",
            "error",
            "No local tree-sitter grammars",
            hint="Install the required grammars, e.g. `python -c \"import tree_sitter_language_pack as p; p.download(['python'])\"`.",
        )
    sample = ", ".join(languages[:8]) + (", …" if len(languages) > 8 else "")
    return _check_entry("repo_map.grammars", "ok", f"{len(languages)} local tree-sitter grammars ({sample})")


def _plugin_dependencies(workspace: Path, cfg: Config) -> Iterator[dict[str, object]]:
    for plugin_id, entry in sorted(cfg.plugins.items()):
        if not entry.enabled or entry.path is not None:
            continue
        if plugin_id == "browser":
            yield from _browser_checks(workspace)
        elif plugin_id == "repo_map":
            yield _grammar_check()
        elif plugin_id == "forge" and entry.config.get("backend") == "cli":
            if executable := shutil.which("gh"):
                yield _check_entry("forge.gh", "ok", f"GitHub CLI at {executable}")
            else:
                yield _check_entry(
                    "forge.gh", "error", "GitHub CLI (gh) missing from PATH", hint="Install gh or set plugins.forge.config.backend='http'."
                )


def inspect_doctor(workspace: Path, state_dir: Path, *, plugins: bool = False) -> dict[str, object]:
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
    checks.extend(_check_state(resolved_ws, state_dir))
    checks.append(_check_plugins(resolved_ws, cfg))
    if plugins and cfg is not None:
        checks.extend(_plugin_dependencies(resolved_ws, cfg))

    statuses = {str(chk["status"]) for chk in checks}
    overall: DoctorStatus = "error" if "error" in statuses else "warn" if "warn" in statuses else "ok"
    return {
        "status": overall,
        "workspace": str(resolved_ws),
        "state_dir": str(state_dir.resolve()),
        "checks": checks,
    }
