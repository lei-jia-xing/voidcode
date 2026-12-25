"""Workspace-specific product paths."""

import hashlib
import os
import sys
from pathlib import Path


def state_root() -> Path:
    """The machine-global VoidCode state root, shared by every workspace."""
    for key in ("XDG_STATE_HOME", "LOCALAPPDATA") if sys.platform == "win32" else ("XDG_STATE_HOME",):
        if (value := os.environ.get(key)) and Path(value).is_absolute():
            return Path(value) / "voidcode"
    return Path.home() / ".local" / "state" / "voidcode"


def state_directory(workspace: Path, *, allow_missing: bool = False) -> Path:
    identity = hashlib.sha256(os.fsencode(workspace.resolve(strict=not allow_missing))).hexdigest()
    return state_root() / identity
