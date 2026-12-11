"""GitHub Copilot OAuth flow: device sign-in, then token exchange.

The stored ``refresh`` is the GitHub OAuth access token from the device
flow; ``access`` is the short-lived Copilot token minted from it, and the
refresh exchange re-mints it. The account's model list is recorded in the
credential ``extra`` at login/refresh (the static catalog still governs
which models dispatch here; per-account filtering is a later step). Pi also
enables policy-unconfigured models during login — an account mutation this
port deliberately does not perform.
"""

from __future__ import annotations

import re
import time
import urllib.parse

from .credentials import OAuthCredential
from .oauth_common import (
    AuthInteraction,
    LoginOptions,
    OAuthFlowDef,
    OAuthLoginError,
    PollComplete,
    PollFailed,
    PollOutcome,
    PollPending,
    PollSlowDown,
    http_form,
    http_get_json,
    poll_device_flow,
    slow_down_interval,
    trusted_http_url,
)

_CLIENT_ID = "Iv1.b507a08c87ecfe98"
COPILOT_HEADERS = {
    "User-Agent": "GitHubCopilotChat/0.35.0",
    "Editor-Version": "vscode/1.107.0",
    "Editor-Plugin-Version": "copilot-chat/0.35.0",
    "Copilot-Integration-Id": "vscode-chat",
}
COPILOT_API_VERSION = "2026-06-01"
COPILOT_CHAT_HEADERS = {**COPILOT_HEADERS, "X-GitHub-Api-Version": COPILOT_API_VERSION}
_REFRESH_SKEW_MS = 5 * 60 * 1000
_PROXY_EP = re.compile(r"proxy-ep=([^;]+)")


def normalize_domain(value: str) -> str | None:
    trimmed = value.strip()
    if not trimmed:
        return None
    candidate = trimmed if "://" in trimmed else f"https://{trimmed}"
    hostname = urllib.parse.urlparse(candidate).hostname
    return hostname or None


def _urls(domain: str) -> tuple[str, str, str]:
    return (
        f"https://{domain}/login/device/code",
        f"https://{domain}/login/oauth/access_token",
        f"https://api.{domain}/copilot_internal/v2/token",
    )


def copilot_base_url(token: str | None, enterprise_domain: str | None) -> str:
    """The account's Copilot API host: from the token's ``proxy-ep``, else the enterprise, else github.com."""
    if token:
        match = _PROXY_EP.search(token)
        if match:
            proxy_host = match.group(1)
            api_host = proxy_host.removeprefix("proxy.")
            return f"https://api.{api_host}"
    if enterprise_domain:
        return f"https://copilot-api.{enterprise_domain}"
    return "https://api.individual.githubcopilot.com"


def _exchange(github_token: str, enterprise_domain: str | None) -> OAuthCredential:
    _, _, token_url = _urls(enterprise_domain or "github.com")
    status, body = http_get_json(token_url, headers={"Accept": "application/json", "Authorization": f"Bearer {github_token}", **COPILOT_HEADERS})
    if status != 200:
        raise OAuthLoginError(f"Copilot token exchange failed (HTTP {status}): {body}")
    token = body.get("token")
    expires_at = body.get("expires_at")
    if not isinstance(token, str) or not token or isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        raise OAuthLoginError(f"Invalid Copilot token response fields: {body}")
    extra: dict[str, object] = {}
    if enterprise_domain:
        extra["enterpriseUrl"] = enterprise_domain
    return OAuthCredential(access=token, refresh=github_token, expires=int(expires_at * 1000) - _REFRESH_SKEW_MS, extra=extra)


def _parse_model_catalog(body: dict[str, object]) -> tuple[list[str], list[str]]:
    """(picker-available, classifier) model ids from a Copilot ``/models`` response."""
    data = body.get("data")
    if not isinstance(data, list):
        raise OAuthLoginError("Invalid Copilot models response")
    available: list[str] = []
    classifiers: list[str] = []
    policy_fallback: list[str] = []
    for raw_item in data:
        if not isinstance(raw_item, dict):
            continue
        model_id = raw_item.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        capabilities_raw = raw_item.get("capabilities")
        capabilities: dict[str, object] = capabilities_raw if isinstance(capabilities_raw, dict) else {}
        supports_raw = capabilities.get("supports")
        supports: dict[str, object] = supports_raw if isinstance(supports_raw, dict) else {}
        if supports.get("tool_calls") is False:
            continue
        policy_raw = raw_item.get("policy")
        policy: dict[str, object] = policy_raw if isinstance(policy_raw, dict) else {}
        if capabilities.get("type") == "decisions":
            if policy.get("state") != "disabled":
                classifiers.append(model_id)
            continue
        if raw_item.get("model_picker_enabled") is True and policy.get("state") != "disabled":
            available.append(model_id)
        elif policy.get("state") == "enabled":
            policy_fallback.append(model_id)
    if not available:
        available = policy_fallback
    return available, classifiers


