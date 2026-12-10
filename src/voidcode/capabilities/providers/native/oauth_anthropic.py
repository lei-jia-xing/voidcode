"""Anthropic (Claude Pro/Max) OAuth flow: PKCE browser login or copy-code.

Uses Claude Code's public client. The access token authenticates as a
Bearer token (see stored-credential resolution); third-party usage billing
is decided by Anthropic's plan terms, not by this flow.
"""

from __future__ import annotations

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
    http_json,
    parse_pasted_code,
    wait_callback_or_manual,
)

_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
_AUTHORIZE_URL = "https://claude.ai/oauth/authorize"
_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
_CALLBACK_PORT = 53692
_CALLBACK_PATH = "/callback"
_COPY_CODE_REDIRECT_URI = "https://platform.claude.com/oauth/code/callback"
_SCOPES = "org:create_api_key user:profile user:inference user:sessions:claude_code user:mcp_servers user:file_upload"
_SKEW_MS = 5 * 60 * 1000
_BROWSER_METHOD = "browser"
_COPY_CODE_METHOD = "copy_code"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _token_credential(body: dict[str, object], operation: str) -> OAuthCredential:
    access = body.get("access_token")
    refresh = body.get("refresh_token")
    expires_in = body.get("expires_in")
    if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
        raise OAuthLoginError(f"Anthropic token {operation} response missing fields: {body}")
    if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)) or expires_in <= 0:
        raise OAuthLoginError(f"Anthropic token {operation} response missing fields: {body}")
    return OAuthCredential(access=access, refresh=refresh, expires=_now_ms() + int(expires_in * 1000) - _SKEW_MS)


def _exchange(code: str, state: str, verifier: str, redirect_uri: str) -> OAuthCredential:
    status, body = http_json(
        _TOKEN_URL,
        {
            "grant_type": "authorization_code",
            "client_id": _CLIENT_ID,
            "code": code,
            "state": state,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
    )
    if status != 200:
        raise OAuthLoginError(f"Anthropic token exchange request failed (HTTP {status}): {body}")
    return _token_credential(body, "exchange")


def _authorize_params(verifier: str, challenge: str, redirect_uri: str) -> dict[str, str]:
    return {
        "code": "true",
        "client_id": _CLIENT_ID,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": _SCOPES,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": verifier,
    }


def _login_browser(interaction: AuthInteraction, options: LoginOptions) -> OAuthCredential:
    verifier, challenge = generate_pkce()
    host = callback_host(options)
    preferred_port = options.callback_port if options.callback_port is not None else _CALLBACK_PORT
    server: OAuthCallbackServer | None = None
    last_error: OSError | None = None
    for port in (preferred_port, 0):
        try:
            server = OAuthCallbackServer.start(
                provider_name="Anthropic", host=host, port=port, path=_CALLBACK_PATH, state=verifier, redirect_host="localhost"
            )
            break
        except OSError as exc:
            last_error = exc
    redirect_uri = server.redirect_uri if server is not None else f"http://localhost:{preferred_port}{_CALLBACK_PATH}"
    _ = last_error  # manual paste remains available when no loopback port binds
    authorize_url = f"{_AUTHORIZE_URL}?" + urllib.parse.urlencode(_authorize_params(verifier, challenge, redirect_uri))
    interaction.notify_auth_url(
        authorize_url,
        instructions="Complete login in your browser. If the browser is on another machine, paste the final redirect URL here.",
    )
    if server is None:
        entered = interaction.prompt_manual_code(
            "Complete login in your browser, or paste the authorization code / redirect URL here:",
            placeholder=redirect_uri,
        )
        code, state = parse_pasted_code(entered)
        if state is not None and state != verifier:
            raise OAuthLoginError("OAuth state mismatch")
        if not code:
            raise OAuthLoginError("Missing authorization code")
        interaction.notify_progress("Exchanging authorization code for tokens...")
        return _exchange(code, state or verifier, verifier, redirect_uri)
    kind, outcome = wait_callback_or_manual(
        interaction,
        server,
        message="Complete login in your browser, or paste the authorization code / redirect URL here:",
        placeholder=redirect_uri,
    )
    if kind == "callback":
        assert not isinstance(outcome, str)
        code = outcome.code
        state = verifier
    else:
        code, pasted_state = parse_pasted_code(str(outcome))
        if pasted_state is not None and pasted_state != verifier:
            raise OAuthLoginError("OAuth state mismatch")
        state = pasted_state or verifier
        if not code:
            raise OAuthLoginError("Missing authorization code")
    interaction.notify_progress("Exchanging authorization code for tokens...")
    return _exchange(code, state, verifier, redirect_uri)


def _login_copy_code(interaction: AuthInteraction, _options: LoginOptions) -> OAuthCredential:
    verifier, challenge = generate_pkce()
    authorize_url = f"{_AUTHORIZE_URL}?" + urllib.parse.urlencode(_authorize_params(verifier, challenge, _COPY_CODE_REDIRECT_URI))
    interaction.notify_auth_url(
        authorize_url,
        instructions="Complete login in your browser, then copy the code Anthropic shows and paste it here.",
    )
    entered = interaction.prompt_manual_code("Paste the code Anthropic shows after you sign in:", placeholder="code#state")
    code, state = parse_pasted_code(entered)
    if state is not None and state != verifier:
        raise OAuthLoginError("OAuth state mismatch")
    if not code:
        raise OAuthLoginError("Missing authorization code")
    interaction.notify_progress("Exchanging authorization code for tokens...")
    return _exchange(code, state or verifier, verifier, _COPY_CODE_REDIRECT_URI)


def _login(interaction: AuthInteraction, options: LoginOptions) -> OAuthCredential:
    method = interaction.prompt_select(
        "Select Anthropic login method:",
        ((_BROWSER_METHOD, "Browser login (default)"), (_COPY_CODE_METHOD, "Copy code login (headless)")),
    )
    if method == _COPY_CODE_METHOD:
        return _login_copy_code(interaction, options)
    if method != _BROWSER_METHOD:
        raise OAuthLoginError(f"Unknown Anthropic login method: {method}")
    return _login_browser(interaction, options)


def _refresh(credential: OAuthCredential) -> OAuthCredential:
    status, body = http_json(
        _TOKEN_URL,
        {"grant_type": "refresh_token", "client_id": _CLIENT_ID, "refresh_token": credential.refresh},
    )
    if status != 200:
        raise OAuthLoginError(f"Anthropic token refresh request failed (HTTP {status}): {body}")
    return _token_credential(body, "refresh")


FLOW = OAuthFlowDef(provider_id="anthropic", name="Anthropic (Claude Pro/Max)", login=_login, refresh=_refresh)
