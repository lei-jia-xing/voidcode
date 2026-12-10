"""Sign in with ChatGPT (OpenAI subscription) OAuth flow.

Public-client dynamic registration: every login registers a new agent
client and OpenAI returns the issued client id in the callback, which is
stored in the credential ``extra`` and required again at refresh time. The
resulting user access token is sent to the Responses API at
``api.openai.com`` (stored-credential resolution pins ``api = "responses"``
when the file does not say otherwise).
"""

from __future__ import annotations

import re
import time
import urllib.parse

from voidcode.auth_store import OAuthCredential

from .oauth_common import (
    AuthInteraction,
    LoginOptions,
    OAuthCallbackServer,
    OAuthFlowDef,
    OAuthLoginError,
    callback_host,
    generate_pkce,
    http_form,
    random_state,
    wait_callback_or_manual,
)

_DYNAMIC_CLIENT_ID = "dynamic_agent_client"
_AGENT_NAME_HINT = "VoidCode"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_AUTHORIZE_URL = "https://auth.openai.com/api/accounts/authorize"
_TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
_RESOURCE = "https://api.openai.com/v1"
_CALLBACK_PORT = 1455
_CALLBACK_PATH = "/auth/callback"
_SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
_EXPIRY_MARGIN_MS = 3 * 60 * 1000


def _now_ms() -> int:
    return int(time.time() * 1000)


def _agent_host_id(device_id: str | None) -> str:
    if not device_id or _UUID.fullmatch(device_id) is None:
        raise OAuthLoginError("Sign in with ChatGPT requires a device ID (UUID) for this installation")
    return f"urn:uuid:{device_id.lower()}"


def _credential_from(body: dict[str, object], client_id: str, operation: str) -> OAuthCredential:
    access = body.get("access_token")
    refresh = body.get("refresh_token")
    expires_in = body.get("expires_in")
    id_token = body.get("id_token")
    if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
        raise OAuthLoginError(f"OpenAI token {operation} response missing fields: {body}")
    if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)) or expires_in <= 0:
        raise OAuthLoginError(f"OpenAI token {operation} response missing fields: {body}")
    if not isinstance(id_token, str) or not id_token.strip():
        raise OAuthLoginError("OpenAI OAuth token response did not contain an ID token")
    return OAuthCredential(
        access=access,
        refresh=refresh,
        expires=_now_ms() + int(expires_in * 1000) - _EXPIRY_MARGIN_MS,
        extra={"clientId": client_id},
    )


def _request_token(fields: dict[str, str], operation: str) -> tuple[int, dict[str, object]]:
    status, body = http_form(_TOKEN_URL, fields)
    if status != 200:
        raise OAuthLoginError(f"OpenAI token {operation} failed (HTTP {status}): {body}")
    return status, body


def _parse_callback_params(params: dict[str, str], expected_state: str) -> tuple[str, str]:
    if params.get("error"):
        raise OAuthLoginError(f"ChatGPT authorization failed: {params['error']}")
    code = params.get("code")
    state = params.get("state")
    if not code:
        raise OAuthLoginError("Missing authorization code")
    if not state:
        raise OAuthLoginError("Missing OAuth state")
    if state != expected_state:
        raise OAuthLoginError("OAuth state mismatch")
    client_id = (params.get("client_id") or "").strip()
    if not client_id:
        raise OAuthLoginError("OpenAI OAuth registration callback did not contain an issued client ID")
    return code, client_id


def _parse_manual_url(text: str, redirect_uri: str, expected_state: str) -> tuple[str, str]:
    value = text.strip()
    try:
        parsed = urllib.parse.urlparse(value)
    except ValueError as exc:
        raise OAuthLoginError("Paste the full callback URL from the browser") from exc
    expected = urllib.parse.urlparse(redirect_uri)
    if (parsed.scheme, parsed.netloc, parsed.path) != (expected.scheme, expected.netloc, expected.path):
        raise OAuthLoginError(f"The pasted callback URL must start with {redirect_uri}")
    params = {key: values[0] for key, values in urllib.parse.parse_qs(parsed.query).items() if values}
    return _parse_callback_params(params, expected_state)


def _login(interaction: AuthInteraction, options: LoginOptions) -> OAuthCredential:
    host_id = _agent_host_id(options.device_id)
    verifier, challenge = generate_pkce()
    state = random_state()
    nonce = random_state()
    host = callback_host(options)
    port = options.callback_port if options.callback_port is not None else _CALLBACK_PORT
    try:
        server = OAuthCallbackServer.start(provider_name="OpenAI", host=host, port=port, path=_CALLBACK_PATH, state=state)
    except OSError as exc:
        raise OAuthLoginError(
            f"Port {port} is in use, probably by an unfinished login in another session or by the Codex CLI. Cancel that login and try again."
        ) from exc
    redirect_uri = server.redirect_uri
    authorize_url = f"{_AUTHORIZE_URL}?" + urllib.parse.urlencode(
        {
            "client_id": _DYNAMIC_CLIENT_ID,
            "agent_name_hint": _AGENT_NAME_HINT,
            "ext_agent_host_id": host_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "resource": _RESOURCE,
            "scope": _SCOPE,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "nonce": nonce,
        }
    )
    interaction.notify_auth_url(
        authorize_url,
        instructions="Complete sign-in in your browser. If the callback does not complete, paste the final redirect URL here.",
    )
    kind, outcome = wait_callback_or_manual(
        interaction,
        server,
        message="Complete login in your browser, or paste the final redirect URL here:",
        placeholder=redirect_uri,
    )
    if kind == "callback":
        assert not isinstance(outcome, str)
        code, client_id = _parse_callback_params(dict(outcome.params), state)
    else:
        code, client_id = _parse_manual_url(str(outcome), redirect_uri, state)
    interaction.notify_progress("Exchanging authorization code for tokens...")
    _, body = _request_token(
        {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
            "resource": _RESOURCE,
        },
        "exchange",
    )
    return _credential_from(body, client_id, "exchange")


def _refresh(credential: OAuthCredential) -> OAuthCredential:
    client_id_raw = credential.extra.get("clientId")
    if not isinstance(client_id_raw, str) or not client_id_raw.strip():
        raise OAuthLoginError("Stored OpenAI OAuth credential does not contain an issued client ID; reconnect ChatGPT")
    _, body = _request_token(
        {
            "grant_type": "refresh_token",
            "client_id": client_id_raw,
            "refresh_token": credential.refresh,
            "resource": _RESOURCE,
        },
        "refresh",
    )
    return _credential_from(body, client_id_raw, "refresh")


FLOW = OAuthFlowDef(provider_id="openai", name="OpenAI (ChatGPT subscription)", login=_login, refresh=_refresh)
