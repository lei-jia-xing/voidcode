Dispatch bounded independent child work as one background group.

Usage:
- Pass tasks with 1-100 items. Every item requires prompt and accepts optional label, tool_allowlist, max_steps, subagent_type (a builtin or workspace custom child profile), and result_schema (one JSON Schema object the child's final result must match; reads report validated data, parse_error, or structured_unavailable).
- max_steps, when supplied per item, caps only that item's initial run; it is not a child-session lifetime cap.
- Pass context with optional shared background declared once for the whole group. It is merged into every item's prompt under fixed "Shared context" and "Task" labels; an absent or blank context leaves item prompts byte-identical. Context applies to a spawn only and is never stored or inherited by later calls.
- Every item is validated before anything is created; each valid item is then admitted, subject to core spawn limits (depth, chain quota, and scope), under one fresh group id. Core limits can produce a partial group.
- A result with partial=true lists the created and the failed items. Created children stay recorded and are never retried or cancelled automatically.
- Items must be independent: nested delegation, dependencies, keep-alive, and automatic whole-group cancellation are not supported. Each child's completion is delivered to this session automatically as an untrusted notice; use the no-argument wait tool to receive undelivered results across owned children.
- Read the group with operation="output" and parallel_group_id: it first reports exact current-run outcomes without waiting; if none are ready it waits for the first result. Returned older runs keep their exact run_id while pending current runs are listed separately. Output includes the immutable artifact URI and a bounded page; page an individual child with task(operation="history"|"output") and its task_id.

Example: task_batch(tasks=[{"prompt":"Find the opening hours in the visitor guide"},{"prompt":"Summarize transport options from the visitor guide"}])
