"""Locate recorded workspaces without traversing user projects or private snapshots."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from ..core.storage import DATABASE_FILENAME, inspect_database
from ..core.storage._database import StorageError
from ..sdk.json_values import SHA256_PATTERN


@dataclass(frozen=True, slots=True)
class WorkspaceLocation:
    workspace: str
    state_dir: str
    present: bool


def inspect_inventory(root: Path, *, explicit: Path | None) -> tuple[list[WorkspaceLocation], list[str]]:
    if explicit is not None:
        directories = [explicit.resolve()]
    elif root.is_dir():
        directories = sorted(
            child
            for child in root.iterdir()
            if SHA256_PATTERN.fullmatch(child.name) and not child.is_symlink() and not child.is_junction() and child.is_dir()
        )
    else:
        directories = []
    locations: list[WorkspaceLocation] = []
    errors: list[str] = []
    for directory in directories:
        database = directory / DATABASE_FILENAME
        try:
            with inspect_database(database) as connection:
                paths = [str(row[0]) for row in connection.execute("SELECT workspace FROM workspace_state UNION SELECT workspace FROM sessions")]
            locations.extend(WorkspaceLocation(path, str(directory), Path(path).is_dir()) for path in paths)
        except (StorageError, sqlite3.Error, OSError) as exc:
            errors.append(f"{database}: {exc}")
    locations.sort(key=lambda entry: (entry.workspace, entry.state_dir))
    return locations, errors
