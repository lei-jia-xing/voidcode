# Run admission and observation

The public client remains async-first and session-bound. For the ordinary
request/response case, use `await session.run("prompt")`. For streaming a
particular turn, begin from a positively admitted durable identity:

```python
from voidcode.client import Client, RunHandle

async with Client.local(workspace) as client:
    session = await client.create_session()
    submission = await session.start("Explain the current workspace")
    if isinstance(submission, RunHandle):
        async with submission.events() as events:
            async for event in events:
                if event.type == "core.provider_progress":
                    print(event.payload.get("text_delta", ""), end="", flush=True)
        outcome = await submission.wait()
        print(outcome.status)
    else:
        print("Queued:", submission.admission.continuation_id)
```

The local and remote factories use the same SDK API and receipt types. A
`RunAdmission` carries the exact session ID, run ID, revision ID and sequence of
the committed user message. `Session.start` waits until the run has been
admitted, not until the provider has produced a result. A failed admission
raises a client refusal. An observation lost before receiving the receipt may
have an unknown outcome; do not implicitly submit again.

Both the admission and the invocation's settled result are observed over the
same existing run call; they do not start a second driver. The local observer
receives the committed facts from Core directly, and the remote observer
receives notifications correlated to the existing JSON-RPC request. A
notification is not itself persistence. The receipt refers to the exact
already-committed event.

`RunHandle.events()` starts at the admission event and yields only events of
that run through its own invocation's committed result watermark. It ends when
the invocation returns, including a parked approval or ask. A later
auto-driven follow-up does not delay this boundary. Closing observation or
canceling its await does not stop the model. `RunHandle.wait()` returns the
invocation's typed result; approval, ask and composition continuation use the
same explicit session APIs as an ordinary run.

A queued prompt is **not** necessarily its own run: the core may incorporate it
into an already active run. `QueuedSubmission` therefore identifies the
committed queue event and exact continuation ID, not the active run ID. Its
single mutation is `await submission.withdraw()`, subject to the existing
pending-claim and displayed-revision guard. After it has been consumed or
claimed, withdrawal refuses; withdrawal never cancels the active run. A queued
result from ordinary `Session.run()` likewise contains a typed queued admission
and a null run ID, not the active run into which the prompt may be incorporated.

`await run.cancel()` requests a stop of the exact admitted run only. It does
not signal unrelated commands, a subsequent run, or discard separately queued
input. A parked run is settled under the existing run-bound checkpoint CAS.
A queued prompt remains a separately owned submission; the existing queue
driver or explicit session operations govern its later execution. A successful
cancellation receipt means the stop was requested, not that all side effects
were reversed.

Save receipts using `receipt.as_payload()`, not the session's current run ID.
After reopening a client, verify them against history:

```python
from voidcode.sdk import RunAdmission

async with Client.remote(endpoint, token=token) as client:
    session = await client.session(saved["session_id"])
    run = await session.attach_run(RunAdmission.from_payload(saved))
    async with run.events(follow=False) as events:
        async for event in events:
            print(event.sequence, event.type)
    result = await run.wait()
```

Reattached history uses bounded pages of the existing session stream, not a new
invocation. Replaying or reconstructing an old run can traverse later session
history; there is no separate indexed historical-result API. The
historical result is reconstructed from the named run's terminal fact and its
exact committed output provenance. A parked or running reattachment without a
durable terminal outcome refuses `wait()` with `run_pending`; the current
session/gate API is the authority for resuming active work. Reattached handles
support explicit finite replay, not indefinite following. A saved queued
receipt can likewise be verified by `Session.attach_queued`.

Client context exit still owns the underlying in-flight operation and drains
it before closing its transport. The shorter run-handle settlement boundary
does not silently detach or terminate the transport owner.
