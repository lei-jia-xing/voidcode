# Python client quickstart

Embed VoidCode in a Python application, automation script, or custom interface
using one async client API over the same runtime that powers the terminal UI.
Switch from an embedded core to an existing loopback server by changing only
the client constructor.

## Install and configure

The package requires Python 3.14. In your application's own virtual environment,
install the checkout as a library (installing only the isolated CLI tool does
not expose the import to another project's Python environment):

```sh
uv venv --python 3.14
uv pip install /path/to/voidcode
```

Configure a workspace using [voidcode.toml](../../docs/configuration.md) and
provider credentials. The client below uses that configuration and its approval
policy; it does not automatically grant permissions. A model request uses the
chosen provider (and may incur charges).

## A first turn

```python
import asyncio
from pathlib import Path

from voidcode.client import Client


async def main():
    async with Client.local(Path.cwd()) as client:
        session = await client.create_session()
        result = await session.run("Summarize this repository")
        print(session.id, result.status, result.output)


asyncio.run(main())
```

The context owns and closes the local core. History is stored in the usual
workspace state directory; optionally pass `state_dir=Path(...)` outside the
workspace for isolation. Save the session ID to continue that conversation in
a later process with `await client.session(saved_id)`. A session handle belongs
to its open client. Resolving an unknown ID never creates a session; call
`create_session()` explicitly for new work. Pass a `RunSpec` instead of a plain
prompt to set per-turn options such as `max_steps` or image attachments.

`result.status` is `completed`, `waiting`, `failed`, `interrupted`, or
`queued`. A waiting receipt may include typed `pending_approval`, `pending_ask`, or
`pending_composition` objects (these may coexist); a queued receipt acknowledges accepted work, not
a completed turn. Inspect the status and receipt rather than treating any
returned value as success. A refused client operation can raise the public
`ClientError` (message, `status_code`, and machine-readable `code`). A
provider/model failure can instead be a `RunResult` with `status="failed"`.
For example, an unknown session uses `unknown_session` (404); a handle whose
client has closed uses `client_closed` (no HTTP status, represented as 0).

## Request a JSON result

For an application that needs machine-readable final data, pass
`RunSpec(prompt, output_schema=...)` to `session.run` or `session.start`.
This is the normal agent turn, with its governed tool calls and approvals,
not a tool-free query or a provider-specific decoding mode. Check
`status == "completed"` and read `output_data`; a malformed terminal reply
is a failed result with `output_parse_error` and the original text in
`output`. Tool effects are not rolled back or automatically retried.
See the [structured run contract](../../docs/contracts/client-runs.md#request-structured-terminal-output)
for the complete example and durable resume semantics.

## Run the executable example

From a workspace whose configuration is ready, run the same client workflow
using [run.py](./run.py) and the Python environment where VoidCode is installed:

```sh
python /path/to/voidcode/examples/sdk-client/run.py --workspace . "Summarize this repository"
python /path/to/voidcode/examples/sdk-client/run.py --workspace . --session SESSION_ID "Continue the summary"
```

The example defaults to eight provider turns per request and prints the typed
receipt as JSON. It returns 0 only for a completed result, 2 for waiting or
queued work, and 1 for other non-completions. It deliberately does not resolve
approval/ask or retry a failed mutation automatically.

A server is another way to own the same workspace runtime. Start it in a separate
process (`--port 0` can choose a free loopback port):

```sh
voidcode -C /path/to/workspace serve --port 8000
```

The server announces its endpoint and the path of its private `server.json`
handoff, which contains the bearer token. Supply that token securely in the
example process's `VOIDCODE_SDK_TOKEN` environment variable (do not put it in
source or logs). The remote client attaches to the server's workspace and
does not choose its state directory.

```sh
python /path/to/voidcode/examples/sdk-client/run.py --server http://127.0.0.1:8000 --session SESSION_ID "Continue remotely"
```

The programmatic form is `Client.remote(endpoint, token=token)` in the same
async context manager. All shared session methods and result types are unchanged.
Closing a remote client releases its connection, not the server.

## Handle the receipt, not another prompt

For example, if a run parks on a tool approval, show its details to the
operator and wait for a real decision. Do not call `run` again to replay that
tool request. Once the operator decides, resume the existing request:

```python
from typing import Literal

from voidcode.client import Session
from voidcode.sdk import ApprovalDecision, RunResult


async def resume_approval(session: Session, parked: RunResult, decision: Literal["allow", "deny"]) -> RunResult:
    approval = parked.pending_approval
    if parked.status != "waiting" or approval is None or parked.session_id != session.id:
        raise ValueError("No parked tool approval in this session")
    # Present approval.call, approval.approval_preview and any
    # approval.policy_context to the operator before using their decision.
    return await session.resume(approval=ApprovalDecision(approval.request_id, decision))
```

Model asks and plugin confirmations have their own typed client methods;
approval request IDs are not interchangeable with those. See the
[client transport contract](../../docs/contracts/client-transport.md#the-two-decision-gates)
for decision and revision semantics.

## Inspect durable conversation history

Within an open client context, look up the saved conversation by full ID or
unique prefix. Page the typed transcript without loading the entire history:

```python
session = await client.session(saved_id)
cursor = 0
while True:
    page = await session.transcript(after_sequence=cursor, limit=100)
    for entry in page.entries:
        print(entry)
    if not page.has_more:
        break
    cursor = page.next_sequence
```

Advance the source cursor even when a page contains no projected entries.

## Observe and cancel independently

Use an owned subscription for live events or finite replay. It is a session
feed, not a run-scoped handle:

```python
async with session.events(after_sequence=cursor, follow=False) as events:
    async for frame in events:
        print(frame)
```

The first frame is normally a bounded head; subsequent frames carry ordered
events. Keep the last sequence you actually apply, not the session tip in the
head. A terminal error frame is a failure, not a new cursor. With
`follow=False` the subscription ends at its captured tip. For an ongoing UI,
omit that option and consume events concurrently with `await session.run(...)`.
The context manager closes the subscription even when its consumer stops early.

An event consumer stopping or timing out **does not stop model work**.
Canceling the await of a run also does not imply a cancellation of work that
was already admitted. To really stop the model turn, explicitly call
`await session.cancel()`. Do not retry a mutation solely because its await
timed out; inspect session history or stop it first. The client context owns
outstanding operations and waits for them when closing. A caller that needs
to stop in-flight work should request cancellation before exiting the context.

See the [stream recovery and flow-control contract](../../docs/contracts/client-transport.md#event-subscriptions-and-recovery).

For registering agent tools, commands and views, see the separate
[plugin SDK author contract](../../docs/contracts/plugin.md).
