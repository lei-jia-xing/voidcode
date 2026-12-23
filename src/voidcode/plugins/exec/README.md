# exec

Shell execution and supervised background processes inside the workspace.

This package is a thin adapter: `create_plugin` forwards to the shared `voidcode.capabilities.exec` factory.

## Surface

- Tool `shell_exec` (`command`, optional `description`, `timeout` 1–600s, default 120s, `auto_background` default true). Effects `EXECUTE`. When `auto_background` is true on a supervised runtime, foreground commands that exceed `timeout` or receive user steering transition smoothly into `proc://<id>` under `ProcessHost` with captured prefix output (returns `ToolFailure(..., execution=ConfirmedStop(...))` on steering or `ToolSuccess` on timeout), keeping the process group managed by `Core.close()`. Fast commands return bounded model-visible stdout/stderr pages and typed artifact references. Raw capture stores each stream once with a `text/plain; charset=utf-8` claim so Core can project a bounded text page; the stored bytes are never normalized or re-encoded, and invalid UTF-8 is replaced only in that projection.
- Tool `background_process` with `op` `start` | `wait` | `ps` | `logs` | `send` | `stop`. Effects `EXECUTE`. `start` takes `command`, optional `description`, `ready_pattern`/`ready_timeout` (1–30s), and optional regex `notify_pattern` (emits incremental matched lines via `exec` context alerts and wakes `wait` early with `status="pattern_matched"`); `wait` requires `timeout_seconds` (1–30s) and returns completion, pattern match, timed-out/still-running, or cancelled status without stopping the process; `logs` pages lines (`stream`, `offset`, `limit` ≤ 500); `send` writes stdin; `stop` terminates the whole process group. `SPAWN` is reserved for delegation, not OS-process effects.
- `ps` renders every visible process in its model text as `id (proc://id): state`, plus exit code, description, and command. Each row is character-capped and the whole text is render-budget bounded; omitted rows are disclosed and the typed body retains them. Rows and persisted records are filtered to the caller's session; another session's id is indistinguishable from an unknown id. Private spool paths stay out of model text.
- `start` checks cancellation after the spawn, after persisting the identity, and after the readiness wait. A cancelled start stops the process group through the core service; when the stop is confirmed the persisted record is marked exited. It never returns a success note for a cancelled readiness wait. `wait` cancellation only ends the wait; the process remains under supervision and can be checked with `ps`, `logs`, or explicitly terminated with `stop`.
- `send` accepts at most 64 KiB per call (schema `maxLength` in characters, plus an exact UTF-8 byte check). The core write is non-blocking and bounded by a deadline and the lease's cancel event, so it cannot park a writer thread; a partial write returns the exact accepted byte count as a failure.
- `logs` puts the real `next_offset` / `next_offsets` values in model text and enforces a per-line character cap plus a total rendered-byte budget, so one 500-line page cannot overflow the model projection. `truncated` means the page was clipped, the scan cap was hit, or a next page exists; it is never set by `offset > 0` alone. When the 8 MiB scan cap is hit, guidance points at `proc://<id>[/stderr]` with `byte_offset=...` and never at a spool path.

## Resource URIs

- `background_process start` returns `resource_uri` as `proc://<opaque-id>`. `read proc://` lists only process records visible to the caller's session; `read proc://<id>` returns current status and a stdout byte page.
- `read proc://<id>/stderr` selects stderr. This is a VoidCode-specific adaptation to the existing two-stream process API, not a copied OMP route; the root URI is stdout and there is no `/stdout` alias.
- The inventory accepts `read` line `offset`/`limit`; process output accepts only `byte_offset`/`byte_limit`. Public `read` admits byte limits from 4 through `MAX_RESOURCE_PAGE_BYTES` before dispatch. An omitted byte limit uses `MAX_RESOURCE_PAGE_BYTES` (leaving room for the text envelope), not the host's larger internal page bound; explicit limits still reach Core unchanged where `ProcessOutput` enforces its separate 256 KiB page bound. Either validation rejects visibly rather than silently clipping.
- Process byte offsets address captured raw bytes. Valid UTF-8 is returned without replacement or newline normalization; pages that are not valid UTF-8 are shown as exact hex. `ProcessOutput.eof` means the page reached the current captured end, not that the process exited. `running` is separate; at a running captured end there is no immediate next page, and `current_end_byte_offset` is the position to reread after output advances.
- Resource bodies contain no command, PID, environment, or private log path. Reads use only the current Core's owner- and session-scoped process status/output APIs; they never bind, signal, or control a process. If a record is no longer supervised, current liveness is unknown and logs are unavailable; only records with persisted session attribution are shown.


## Configuration

Optional plugin-only keys (strict; injected keys ignored):

- `auto_background` (bool, default `true`): when `false`, disables `shell_exec` auto-backgrounding globally (even if a tool call passes `auto_background=true`), terminating timed-out or cancelled foreground commands and reporting partial capture.

See [configuration](../../../../docs/configuration.md) for global config.

## Behavior and limits

- Both tools run under the core's process lease, which owns process groups, per-stream capture bounds, and timeout/cancellation. The tools own the contract around it: timeout validation, preview/artifact split, and failure shapes.

- The process service currently captures bounded bytes in memory, then decodes UTF-8 with replacement and normalizes line endings before shell artifacts are stored. These references recover captured text, not byte-identical raw subprocess streams; see the SDK raw/streaming capture gap.
- Shell and web summaries use `EmptyOutput` plus typed text references. Core pages only explicitly out-of-line content into the model budget; `TextOutput.text` stays the producer-selected page. Structured bodies are not duplicated beside selected text and remain recoverable through the canonical result URI when omitted.
- Persisted background-process records are history. A reload swaps the plugin runtime, not the Core-lifetime `ProcessHost`: jobs started before the reload remain listed by `ps`, readable by `logs`, writable by `send`, and stoppable by `stop`. Only `Core.close()` is the owner shutdown that stops the whole set. Exited entries are retained up to 64 per owner/session, after which LRU eviction keeps an in-memory `EvictedJob` tombstone summary (`tail_preview <= 512` bytes, `exit_code`, `evicted_at`) surfaced by `ps`, `logs`, `wait`, `stop`, and `proc://`. Supervised spawns stamp `VOIDCODE_SESSION_EXEC=<session_id>`, allowing cross-platform `psutil` identity verification to mark surviving processes as `orphan (post-restart)` after an unclean Core restart while keeping `proc://` honest about missing supervision. Legacy records without session attribution are not listed. Deactivation runs `prepare_exec_deactivation`.
