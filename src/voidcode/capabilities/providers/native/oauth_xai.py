"""xAI (SuperGrok / X Premium) OAuth flow: RFC 8628 device authorization."""

from __future__ import annotations

import time

from voidcode.auth_store import OAuthCredential

from .oauth_common import AuthInteraction, LoginOptions, OAuthFlowDef, OAuthLoginError, http_form, poll_device_flow, trusted_http_url

_CLIENT_ID = "b1a00492-073a-47ea-816f-4c329264a828"
_SCOPE = "openid profile email offline_access grok-cli:access api:access"
_DEVICE_CODE_URL = "https://auth.x.ai/oauth2/device/code"
_TOKEN_URL = "https://auth.x.ai/oauth2/token"
_REFRESH_SKEW_MS = 5 * 60 * 1000
_DEFAULT_LIFETIME_SECONDS = 3600


def _now_ms() -> int:
    return int(time.time() * 1000)


def _required_string(body: dict[str, object], field: str) -> str:
    value = body.get(field)
    if not isinstance(value, str) or not value:
        raise OAuthLoginError(f"Invalid xAI OAuth response field: {field}")
    return value


def _positive_number(body: dict[str, object], field: str) -> float:
    value = body.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise OAuthLoginError(f"Invalid xAI OAuth response field: {field}")
    return float(value)


def _failure(action: str, status: int, body: dict[str, object]) -> OAuthLoginError:
    error_raw = body.get("error")
    error: str | None = error_raw if isinstance(error_raw, str) else None
    description_raw = body.get("error_description")
    description: str | None = description_raw if isinstance(description_raw, str) else None
    detail = ": ".join(part for part in (error, description) if part)
    return OAuthLoginError(f"xAI OAuth {action} failed (HTTP {status}){f': {detail}' if detail else ''}")


def _credentials_from(body: dict[str, object], previous_refresh: str | None = None) -> OAuthCredential:
    access = _required_string(body, "access_token")
    refresh_raw = body.get("refresh_token")
    if refresh_raw is None and previous_refresh is not None:
        refresh = previous_refresh
    elif isinstance(refresh_raw, str) and refresh_raw:
        refresh = refresh_raw
    else:
        raise OAuthLoginError("Invalid xAI OAuth response field: refresh_token")
    expires_raw = body.get("expires_in")
    if expires_raw is None:
        lifetime: float = _DEFAULT_LIFETIME_SECONDS
    elif isinstance(expires_raw, bool) or not isinstance(expires_raw, (int, float)) or expires_raw <= 0:
        raise OAuthLoginError("Invalid xAI OAuth response field: expires_in")
    else:
        lifetime = float(expires_raw)
    return OAuthCredential(access=access, refresh=refresh, expires=_now_ms() + int(lifetime * 1000) - _REFRESH_SKEW_MS)


def _login(interaction: AuthInteraction, _options: LoginOptions) -> OAuthCredential:
    status, body = http_form(_DEVICE_CODE_URL, {"client_id": _CLIENT_ID, "scope": _SCOPE, "referrer": "pi"})
    if status != 200:
        raise _failure("device authorization", status, body)
    user_code = _required_string(body, "user_code")
    verification_uri = _required_string(body, "verification_uri")
    trusted = trusted_http_url(verification_uri)
    if trusted is None:
        raise OAuthLoginError("Untrusted verification URI in xAI OAuth response")
    verification_complete = trusted_http_url(body.get("verification_uri_complete"))
    interval_raw = body.get("interval")
    interval = float(interval_raw) if isinstance(interval_raw, (int, float)) and not isinstance(interval_raw, bool) and interval_raw > 0 else None
    expires_in = _positive_number(body, "expires_in")
    interaction.notify_device_code(user_code=user_code, verification_uri=verification_complete or trusted)

    def poll() -> tuple[str, object]:
        poll_status, poll_body = http_form(
            _TOKEN_URL,
            {
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "client_id": _CLIENT_ID,
                "device_code": _required_string(body, "device_code"),
            },
        )
        if poll_status == 200:
            try:
                return "complete", _credentials_from(poll_body)
            except OAuthLoginError as exc:
                return "failed", str(exc)
        error = poll_body.get("error")
        if error == "authorization_pending":
            return "pending", None
        if error == "slow_down":
            slow_interval = poll_body.get("interval")
            return "slow_down", float(slow_interval) if isinstance(slow_interval, (int, float)) and not isinstance(slow_interval, bool) else None
        if error in ("access_denied", "authorization_denied"):
            return "failed", "xAI device authorization was denied"
        if error == "expired_token":
            return "failed", "xAI device code expired"
        return "failed", str(_failure("device token polling", poll_status, poll_body))

    return poll_device_flow(interval_seconds=interval, expires_in_seconds=expires_in, wait_before_first_poll=True, poll=poll)


def _refresh(credential: OAuthCredential) -> OAuthCredential:
    status, body = http_form(_TOKEN_URL, {"grant_type": "refresh_token", "client_id": _CLIENT_ID, "refresh_token": credential.refresh})
    if status != 200:
        raise _failure("token refresh", status, body)
    return _credentials_from(body, previous_refresh=credential.refresh)


FLOW = OAuthFlowDef(provider_id="xai", name="xAI (Grok/X subscription)", login=_login, refresh=_refresh)
