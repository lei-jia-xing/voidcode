# Zero-plugin core

This workspace disables every bundled plugin. It is a minimal configuration
for developers exercising the core's session and SQLite persistence without
loading plugin code. No model, credentials, file tools, or shell tools are
needed or supplied.

From the repository root, using a fresh state directory:

```bash
STATE=$(mktemp -d)
uv run voidcode --workspace examples/zero-plugins --state-dir "$STATE" rpc catalog
uv run voidcode --workspace examples/zero-plugins --state-dir "$STATE" session new --session demo
uv run voidcode --workspace examples/zero-plugins --state-dir "$STATE" session list
```

The catalog contains the core commands `resume`, `help`, and `reload`; the
session list contains `demo`, even after restarting the process. You can also
open the TUI with the same workspace/state options and `--session demo` to
inspect its history and use the available controls. Model turns are unavailable.

For an actual coding agent, follow the [normal workspace setup](../../README.md#configure-a-workspace)
with the default bundled plugins enabled and a configured model. To author
your own plugin, start with the [plugin contract](../../docs/contracts/plugin.md).
