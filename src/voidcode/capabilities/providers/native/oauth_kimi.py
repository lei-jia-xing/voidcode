"""Kimi Code (subscription) OAuth flow: RFC 8628 device authorization.

The access token authenticates ``https://api.kimi.com/coding`` requests as
an ``Authorization: Bearer`` header (see the stored-credential resolution in
``voidcode.config``).
"""

from __future__ import annotations

import os
import time

from voidcode.auth_store import OAuthCredential

from .oauth_common import AuthInteraction, LoginOptions, OAuthFlowDef, OAuthLoginError, error_detail, http_form, poll_device_flow, trusted_http_url

_CLIENT_ID = "17e5f671-d194-4dfb-9706-5516cb48c098"
_DEFAULT_OAUTH_HOST = "https://auth.kimi.com"
_DEFAULT_POLL_INTERVAL = 5.0
_DEFAULT_EXPIRES_IN = 900.0
_REQUEST_TIMEOUT = 30.0
_REFRESH_MAX_RETRIES = 3


def _now_ms() -> int:
    return int(time.time() * 1000)


def _oauth_host() -> str:
    override = os.environ.get("KIMI_CODE_OAUTH_HOST") or os.environ.get("KIMI_OAUTH_HOST")
    return (override or _DEFAULT_OAUTH_HOST).rstrip("/")


def _parse_token(body: dict[str, object], operation: str) -> OAuthCredential:
    access = body.get("access_token")
    refresh = body.get("refresh_token")
    expires_in = body.get("expires_in")
    if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
        raise OAuthLoginError(f"Kimi Code token {operation} response missing fields: {body}")
    if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)) or expires_in <= 0:
        raise OAuthLoginError(f"Kimi Code token {operation} response missing fields: {body}")
    return OAuthCredential(access=access, refresh=refresh, expires=_now_ms() + int(expires_in * 1000))


def _login(interaction: AuthInteraction, _options: LoginOptions) -> OAuthCredential:
    host = _oauth_host()
    status, body = http_form(f"{host}/api/oauth/device_authorization", {"client_id": _CLIENT_ID}, timeout=_REQUEST_TIMEOUT)
    if status != 200:
        detail = error_detail(body)
        raise OAuthLoginError(f"Kimi Code device authorization failed with status {status}{f': {detail}' if detail else ''}")
    device_code = body.get("device_code")
    user_code = body.get("user_code")
    verification = trusted_http_url(body.get("verification_uri_complete")) or trusted_http_url(body.get("verification_uri"))
    if not isinstance(device_code, str) or not device_code or not isinstance(user_code, str) or not user_code or verification is None:
        raise OAuthLoginError(f"Invalid Kimi Code device authorization response: {body}")
    interval_raw = body.get("interval")
    interval = (
        float(interval_raw)
        if isinstance(interval_raw, (int, float)) and not isinstance(interval_raw, bool) and interval_raw > 0
        else _DEFAULT_POLL_INTERVAL
    )
    expires_raw = body.get("expires_in")
    expires_in = (
        float(expires_raw) if isinstance(expires_raw, (int, float)) and not isinstance(expires_raw, bool) and expires_raw > 0 else _DEFAULT_EXPIRES_IN
    )
    interaction.notify_device_code(user_code=user_code, verification_uri=verification)

    def poll() -> tuple[str, object]:
        poll_status, poll_body = http_form(
            f"{host}/api/oauth/token",
            {"client_id": _CLIENT_ID, "device_code": device_code, "grant_type": "urn:ietf:params:oauth:grant-type:device_code"},
            timeout=_REQUEST_TIMEOUT,
        )
        if poll_status >= 500:
            return "failed", f"Kimi Code device token request failed with status {poll_status}"
        if poll_status == 200 and isinstance(poll_body.get("access_token"), str):
            try:
                return "complete", _parse_token(poll_body, "poll")
            except OAuthLoginError as exc:
                return "failed", str(exc)
        error = poll_body.get("error")
        if error == "authorization_pending":
            return "pending", None
        if error == "slow_down":
            slow_interval = poll_body.get("interval")
            return "slow_down", float(slow_interval) if isinstance(slow_interval, (int, float)) and not isinstance(slow_interval, bool) else None
        if error == "expired_token":
            return "failed", "Kimi Code device authorization expired. Please restart login."
        if error == "access_denied":
            return "failed", "Kimi Code login was denied."
        detail = error_detail(poll_body)
        return "failed", f"Kimi Code device token request failed (status {poll_status}){f': {detail}' if detail and isinstance(error, str) else ''}"

    return poll_device_flow(interval_seconds=interval, expires_in_seconds=expires_in, wait_before_first_poll=True, poll=poll)


def _refresh_once(host: str, refresh_token: str) -> tuple[int, dict[str, object]]:
    return http_form(
        f"{host}/api/oauth/token",
        {"client_id": _CLIENT_ID, "grant_type": "refresh_token", "refresh_token": refresh_token},
        timeout=_REQUEST_TIMEOUT,
    )


def _refresh(credential: OAuthCredential) -> OAuthCredential:
    host = _oauth_host()
    last_error: Exception | None = None
    for attempt in range(_REFRESH_MAX_RETRIES + 1):
        if attempt > 0:
            time.sleep(1000 * 2 ** (attempt - 1) / 1000)
        try:
            status, body = _refresh_once(host, credential.refresh)
        except OAuthLoginError as exc:
            last_error = exc
            continue
        if status == 200:
            return _parse_token(body, "refresh")
        if status in (401, 403) or body.get("error") == "invalid_grant":
            raise OAuthLoginError(f"Kimi Code token refresh unauthorized (status {status})")
        if (status == 429 or status >= 500) and attempt < _REFRESH_MAX_RETRIES:
            last_error = OAuthLoginError(f"Kimi Code token refresh failed with status {status}")
            continue
        raise OAuthLoginError(f"Kimi Code token refresh failed with status {status}: {body}")
    raise last_error if last_error is not None else OAuthLoginError("Kimi Code token refresh failed")


FLOW = OAuthFlowDef(provider_id="kimi-code", name="Kimi Code (subscription)", login=_login, refresh=_refresh)
