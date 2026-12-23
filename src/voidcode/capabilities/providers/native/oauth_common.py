"""Shared OAuth primitives for account sign-in flows.

Mirrors pi's ``packages/ai/src/auth`` split: a small interaction protocol
(the terminal answers prompts and shows URLs/device codes), PKCE helpers, a
loopback callback server raced against pasting the redirect URL (headless/
SSH), a device-code poller, and strict little HTTP helpers. Each vendor
flow in the sibling ``oauth_<vendor>`` modules is endpoints, scopes, and
response parsing on top of these; the credential store and refresh locking
live in the product layer.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import math
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Protocol

from .credentials import OAuthCredential


def _now_ms() -> int:
    """Wall clock in milliseconds, the unit OAuth expiry math uses."""
    return int(time.time() * 1000)


class OAuthLoginError(RuntimeError):
    """A login or refresh flow failed visibly (network, vendor rejection, bad response)."""


@dataclass(frozen=True, slots=True)
class LoginOptions:
    """App-supplied login context; ``callback_port=0`` picks a free port."""

    device_id: str | None = None
    callback_host: str | None = None
    callback_port: int | None = None


class AuthInteraction(Protocol):
    """Terminal callbacks a login flow drives. Prompts reject on cancel/EOF."""

    def prompt_text(self, message: str, *, placeholder: str = "") -> str: ...

    def prompt_manual_code(self, message: str, *, placeholder: str = "") -> str: ...

    def prompt_select(self, message: str, options: tuple[tuple[str, str], ...]) -> str:
        """Return the chosen option id."""
        ...

    def notify_auth_url(self, url: str, *, instructions: str | None = None) -> None: ...

    def notify_device_code(self, *, user_code: str, verification_uri: str) -> None: ...

    def notify_progress(self, message: str) -> None: ...


type OAuthLogin = Callable[[AuthInteraction, LoginOptions], OAuthCredential]
type OAuthRefresh = Callable[[OAuthCredential], OAuthCredential]


@dataclass(frozen=True, slots=True)
class OAuthFlowDef:
    """One provider's account sign-in contract."""

    provider_id: str
    name: str
    login: OAuthLogin
    refresh: OAuthRefresh


def trusted_http_url(value: object) -> str | None:
    """An absolute http(s) URL with no embedded credentials, else ``None``."""
    if not isinstance(value, str) or not value:
        return None
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or parsed.password:
        return None
    return value


def callback_host(options: LoginOptions) -> str:
    if options.callback_host:
        return options.callback_host
    import os

    return os.environ.get("PI_OAUTH_CALLBACK_HOST") or "127.0.0.1"


# ---------------------------------------------------------------------------
# HTTP helpers: vendor error statuses come back as (status, body) so flows
# can map authorization_pending / invalid_grant themselves; only transport
# failures raise.
# ---------------------------------------------------------------------------


_HTTP_MAX_ATTEMPTS = 3
_HTTP_BASE_BACKOFF_SECONDS = 0.5
_HTTP_MAX_RETRY_AFTER_SECONDS = 30.0


