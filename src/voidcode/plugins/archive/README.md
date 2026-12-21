# Archive Plugin (`archive`)

Optional read-only `archive://` resource plugin for inspecting workspace-confined zip (`.zip`, `.whl`, `.jar`) and tar (`.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.tbz2`, `.tar.xz`, `.txz`) archives.

## URIs

- `archive://<path>`: List entries in the archive (bounded to 2,000 entries).
- `archive://<path>!<member>`: Read one UTF-8 text member inside the archive with line paging (`offset`, `limit`).

## Safety Limits

- Workspace-confined archive resolution only; no `byte_offset`/`byte_limit`.
- Member reads refuse symlinks, hardlinks, directories, binary data (NUL in first 4 KiB), members over 512 KiB, and zip compression ratios over 100x.

## Configuration

Disabled by default. Enable in `voidcode.toml` with no plugin-specific keys:

```toml
[plugins.archive]
enabled = true
```
