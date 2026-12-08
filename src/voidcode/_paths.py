"""Workspace-specific product paths."""

import hashlib
import os
import sys
from pathlib import Path


def state_directory(workspace: Path) -> Path:
    identity = hashlib.sha256(os.fsencode(workspace.resolve(strict=True))).hexdigest()
    raw_root = (os.environ.get("XDG_STATE_HOME") or (os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None) or "").strip()
    root = Path(raw_root) if raw_root else Path.home() / ".local" / "state"
    return root / "voidcode" / identity
