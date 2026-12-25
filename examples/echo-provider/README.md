# Echo provider

A runnable, deterministic third-party provider using only `voidcode.sdk`.
It never calls a network service or reads a credential.

Point a workspace's `voidcode.toml` at this plugin:

```toml
[model]
model = "echo/demo"

[plugins.echo-provider]
path = "/absolute/path/to/examples/echo-provider"
```

From that workspace:

```bash
voidcode run "Hello"
```

Expected: `Echo: Hello`. Start the TUI normally or use `voidcode run -c`
to continue the same session. No `[providers.echo]` table is needed.

`configuration_mode = "independent"` explicitly declares that this adapter
does not need an entry in the workspace provider configuration. The adapter
still owns any authentication it actually needs. Native providers continue
to require their normal configuration and credentials.

To test streaming without a Core, construct a `ProviderTurnRequest` and pass
the adapter's `stream_turn(request)` iterator to the public
`collect_provider_stream(..., provider_name="echo", model_name="demo")`.
This uses the same collector as Core; it neither executes tools nor retries
requests. A producer emits typed deltas and exactly one `ProviderDone`, or
raises `ProviderExecutionError`. Use `provider_result_issue(result)` to
check semantic turn consistency.
