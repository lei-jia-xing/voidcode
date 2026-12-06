"""Optional read-only ``sqlite://`` resource plugin using ``mode=ro`` and strict authorizer."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote

from voidcode.capabilities.files._common import resolve_workspace_path
from voidcode.capabilities.resource_pages import raise_if_cancelled, render_text_resource_page
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.resources import (
    ResourcePage,
    ResourceReadCaller,
    ResourceReader,
    ResourceReaderServices,
    ResourceReadRequest,
    ResourceSchemeCaps,
)

_MAX_PREVIEW_ROWS = 200
_DEFAULT_PREVIEW_ROWS = 50
_ALLOWED_ACTIONS = frozenset({sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION})


def _readonly_authorizer(action: int, _arg1: str | None, _arg2: str | None, _db: str | None, _trigger: str | None) -> int:
    return sqlite3.SQLITE_OK if action in _ALLOWED_ACTIONS else sqlite3.SQLITE_DENY


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    conn.set_authorizer(_readonly_authorizer)
    return conn


def _split_db_and_table(spec: str) -> tuple[str, str | None]:
    clean = spec.lstrip("/")
    if "#" in clean:
        path_part, _, table = clean.partition("#")
        return path_part, table or None
    for marker in (".sqlite3/", ".sqlite/", ".db/"):
        idx = clean.lower().find(marker)
        if idx >= 0:
            split_at = idx + len(marker) - 1
            return clean[:split_at], clean[split_at + 1 :] or None
    return clean, None


def _render_cell(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bytes):
        return f"<blob {len(value)} bytes>"
    return json.dumps(value, ensure_ascii=False) if isinstance(value, str) and "\t" in value else str(value)


def _schema_summary(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE type IN ('table', 'view', 'index') AND name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()
    if not rows:
        return "(empty database schema)\n"
    lines = [f"[{kind}] {name}\n  {sql or '(no SQL)'}" for kind, name, sql in rows]
    return "\n".join(lines) + "\n"


def _table_preview(conn: sqlite3.Connection, table: str, *, offset: int, limit: int) -> str | None:
    found = conn.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
        (table,),
    ).fetchone()
    if found is None:
        return None
    quoted = '"' + table.replace('"', '""') + '"'
    cur = conn.execute(f"SELECT * FROM {quoted} LIMIT ? OFFSET ?", (limit, offset - 1))
    headers = [desc[0] for desc in (cur.description or ())]
    rows = cur.fetchall()
    lines = ["\t".join(headers)]
    lines.extend("\t".join(_render_cell(cell) for cell in row) for row in rows)
    return "\n".join(lines) + "\n"


def read_sqlite_resource(
    request: ResourceReadRequest,
    caller: ResourceReadCaller,
    _services: ResourceReaderServices,
) -> ResourcePage | None:
    raise_if_cancelled(caller)
    if request.byte_offset is not None or request.byte_limit is not None:
        raise ValueError("sqlite:// does not support byte_offset or byte_limit")

    spec = request.uri[len("sqlite://") :]
    raw_path, table = _split_db_and_table(spec)
    if not raw_path.strip():
        raise ValueError("sqlite:// URI requires a database file path")

    db_path, relative = resolve_workspace_path(caller.workspace, unquote(raw_path), allow_outside_workspace=False)
    if not db_path.is_file():
        return None

    with closing(_open_readonly(db_path)) as conn:
        if table is None:
            text = _schema_summary(conn)
            return render_text_resource_page(
                uri=request.uri,
                text=text,
                resource_type="sqlite_schema",
                offset=request.offset,
                limit=request.limit,
                extra_body={"database": relative},
            )
        row_limit = min(request.limit or _DEFAULT_PREVIEW_ROWS, _MAX_PREVIEW_ROWS)
        preview = _table_preview(conn, unquote(table), offset=request.offset, limit=row_limit)
        if preview is None:
            return None
        return render_text_resource_page(
            uri=request.uri,
            text=preview,
            resource_type="sqlite_table",
            offset=1,
            limit=row_limit + 1,
            extra_body={"database": relative, "table": unquote(table), "row_offset": request.offset, "row_limit": row_limit},
        )


SQLITE_READER = ResourceReader(
    scheme="sqlite",
    handler=read_sqlite_resource,
    capabilities=ResourceSchemeCaps(
        scheme="sqlite",
        enumerable=False,
        searchable=False,
        line_paging=True,
        byte_paging=False,
        detail="Read-only SQLite schema and table row inspection via mode=ro and authorizer.",
    ),
)


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    unknown = sorted(set(config or {}) - {"providers"})
    if unknown:
        raise ValueError(f"sqlite config does not support field: {unknown[0]}")
    return Plugin(resource_readers=(SQLITE_READER,))
