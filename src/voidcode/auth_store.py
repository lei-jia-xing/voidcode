"""Stored provider credentials: the machine-global login store behind ``voidcode auth``.

The file-backed store implementation lives in
``capabilities.providers.native.file_store`` so capabilities can perform locked
mid-session OAuth token refreshes without importing the outer product layer.
This module binds that store to the product's machine-global ``auth.json`` path.
"""

from __future__ import annotations

from pathlib import Path

from ._paths import state_root
from .capabilities.providers.native.file_store import FileCredentialStore as AuthStore

AUTH_FILENAME = "auth.json"


def auth_path() -> Path:
    """The machine-global auth store, shared across workspaces (``--state-dir`` does not move it)."""
    return state_root() / AUTH_FILENAME


__all__ = [
    "AUTH_FILENAME",
    "AuthStore",
    "auth_path",
]
