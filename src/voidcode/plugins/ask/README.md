# Ask plugin

The bundled `ask` tool opens one durable structured question form when the model needs information or a preference from the user. It is for gathering input, not for requesting permission to run a tool; normal Core approval and confirmation gates remain authoritative.

The request has a nonblank `title` and a nonempty `questions` list. A `kind: "field"` question supports `text`, `multiline`, `integer`, `number`, and `boolean` fields, optional requiredness, and optional text choices. A `kind: "multi"` question presents a list of options with requiredness and minimum/maximum selection bounds. Question names and option IDs must be unique.

Optional `context` entries use existing `AskContextBlock` view types and their validated data. Optional `media` entries are existing artifact references; the plugin verifies each reference against the artifact store before parking the ask. `timeout_ms` is a positive millisecond duration; omitted or `null` waits indefinitely, matching the SDK contract.

An answered ask resumes the parked tool with an `AskResultBody` containing the submitted values. Cancellation or expiry resumes it with a visible tool failure. Core allows one outstanding ask per session at a time, supports sequential asks, and refuses this suspension in unattended runs. The `SESSION` effect is available in read-only mode and does not require a separate approval gate. The tool is never replayed.

Bundled plugins are enabled by default; set `[plugins.ask].enabled = false` to disable it.
