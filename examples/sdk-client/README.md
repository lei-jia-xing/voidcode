# Python client quickstart

Embed VoidCode in a Python application, automation script, or custom interface
using the same typed client that powers the terminal UI. There is one runtime
and one client contract; you can switch from an embedded core to an existing
loopback server without rewriting the client code.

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
from pathlib import Path

from voidcode.bootstrap import open_session_client
from voidcode.sdk import RunSpec

with open_session_client(workspace=Path.cwd()) as client:
    session = client.create_session()
    result = client.run(session.session_id, RunSpec(prompt="Summarize this repository", max_steps=8))
    print(result.session_id, result.status, result.output)
```

The context owns and closes the local core. History is stored in the usual
workspace state directory; optionally pass `state_dir=Path(...)` outside the
workspace for isolation. Save the session ID to continue that conversation in
a later process.

`result.status` is `completed`, `waiting`, `failed`, `interrupted`, or
`queued`. A waiting receipt may include `pending_approval`, `pending_ask`,
or another pending operation; a queued receipt acknowledges accepted work, not
a completed turn. Inspect the status and receipt rather than treating any
returned value as success. A refused client operation can raise the public
`CoreClientError` (message, `status_code`, and optional machine `code`). A
provider/model failure can instead be a `RunResult` with `status="failed"`.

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

The programmatic form uses the same factory:
`open_session_client(server_url=endpoint, token=token)`. All shared client
methods and result types are unchanged. Closing the remote client closes its
connection, not the server.

## Handle the receipt, not another prompt

For example, if a run parks on a tool approval, show its details to the
operator and wait for a real decision. Do not call `run` again to replay that
tool request. Once the operator decides, resume the existing request:

```python
from typing import Literal

from voidcode.sdk import ResumeSpec, RunResult, SessionClient


def resume_approval(client: SessionClient, parked: RunResult, decision: Literal["allow", "deny"]) -> RunResult:
    if parked.status != "waiting" or parked.pending_approval is None:
        raise ValueError("No parked tool approval")
    return client.resume(
        parked.session_id,
        ResumeSpec(approval_request_id=str(parked.pending_approval["request_id"]), decision=decision),
    )
```

Model asks and plugin confirmations have their own typed client methods;
approval request IDs are not interchangeable with those. See the
[client transport contract](../../docs/contracts/client-transport.md#the-two-decision-gates)
for decision and revision semantics.

## Inspect durable conversation history

To restore a saved session, call `client.resolve_session(session_id)` (full
ID or unique prefix), then use its ID. Page the typed transcript without
loading the entire history at once:

```python
cursor = 0
while True:
    page = client.transcript(session_id, after_sequence=cursor, limit=100)
    for entry in page.entries:
        print(entry)
    if not page.has_more:
        break
    cursor = page.next_sequence
```

Advance the source cursor even when a page contains no projected entries.
Live integrations can separately subscribe through `client.events_stream(...)`;
it is a session event feed, not a live turn handle. See the
[stream recovery and flow-control contract](../../docs/contracts/client-transport.md#event-subscriptions-and-recovery).

For registering agent tools, commands and views, see the separate
[plugin SDK author contract](../../docs/contracts/plugin.md).