def _fetch_models(access_token: str, enterprise_domain: str | None, *, max_retries: int, max_elapsed: float) -> tuple[list[str], list[str]]:
    base_url = copilot_base_url(access_token, enterprise_domain)
    deadline = time.monotonic() + max_elapsed if max_elapsed > 0 else None
    attempt = 0
    while True:
        status, body = http_get_json(
            f"{base_url}/models",
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {access_token}",
                **COPILOT_HEADERS,
                "X-GitHub-Api-Version": COPILOT_API_VERSION,
            },
        )
        if status == 429 and attempt < max_retries:
            attempt += 1
            delay = 0.5 * 2 ** (attempt - 1)
            if deadline is not None and time.monotonic() + delay >= deadline:
                break
            time.sleep(delay)
            continue
        if status != 200:
            raise OAuthLoginError(f"Copilot models fetch failed (HTTP {status}): {body}")
        return _parse_model_catalog(body)
    raise OAuthLoginError("Copilot models fetch failed (HTTP 429): rate limited")


def _with_models(credential: OAuthCredential, enterprise_domain: str | None, *, required: bool) -> OAuthCredential:
    try:
        available, classifiers = _fetch_models(
            credential.access, enterprise_domain, max_retries=2 if required else 0, max_elapsed=5.0 if required else 0.0
        )
    except OAuthLoginError:
        if required:
            raise
        return credential
    extra = {**credential.extra, "availableModelIds": available, "availableClassifierModelIds": classifiers}
    return OAuthCredential(access=credential.access, refresh=credential.refresh, expires=credential.expires, extra=extra)


def _login(interaction: AuthInteraction, _options: LoginOptions) -> OAuthCredential:
    entered = interaction.prompt_text("GitHub Enterprise URL/domain (blank for github.com)", placeholder="company.ghe.com")
    enterprise_domain = normalize_domain(entered)
    if entered.strip() and enterprise_domain is None:
        raise OAuthLoginError("Invalid GitHub Enterprise URL/domain")
    domain = enterprise_domain or "github.com"
    device_url, access_token_url, _ = _urls(domain)
    status, body = http_form(device_url, {"client_id": _CLIENT_ID, "scope": "read:user"}, headers={"User-Agent": COPILOT_HEADERS["User-Agent"]})
    if status != 200:
        raise OAuthLoginError(f"GitHub device flow failed (HTTP {status}): {body}")
    device_code = body.get("device_code")
    user_code = body.get("user_code")
    verification_uri = trusted_http_url(body.get("verification_uri"))
    expires_in = body.get("expires_in")
    if not isinstance(device_code, str) or not device_code or not isinstance(user_code, str) or not user_code or verification_uri is None:
        raise OAuthLoginError(f"Invalid device code response fields: {body}")
    if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)):
        raise OAuthLoginError(f"Invalid device code response fields: {body}")
    interval_raw = body.get("interval")
    interval = float(interval_raw) if isinstance(interval_raw, (int, float)) and not isinstance(interval_raw, bool) else None
    interaction.notify_device_code(user_code=user_code, verification_uri=verification_uri)

    def poll() -> PollOutcome[str]:
        poll_status, poll_body = http_form(
            access_token_url,
            {"client_id": _CLIENT_ID, "device_code": device_code, "grant_type": "urn:ietf:params:oauth:grant-type:device_code"},
            headers={"User-Agent": COPILOT_HEADERS["User-Agent"]},
        )
        access_token = poll_body.get("access_token")
        if poll_status == 200 and isinstance(access_token, str) and access_token:
            return PollComplete(access_token)
        error = poll_body.get("error")
        if error == "authorization_pending":
            return PollPending()
        if error == "slow_down":
            return PollSlowDown(slow_down_interval(poll_body))
        if isinstance(error, str):
            description = poll_body.get("error_description")
            suffix = f": {description}" if isinstance(description, str) and description else ""
            return PollFailed(f"Device flow failed: {error}{suffix}")
        return PollFailed("Invalid device token response")

    github_token = poll_device_flow(interval_seconds=interval, expires_in_seconds=float(expires_in), wait_before_first_poll=True, poll=poll)
    credential = _exchange(github_token, enterprise_domain)
    return _with_models(credential, enterprise_domain, required=True)


def _refresh(credential: OAuthCredential) -> OAuthCredential:
    enterprise_raw = credential.extra.get("enterpriseUrl")
    enterprise_domain = normalize_domain(enterprise_raw) if isinstance(enterprise_raw, str) else None
    refreshed = _exchange(credential.refresh, enterprise_domain)
    if "availableModelIds" in credential.extra or "availableClassifierModelIds" in credential.extra:
        refreshed = _with_models(refreshed, enterprise_domain, required=False)
        # A failed best-effort refetch keeps the previous account lists.
        if "availableModelIds" not in refreshed.extra:
            extra = {
                **refreshed.extra,
                **{key: credential.extra[key] for key in ("availableModelIds", "availableClassifierModelIds") if key in credential.extra},
            }
            refreshed = OAuthCredential(access=refreshed.access, refresh=refreshed.refresh, expires=refreshed.expires, extra=extra)
    return refreshed


FLOW = OAuthFlowDef(provider_id="github-copilot", name="GitHub Copilot", login=_login, refresh=_refresh)
