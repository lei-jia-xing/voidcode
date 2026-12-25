"""Read-only comparison between the active generation and the workspace on disk."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .bootstrap import ApprovalMode, preview_config_digest
from .config import CONFIG_FILE_NAME, load_config


@dataclass(frozen=True, slots=True)
class ConfigStatus:
    state: Literal["current", "pending", "invalid", "unavailable"]
    summary: str
    hint: str | None = None


def compare_workspace_config(
    workspace: Path, revision: str, payload: Mapping[str, object], *, approval_mode: ApprovalMode | None = None, bare: bool = False
) -> ConfigStatus:
    recorded_digest = payload.get("private_config_sha256")
    if not isinstance(recorded_digest, str) or re.fullmatch(r"[0-9a-f]{64}", recorded_digest) is None:
        return ConfigStatus(
            "unavailable",
            f"Recorded revision {revision} lacks a valid configuration fingerprint; active configuration cannot be compared.",
            "Restore the recorded state from backup or start with a fresh --state-dir.",
        )
    model_section = payload.get("model")
    model = model_section.get("model") if isinstance(model_section, Mapping) else None
    active = f"Active revision {revision}: model={model or '(unset)'!r}"
    try:
        desired = load_config(workspace, allow_missing=payload.get("implicit_default_config") is True)
        candidate_digest = preview_config_digest(desired, workspace, approval_mode=approval_mode, bare=bare)
    except ValueError, OSError:
        return ConfigStatus(
            "invalid",
            f"{active}; the workspace configuration could not be prepared for reload.",
            f"Run voidcode doctor and check {CONFIG_FILE_NAME}. New turns still use the active revision.",
        )
    if candidate_digest == recorded_digest:
        return ConfigStatus("current", f"{active}; workspace configuration matches.")
    return ConfigStatus(
        "pending",
        f"{active}; pending configuration differs from the active revision (file model={desired.model.model or '(unset)'!r}).",
        f"Use /reload in an idle session, or voidcode rpc invoke latest reload --expected-revision {revision}.",
    )