def _parse_retry_after_seconds(raw: str | None) -> float | None:
    """Parse numeric delta-seconds Retry-After headers; ignore missing or non-numeric values."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        seconds = float(cleaned)
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _decode_json_object(text: str) -> dict[str, object]:
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _request(
    method: str,
    url: str,
    *,
    form: Mapping[str, str] | None = None,
    json_body: Mapping[str, object] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, object]]:
    data: bytes | None = None
    request_headers = dict(headers or {})
    if form is not None:
        data = urllib.parse.urlencode(form).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
    elif json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    request_headers.setdefault("Accept", "application/json")
    for attempt in range(1, _HTTP_MAX_ATTEMPTS + 1):
        request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
        raw_retry_after: str | None = None
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = response.status
                raw_retry_after = response.headers.get("Retry-After") if response.headers is not None else None
                text = response.read().decode("utf-8-sig", errors="replace")
        except urllib.error.HTTPError as exc:
            with exc:
                status = exc.code
                raw_retry_after = exc.headers.get("Retry-After") if exc.headers is not None else None
                text = exc.read().decode("utf-8-sig", errors="replace")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise OAuthLoginError(f"{method} {url} failed: {exc}") from exc
        parsed = _decode_json_object(text)
        retryable = status == 429 or 500 <= status <= 599
        if not retryable or attempt >= _HTTP_MAX_ATTEMPTS:
            return status, parsed
        retry_after = _parse_retry_after_seconds(raw_retry_after)
        if retry_after is not None and retry_after > _HTTP_MAX_RETRY_AFTER_SECONDS:
            return status, parsed
        delay = retry_after if retry_after is not None else _HTTP_BASE_BACKOFF_SECONDS * (2 ** (attempt - 1))
        if delay > 0:
            time.sleep(delay)
    raise AssertionError("unreachable")


def http_form(
    url: str,
    fields: Mapping[str, str],
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, object]]:
    return _request("POST", url, form=fields, headers=headers, timeout=timeout)


def http_json(
    url: str,
    payload: Mapping[str, object],
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, object]]:
    return _request("POST", url, json_body=payload, headers=headers, timeout=timeout)


def http_get_json(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, object]]:
    return _request("GET", url, headers=headers, timeout=timeout)


def error_detail(body: Mapping[str, object]) -> str:
    """The vendor's error text, for failure messages."""
    for field in ("error_description", "detail", "message", "error"):
        value = body.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


# ---------------------------------------------------------------------------
# PKCE (RFC 7636, S256)
# ---------------------------------------------------------------------------


def generate_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def random_state() -> str:
    return secrets.token_urlsafe(32)


def random_path_token() -> str:
    return uuid.uuid4().hex


# ---------------------------------------------------------------------------
# Loopback callback server, raced against a manual paste prompt
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CallbackResult:
    code: str
    state: str | None
    params: Mapping[str, str]


_LOGO_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" aria-hidden="true">'
    '<rect width="64" height="64" rx="14" fill="#1b1730"/>'
    '<path d="M14 12 L32 52 L50 12 L40.5 12 L39.2 15 L32 35.4 L24.8 15 L23.5 12 Z" fill="#9d7cfe"/>'
    "</svg>"
)


