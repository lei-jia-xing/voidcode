"""Workspace-specific product paths."""

import hashlib
import os
import sys
from pathlib import Path


def state_root() -> Path:
    """The machine-global VoidCode state root, shared by every workspace."""
    raw_root = (os.environ.get("XDG_STATE_HOME") or (os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None) or "").strip()
    root = Path(raw_root) if raw_root else Path.home() / ".local" / "state"
    return root / "voidcode"


def state_directory(workspace: Path) -> Path:
    identity = hashlib.sha256(os.fsencode(workspace.resolve(strict=True))).hexdigest()
    return state_root() / identity


SANDBOX_HELPER_HINT = "Install voidcode-sandbox-helper separately and set VOIDCODE_SANDBOX_HELPER to its executable path."


def locate_sandbox_helper() -> Path | None:
    """Resolve the explicit helper or an existing installation-local binary. Never search the working directory."""
    override = os.environ.get("VOIDCODE_SANDBOX_HELPER")
    if override:
        candidate = Path(override)
        return candidate.resolve() if candidate.is_file() else None
    package_root = Path(__file__).resolve().parent
    suffix = "voidcode-sandbox-helper.exe" if os.name == "nt" else "voidcode-sandbox-helper"
    for candidate in (package_root / "bin" / suffix, package_root / "native" / suffix):
        if candidate.is_file():
            return candidate
    return None
