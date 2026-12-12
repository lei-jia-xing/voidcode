"""Private configuration snapshot files: the product layer's credential-bearing store.

The core names the layout (`PRIVATE_DIR_NAME`) and consumes snapshots through
the `PrivateSnapshotStore` protocol; writing them with 0600 files and failing
visibly on a missing or divergent snapshot is the product layer's IO concern.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path

from voidcode.core.activation import PRIVATE_DIR_NAME
from voidcode.core.storage.store import canonical_json
from voidcode.sdk.json_values import json_wire_object


class FilePrivateSnapshotStore:
    """One revision-keyed JSON snapshot file per admitted generation."""

    def __init__(self, state_dir: Path) -> None:
        self._state_dir = Path(state_dir)

    def path(self, revision_id: str) -> Path:
        return self._state_dir / PRIVATE_DIR_NAME / f"{revision_id}.json"

    def write(self, revision_id: str, snapshot: Mapping[str, object]) -> Path:
        """Persist credential-bearing configuration once per revision identity, never overwriting one."""
        directory = self._state_dir / PRIVATE_DIR_NAME
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        target = self.path(revision_id)
        text = canonical_json(snapshot)
        if target.exists():
            if target.read_text(encoding="utf-8") != text:
                raise ValueError(f"private configuration snapshot for revision {revision_id} already exists with other content")
            return target
        temporary = directory / f".{revision_id}.{os.getpid()}.tmp"
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(text)
            try:
                os.link(temporary, target)
            except FileExistsError as exc:
                if target.read_text(encoding="utf-8") != text:
                    raise ValueError(f"private configuration snapshot for revision {revision_id} already exists with other content") from exc
        finally:
            temporary.unlink(missing_ok=True)
        return target

    def load(self, revision_id: str) -> Mapping[str, object]:
        """Load the private configuration a stored revision was admitted with, or fail visibly."""
        path = self.path(revision_id)
        if not path.is_file():
            raise FileNotFoundError(
                f"private configuration snapshot is missing for the active revision {revision_id} ({path}); "
                "restore it from backup or start a fresh state directory"
            )
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"private configuration snapshot {path} is not an object")
        return json_wire_object(payload)
