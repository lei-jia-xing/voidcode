# Loop Guard Plugin (`loop_guard`)

Bundled `before_turn` plugin that detects consecutive repeated failing tool batches within a single run using typed SDK facts (`core.user_message` / `InvocationFinishedFact`).

## Behavior

- Tracks per-session, per-run streaks of failing `(tool_name, arguments_digest)` signatures and all-`tool_unavailable` batches.
- Resets streaks when a batch succeeds, recovers a previously failing signature, or is interrupted.
- At `warn_after` consecutive batches, injects a dynamic `ContextContribution` warning.
- At `stop_after` consecutive batches, returns `TurnAbort` to stop the run.
- Raises explicitly if `read_facts` reports `has_more=True` without advancing `next_sequence`.

## Configuration

```toml
[plugins.loop_guard.config]
warn_after = 3   # 1..50, must be <= stop_after
stop_after = 5   # 1..100
```
