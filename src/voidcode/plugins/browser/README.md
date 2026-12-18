# Headless browser

Enable this optional plugin to test a website in a session-local Chromium tab.
The `browser` tool needs `EXECUTE` and `NETWORK`. The usual approvals apply
to every action, including screenshots. The tool is hidden in `/plan`.
Read existing `console://` and `netlog://` records there with the `files` plugin.

## Setup

Install Playwright and its matching Chromium headless shell in the environment
that runs VoidCode. Include any other extras you need in the same `uv sync`.

```sh
uv sync --extra browser
uv run python -m playwright install chromium --only-shell
```

Add these entries to `voidcode.toml`, then start VoidCode or run `/reload`.

```toml
[plugins.browser]
enabled = true

[plugins.browser.config]
allow_loopback = false
timeout_seconds = 15
```

`timeout_seconds` accepts an integer from 1 to 120. Chromium's own sandbox
must work on the host. A configured VoidCode sandbox also applies to this
supervised query service. Its read-only profile must allow Chromium to run,
and its network policy must allow the required connections.

## Actions

Use `read(path="tool://browser")` to load the full tool definition.

| Tool arguments | Result |
|---|---|
| `{"action":"navigate","url":"https://example.org"}` | Open an HTTP(S) page and return its URL and HTTP status when available |
| `{"action":"snapshot"}` | Read the [accessibility tree](https://playwright.dev/python/docs/api/class-locator#locator-aria-snapshot) of the page body, up to 32 KiB |
| `{"action":"wait","selector":"#search"}` | Wait for a visible Playwright locator |
| `{"action":"fill","selector":"#search","text":"example"}` | Replace the input value |
| `{"action":"press","selector":"#search","key":"Enter"}` | Send a key or chord to the element |
| `{"action":"click","selector":"text=More"}` | Click a matching element |
| `{"action":"screenshot"}` | Return a viewport PNG attachment backed by an `artifact://` reference |
| `{"action":"close"}` | Close the browser and discard its context |

The first navigation starts one service per session. Later actions reuse its
cookies and page state. Popups close automatically. Downloads and service
workers are disabled. Closing, cancelling an active service, reloading or
shutting down retires the page. Actions are never replayed automatically.
All response chunks share the same deadline. A timeout retires the service.
A failed or interrupted action may have changed the remote site.

## Logs and network access

`read(path="console://", offset=1, limit=50)` shows messages and uncaught errors.
`grep(path="netlog://", pattern="FAILED|BLOCKED", regex=true)` searches HTTP
responses, failed requests and blocked destinations. Logs cover the latest
browser in the calling session and remain readable after `close` until the next
launch or runtime retirement. The two streams share a 1 MiB limit and record
when it is reached. Reading logs never starts a browser. The service keeps
these diagnostics on stderr. It leaves stdout replies out of the process
log, so each screenshot is stored as a PNG artifact without a Base64 log copy.

Chromium connects through a local [SOCKS5 proxy](https://chromium.googlesource.com/chromium/src/+/HEAD/net/docs/proxy.md).
The proxy validates resolved addresses before opening each TCP connection,
including redirects, subresources and WebSockets. Set `allow_loopback = true`
only for trusted local testing. It allows page requests to `localhost` and
loopback IPs, including requests initiated by scripts. Private networks,
link-local metadata addresses and the [Azure platform address](https://learn.microsoft.com/en-us/azure/virtual-network/what-is-ip-address-168-63-129-16)
remain blocked. The `web_fetch` development override has no effect here.

Use test data. Tool arguments and results enter session history. Process logs
and screenshots can persist on disk. Network log URLs omit user information,
queries and fragments, but console messages, page text and images can contain
sensitive data. Treat site content as untrusted input.
