"""OpenRouter OAuth flow: PKCE that mints a permanent, user-controlled API key.

The exchange returns a long-lived key rather than an expiring token pair, so
refresh is a no-op and ``expires`` is effectively unbounded (pi stores
``Number.MAX_SAFE_INTEGER``; the largest exact integer JSON round-trips).
"""

from __future__ import annotations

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
    random_path_token,
    wait_callback_or_manual,
)

_AUTHORIZE_URL = "https://openrouter.ai/auth"
_TOKEN_URL = "https://openrouter.ai/api/v1/auth/keys"
_MAX_SAFE_INTEGER = 2**53 - 1


def _exchange(code: str, verifier: str) -> OAuthCredential:
    status, body = http_json(
        _TOKEN_URL,
        {"code": code, "code_verifier": verifier, "code_challenge_method": "S256"},
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        timeout=30.0,
    )
    if status != 200:
        detail = ""
        for field in ("error_description", "message", "error"):
            value = body.get(field)
            if isinstance(value, str) and value:
                detail = value
                break
        raise OAuthLoginError(f"OpenRouter OAuth key exchange failed (HTTP {status}){f': {detail}' if detail else ''}")
    key = body.get("key")
    if not isinstance(key, str) or not key:
        raise OAuthLoginError('OpenRouter OAuth response carries no "key"')
    return OAuthCredential(access=key, refresh="", expires=_MAX_SAFE_INTEGER)


def _login(interaction: AuthInteraction, options: LoginOptions) -> OAuthCredential:
    verifier, challenge = generate_pkce()
    host = callback_host(options)
    port = options.callback_port if options.callback_port is not None else 0
    server = OAuthCallbackServer.start(
        provider_name="OpenRouter",
        host=host,
        port=port,
        path=f"/oauth/callback/{random_path_token()}",
        state=None,
    )
    try:
        authorize_url = f"{_AUTHORIZE_URL}?" + urllib.parse.urlencode(
            {"callback_url": server.redirect_uri, "code_challenge": challenge, "code_challenge_method": "S256"}
        )
        interaction.notify_progress(f"Listening for OpenRouter OAuth callback on {server.redirect_uri}")
        interaction.notify_auth_url(
            authorize_url,
            instructions="Complete sign-in in your browser. If the browser is on another machine, paste the final redirect URL here.",
        )
        kind, outcome = wait_callback_or_manual(
            interaction,
            server,
            message="Complete sign-in in your browser, or paste the authorization code / redirect URL here:",
            placeholder=server.redirect_uri,
            timeout_seconds=300.0,
        )
    finally:
        # wait_callback_or_manual already closed it; shutdown is idempotent-safe via _event check in tests.
        pass
    if kind == "callback":
        assert not isinstance(outcome, str)
        return _exchange(outcome.code, verifier)
    code, _state = parse_pasted_code(str(outcome))
    if not code:
        raise OAuthLoginError("Missing authorization code")
    interaction.notify_progress("Exchanging authorization code for an API key...")
    return _exchange(code, verifier)


def _refresh(credential: OAuthCredential) -> OAuthCredential:
    return credential


FLOW = OAuthFlowDef(provider_id="openrouter", name="OpenRouter OAuth", login=_login, refresh=_refresh)
