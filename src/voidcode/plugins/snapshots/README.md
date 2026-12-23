# Snapshots Plugin (`snapshots`)

Captures workspace-confined pre-change file snapshots into Core's CAS artifact store before governed `ToolEffect.WRITE` tools modify disk in root/fork sessions, tracks external side-effect boundaries (`ToolEffect.EXECUTE` such as `shell_exec`/`eval` and `ToolEffect.SPAWN` such as `task`/`task_batch` whose mutations are outside tracked snapshots), and supports safe file-level preview and restore across `/rewind`.

## Commands

- `/snapshots` (`snapshots`, `READ`): Inspect tracked changes, external execution caveats, and restore actions.
- `/diff` (`snapshots.diff`, `READ`): Show unified diffs of tracked workspace file changes against CAS pre-images (omits binary/oversized/uncaptured entries visibly) with a restore action. (`Alt+D` stays reserved for composer delete-word-forward.)
- `snapshots.preview` (`READ`, `entry=None`): Compute a dry-run `RestorePlan` (`restore`, `delete`, `clean`, `conflict`, `uncaptured`, `external_warnings`) back to `through_sequence`.
- `snapshots.restore` (`WRITE`, `entry=None`): Restore/delete tracked files cleanly inside the workspace without rewinding conversation history, with disk conflict protection (`include_conflicts=true` to force overwrite) and `ConfirmationRequest` when invoked by non-user actors. Reachable via the restore actions in `/snapshots` and `/diff`, or standalone via `voidcode rpc invoke <session> snapshots.restore --arguments '{"through_sequence": <seq>}' --expected-revision <rev>`.

## Configuration

```toml
[plugins.snapshots]
enabled = true
max_file_bytes = 2097152 # optional max bytes per pre-image snapshot (default 2 MiB)
max_entries = 400        # optional bounded ledger entries retained in workspace state
```