def _render_page(*, heading: str, message: str, details: str | None = None) -> str:
    """The callback result page (pi-style dark layout, VoidCode mark)."""
    details_html = f'<div class="details">{html.escape(details)}</div>' if details else ""
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(heading)}</title>
  <style>
    :root {{ --text:#fafafa; --text-dim:#a1a1aa; --page-bg:#09090b; }}
    * {{ box-sizing:border-box; }}
    html {{ color-scheme:dark; }}
    body {{ margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
      padding:24px; background:var(--page-bg); color:var(--text); text-align:center;
      font-family:ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,
        "Helvetica Neue",Arial,sans-serif; }}
    main {{ width:100%; max-width:560px; display:flex; flex-direction:column;
      align-items:center; justify-content:center; }}
    .logo {{ width:72px; height:72px; display:block; margin-bottom:24px; }}
    h1 {{ margin:0 0 10px; font-size:28px; line-height:1.15; font-weight:650; }}
    p {{ margin:0; line-height:1.7; color:var(--text-dim); font-size:15px; }}
    .details {{ margin-top:16px; font-size:13px; color:var(--text-dim);
      white-space:pre-wrap; word-break:break-word;
      font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace; }}
  </style>
</head>
<body>
  <main>
    <div class="logo">{_LOGO_SVG}</div>
    <h1>{html.escape(heading)}</h1>
    <p>{html.escape(message)}</p>
    {details_html}
  </main>
</body>
</html>"""


def oauth_success_html(provider_name: str) -> str:
    return _render_page(
        heading=f"Signed in to {provider_name}",
        message="Authentication successful. You can close this window and return to VoidCode.",
    )


def oauth_error_html(message: str, details: str | None = None) -> str:
    return _render_page(heading="Authentication failed", message=message, details=details)


def _callback_handler_class(owner: OAuthCallbackServer) -> type[BaseHTTPRequestHandler]:
    """A handler class closing over its server (http.server has no user-data slot)."""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib signature
            _ = (format, args)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/favicon.ico":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if parsed.path != owner.path:
                self._respond_html(404, oauth_error_html("Callback route not found."))
                return
            params = {key: values[0] for key, values in urllib.parse.parse_qs(parsed.query).items() if values}
            if owner.state is not None and params.get("state") != owner.state:
                self._respond_html(400, oauth_error_html("OAuth state mismatch."))
                return
            error = params.get("error")
            if error:
                description = params.get("error_description") or error
                owner._fail(OAuthLoginError(f"{owner.provider_name} authorization failed: {description}"))
                self._respond_html(400, oauth_error_html(f"{owner.provider_name} authorization failed.", details=description))
                return
            code = params.get("code")
            if not code:
                self._respond_html(400, oauth_error_html("Missing authorization code."))
                return
            if not owner._claim():
                self._respond_html(409, oauth_error_html("This sign-in has already been handled."))
                return
            owner._complete(CallbackResult(code=code, state=params.get("state"), params=params))
            self._respond_html(200, oauth_success_html(owner.provider_name))

        def _respond_html(self, status: int, page: str) -> None:
            body = page.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return _Handler


class OAuthCallbackServer:
    """One-shot loopback server on 127.0.0.1; the first valid callback wins."""

    def __init__(self, *, provider_name: str, host: str, port: int, path: str, state: str | None, redirect_host: str | None = None) -> None:
        self.provider_name = provider_name
        self.path = path
        self.state = state
        self._event = threading.Event()
        self._claimed = False
        self._result: CallbackResult | None = None
        self._error: OAuthLoginError | None = None
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer((host, port), _callback_handler_class(self))
        self._server.daemon_threads = True
        bound_port = self._server.server_address[1]
        redirect = redirect_host or host
        shown_redirect = f"[{redirect}]" if ":" in redirect and not redirect.startswith("[") else redirect
        self.redirect_uri = f"http://{shown_redirect}:{bound_port}{path}"
        self._thread = threading.Thread(target=self._server.serve_forever, name=f"oauth-callback-{provider_name}", daemon=True)
        self._thread.start()

    @classmethod
    def start(
        cls, *, provider_name: str, host: str, port: int, path: str, state: str | None, redirect_host: str | None = None
    ) -> OAuthCallbackServer:
        return cls(provider_name=provider_name, host=host, port=port, path=path, state=state, redirect_host=redirect_host)

    @property
    def completed(self) -> CallbackResult | None:
        return self._result

    @property
    def failure(self) -> OAuthLoginError | None:
        return self._error

    def _claim(self) -> bool:
        with self._lock:
            if self._claimed or self._event.is_set():
                return False
            self._claimed = True
            return True

    def _complete(self, result: CallbackResult) -> None:
        with self._lock:
            if self._event.is_set():
                return
            self._result = result
            self._event.set()

    def _fail(self, error: OAuthLoginError) -> None:
        with self._lock:
            if self._event.is_set():
                return
            self._error = error
            self._event.set()

    def wait(self, timeout: float) -> CallbackResult:
        if not self._event.wait(timeout):
            raise OAuthLoginError(f"{self.provider_name} sign-in timed out waiting for the browser callback")
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return self._result

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def wait_callback_or_manual(
    interaction: AuthInteraction,
    server: OAuthCallbackServer,
    *,
    message: str,
    placeholder: str = "",
    timeout_seconds: float = 600.0,
) -> tuple[str, CallbackResult | str]:
    """Race the loopback callback against the user pasting the redirect/code.

    Returns ``("callback", result)`` or ``("manual", entered_text)``. The
    server is closed either way; a still-blocked manual prompt runs on a
    daemon thread and is abandoned.
    """
    manual: dict[str, str] = {}
    manual_done = threading.Event()

    def _prompt() -> None:
        try:
            manual["text"] = interaction.prompt_manual_code(message, placeholder=placeholder)
        except Exception as exc:  # surfaced below unless the callback already won
            manual["error"] = str(exc)
        finally:
            manual_done.set()

    thread = threading.Thread(target=_prompt, name="oauth-manual-prompt", daemon=True)
    thread.start()
    deadline = time.monotonic() + timeout_seconds
    try:
        while time.monotonic() < deadline:
            if server.completed is not None:
                return "callback", server.completed
            if server.failure is not None:
                raise server.failure
            if manual_done.is_set():
                if "error" in manual:
                    raise OAuthLoginError(manual["error"])
                return "manual", manual["text"]
            server._event.wait(0.1)  # noqa: SLF001 - same-module race, waited in slices
        raise OAuthLoginError(f"{server.provider_name} sign-in timed out")
    finally:
        server.close()


# ---------------------------------------------------------------------------
# Device-code polling (RFC 8628)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PollComplete[T]:
    """The vendor issued the credential."""

    value: T


@dataclass(frozen=True, slots=True)
class PollPending:
    """Still waiting for the user to authorize."""


@dataclass(frozen=True, slots=True)
class PollSlowDown:
    """Vendor asked for a longer interval (suggested seconds, when it sent one)."""

    suggested_interval: float | None


@dataclass(frozen=True, slots=True)
class PollFailed:
    """Terminal refusal with its user-facing message."""

    message: str


type PollOutcome[T] = PollComplete[T] | PollPending | PollSlowDown | PollFailed

_MIN_INTERVAL = 1.0
_DEFAULT_INTERVAL = 5.0


def slow_down_interval(body: Mapping[str, object]) -> float | None:
    """The vendor-suggested poll interval from a slow_down body, strictly read."""
    raw = body.get("interval")
    return float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None


def poll_device_flow[T](
    *,
    interval_seconds: float | None,
    expires_in_seconds: float | None,
    wait_before_first_poll: bool,
    poll: Callable[[], PollOutcome[T]],
    sleep: Callable[[float], None] | None = None,
) -> T:
    """Poll until ``PollComplete``; unknown outcomes fail instead of looping as pending."""
    if sleep is None:
        sleep = time.sleep
    interval = max(_MIN_INTERVAL, interval_seconds or _DEFAULT_INTERVAL)
    deadline = None if expires_in_seconds is None else time.monotonic() + expires_in_seconds
    if wait_before_first_poll:
        remaining = _remaining(deadline)
        if remaining is not None and remaining <= 0:
            raise OAuthLoginError("Device flow timed out")
        sleep(interval if remaining is None else min(interval, remaining))
    slow_downs = 0
    while True:
        outcome = poll()
        if isinstance(outcome, PollComplete):
            return outcome.value
        if isinstance(outcome, PollFailed):
            raise OAuthLoginError(outcome.message)
        if isinstance(outcome, PollSlowDown):
            slow_downs += 1
            suggested = outcome.suggested_interval
            interval = max(_MIN_INTERVAL, float(suggested)) if suggested is not None else interval + _DEFAULT_INTERVAL
        elif not isinstance(outcome, PollPending):
            raise OAuthLoginError(f"device flow poll returned an unknown outcome: {outcome!r}")
        remaining = _remaining(deadline)
        if remaining is not None and remaining <= 0:
            detail = " after one or more slow_down responses (this often means clock drift in a VM; sync the clock and retry)" if slow_downs else ""
            raise OAuthLoginError(f"Device flow timed out{detail}")
        sleep(interval if remaining is None else min(interval, remaining))


def _remaining(deadline: float | None) -> float | None:
    return None if deadline is None else deadline - time.monotonic()


def parse_pasted_code(text: str) -> tuple[str | None, str | None]:
    """Extract ``(code, state)`` from a pasted redirect URL, query string, or bare code."""
    value = text.strip()
    if not value:
        return None, None
    try:
        parsed = urllib.parse.urlparse(value)
        params = urllib.parse.parse_qs(parsed.query)
        code = params.get("code", [None])[0]
        if code:
            return code, params.get("state", [None])[0]
    except ValueError:
        pass
    if value.startswith("http://") or value.startswith("https://"):
        params = urllib.parse.parse_qs(urllib.parse.urlparse(value).query)
        return params.get("code", [None])[0], params.get("state", [None])[0]
    if "code=" in value:
        params = urllib.parse.parse_qs(value)
        return params.get("code", [None])[0], params.get("state", [None])[0]
    if "#" in value:
        code, _, state = value.partition("#")
        return code or None, state or None
    return value, None
