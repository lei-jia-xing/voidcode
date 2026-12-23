"""The account sign-in flows this build offers, and stored-credential refresh.

Login entry points stay in the product CLI; this module owns which providers
have an OAuth flow and the locked refresh of an expired stored credential
(double-checked inside the store's ``modify``, so concurrent processes refresh
at most once and a rotated refresh token is never discarded).
"""

from __future__ import annotations

import time
from collections.abc import Mapping

from .credentials import Credential, CredentialStore, OAuthCredential
from .oauth_anthropic import FLOW as _ANTHROPIC_FLOW
from .oauth_common import OAuthFlowDef, OAuthLoginError
from .oauth_copilot import FLOW as _COPILOT_FLOW
from .oauth_kimi import FLOW as _KIMI_FLOW
from .oauth_openai_chatgpt import FLOW as _OPENAI_FLOW
from .oauth_openrouter import FLOW as _OPENROUTER_FLOW
from .oauth_xai import FLOW as _XAI_FLOW

#: Providers with an account sign-in flow, by canonical provider id.
FLOWS: Mapping[str, OAuthFlowDef] = {
    flow.provider_id: flow for flow in (_ANTHROPIC_FLOW, _COPILOT_FLOW, _KIMI_FLOW, _OPENAI_FLOW, _OPENROUTER_FLOW, _XAI_FLOW)
}

#: Refresh a stored OAuth credential once it is this close to expiry.
REFRESH_MARGIN_MS = 5 * 60 * 1000


def get_flow(provider_id: str) -> OAuthFlowDef | None:
    return FLOWS.get(provider_id)


def oauth_expired(credential: OAuthCredential, *, now_ms: int | None = None, margin_ms: int = REFRESH_MARGIN_MS) -> bool:
    current = int(time.time() * 1000) if now_ms is None else now_ms
    return current + margin_ms >= credential.expires


def refresh_credential(
    store: CredentialStore,
    provider_id: str,
    *,
    now_ms: int | None = None,
    force: bool = False,
    stale_access: str | None = None,
) -> Credential | None:
    """Refresh one stored OAuth credential under the store lock.

    Returns the post-refresh credential, the unchanged credential when it was
    not (or no longer) expired, or ``None`` when nothing is stored. When
    ``force=True`` (e.g. after a mid-session HTTP 401), checks ``stale_access``
    under the lock first: if another process already rotated the access token
    in the store, adopts that newer credential without double-spending the
    refresh token.
    """
    flow = FLOWS.get(provider_id)
    if flow is None:
        return store.read(provider_id)

    def _maybe_refresh(current: Credential | None) -> Credential | None:
        if not isinstance(current, OAuthCredential):
            return None
        if stale_access is not None and current.access != stale_access:
            return None
        if not force and not oauth_expired(current, now_ms=now_ms):
            return None
        refresh_token = current.refresh
        if not isinstance(refresh_token, str) or (not refresh_token.strip() and provider_id != _OPENROUTER_FLOW.provider_id):
            raise OAuthLoginError(f"{provider_id} OAuth credential has no refresh token; run `voidcode auth login {provider_id}` to sign in again.")
        return flow.refresh(current)

    return store.modify(provider_id, _maybe_refresh)


def refresh_stored_credentials(store: CredentialStore, stored: Mapping[str, Credential], *, now_ms: int | None = None) -> dict[str, Credential]:
    """Refresh every expired stored OAuth credential that has a flow; returns the updated map."""
    current = int(time.time() * 1000) if now_ms is None else now_ms
    result = dict(stored)
    for provider_id, credential in stored.items():
        if isinstance(credential, OAuthCredential) and provider_id in FLOWS and oauth_expired(credential, now_ms=current):
            refreshed = refresh_credential(store, provider_id, now_ms=current)
            if refreshed is not None:
                result[provider_id] = refreshed
    return result


__all__ = [
    "FLOWS",
    "REFRESH_MARGIN_MS",
    "get_flow",
    "oauth_expired",
    "refresh_credential",
    "refresh_stored_credentials",
]
