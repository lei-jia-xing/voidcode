# SQLite Plugin (`sqlite`)

Optional read-only `sqlite://` resource plugin for inspecting workspace-confined SQLite database schemas and table rows.

## URIs

- `sqlite://<path>`: Summarize tables, views, and indexes from `sqlite_master`.
- `sqlite://<path>#<table>` (or `sqlite://<path>/<table>` after `.db`/`.sqlite`/`.sqlite3`): Preview rows as tab-separated text (`offset` = 1-based row offset, `limit` defaults to 50 and caps at 200).

## Safety

- Opens databases with `mode=ro` URI and a SQLite authorizer allowing only `SELECT`, `READ`, and `FUNCTION`.
- Workspace-confined database paths only; `byte_offset`/`byte_limit` are rejected.

## Configuration

Disabled by default. Enable in `voidcode.toml` with no plugin-specific keys:

```toml
[plugins.sqlite]
enabled = true
```
