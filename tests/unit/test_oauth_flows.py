"""OAuth account sign-in flows: shared primitives and per-vendor login/refresh (HTTP mocked)."""

from __future__ import annotations

import base64
import hashlib
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from voidcode.auth_store import AuthStore
from voidcode.capabilities.providers.native import (
    oauth_anthropic,
    oauth_common,
    oauth_copilot,
    oauth_kimi,
    oauth_openai_chatgpt,
    oauth_openrouter,
    oauth_xai,
)
from voidcode.capabilities.providers.native.credentials import OAuthCredential
from voidcode.capabilities.providers.native.oauth_common import (
    LoginOptions,
    OAuthCallbackServer,
    OAuthLoginError,
    PollComplete,
    PollPending,
    PollSlowDown,
    generate_pkce,
    poll_device_flow,
)
from voidcode.capabilities.providers.native.oauth_flows import refresh_credential, refresh_stored_credentials


class FakeInteraction:
    """Scripted AuthInteraction: records notifications, answers prompts from lambdas."""

    def __init__(
        self,
        *,
        text: str = "",
        select: str | None = None,
        manual: str | Callable[[str], str] | None = None,
        on_auth_url: Callable[[str], None] | None = None,
    ) -> None:
        self._text = text
        self._select = select
        self._manual = manual
        self._on_auth_url = on_auth_url
        self.auth_urls: list[str] = []
        self.device_codes: list[tuple[str, str]] = []
        self.progress: list[str] = []

    def prompt_text(self, message: str, *, placeholder: str = "") -> str:
        _ = (message, placeholder)
        return self._text

    def prompt_manual_code(self, message: str, *, placeholder: str = "") -> str:
        _ = message
        if callable(self._manual):
            return self._manual(placeholder)
        return self._manual or ""

    def prompt_select(self, message: str, options: tuple[tuple[str, str], ...]) -> str:
        _ = message
        assert self._select is not None, f"unexpected select prompt: {options}"
        assert self._select in {option_id for option_id, _label in options}
        return self._select

    def notify_auth_url(self, url: str, *, instructions: str | None = None) -> None:
        _ = instructions
        self.auth_urls.append(url)
        if self._on_auth_url is not None:
            self._on_auth_url(url)

    def notify_device_code(self, *, user_code: str, verification_uri: str) -> None:
        self.device_codes.append((user_code, verification_uri))

    def notify_progress(self, message: str) -> None:
        self.progress.append(message)


def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    return sleeps


def test_pkce_challenge_matches_verifier() -> None:
    verifier, challenge = generate_pkce()
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    assert challenge == expected
    assert len(verifier) >= 43


def test_device_poller_pending_slow_down_then_complete() -> None:
    outcomes = [PollPending(), PollSlowDown(None), PollComplete("done")]
    sleeps: list[float] = []
    result = poll_device_flow(
        interval_seconds=0.01, expires_in_seconds=600, wait_before_first_poll=True, poll=lambda: outcomes.pop(0), sleep=sleeps.append
    )
    assert result == "done"
    assert sleeps == [1.0, 1.0, 6.0]


def test_device_poller_times_out() -> None:
    with pytest.raises(OAuthLoginError, match="timed out"):
        poll_device_flow(interval_seconds=1, expires_in_seconds=0.05, wait_before_first_poll=False, poll=lambda: PollPending(), sleep=lambda _s: None)


def test_callback_server_accepts_only_matching_state_and_serves_html_pages() -> None:
    server = OAuthCallbackServer.start(provider_name="Test", host="127.0.0.1", port=0, path="/cb", state="good")
    try:
        with pytest.raises(urllib.error.HTTPError) as wrong:
            urllib.request.urlopen(f"{server.redirect_uri}?code=nope&state=bad", timeout=5)
        assert wrong.value.code == 400
        error_page = wrong.value.read().decode("utf-8")
        assert "text/html" in wrong.value.headers.get_content_type()
        assert "Authentication failed" in error_page

        favicon = urllib.request.urlopen(f"{server.redirect_uri.rsplit('/', 1)[0]}/favicon.ico", timeout=5)
        assert favicon.status == 204

        pages: list[tuple[int, str, str]] = []

        def complete() -> None:
            with urllib.request.urlopen(f"{server.redirect_uri}?code=abc&state=good", timeout=5) as response:
                pages.append((response.status, response.headers.get_content_type(), response.read().decode("utf-8")))

        thread = threading.Thread(target=complete)
        thread.start()
        result = server.wait(timeout=5)
        thread.join(timeout=5)
        assert result.code == "abc"
        ((status, content_type, page),) = pages
        assert status == 200
        assert content_type == "text/html"
        assert "Signed in to Test" in page
        assert "You can close this window" in page
    finally:
        server.close()


def test_xai_device_login_and_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_sleep(monkeypatch)
    calls: list[tuple[str, dict[str, str]]] = []

    def fake_form(url: str, fields: Mapping[str, str], **_kwargs: object) -> tuple[int, dict[str, object]]:
        calls.append((url, dict(fields)))
        if url.endswith("/device/code"):
            return 200, {
                "device_code": "dc-1",
                "user_code": "USER-1",
                "verification_uri": "https://x.ai/activate",
                "verification_uri_complete": "https://x.ai/activate?code=USER-1",
                "interval": 1,
                "expires_in": 600,
            }
        assert url.endswith("/token")
        if fields["grant_type"] == "refresh_token":
            return 200, {"access_token": "acc-2", "expires_in": 3600}
        if len([call for call in calls if call[1].get("grant_type", "").endswith("device_code")]) == 1:
            return 400, {"error": "authorization_pending"}
        return 200, {"access_token": "acc-1", "refresh_token": "ref-1", "expires_in": 3600}

    monkeypatch.setattr(oauth_xai, "http_form", fake_form)
    interaction = FakeInteraction()
    credential = oauth_xai.FLOW.login(interaction, LoginOptions())
    assert interaction.device_codes == [("USER-1", "https://x.ai/activate?code=USER-1")]
    assert credential.access == "acc-1"
    assert credential.refresh == "ref-1"
    assert credential.expires > int(time.time() * 1000)

    refreshed = oauth_xai.FLOW.refresh(credential)
    assert refreshed.access == "acc-2"
    assert refreshed.refresh == "ref-1"  # omitted on refresh: previous token kept


def test_kimi_device_login_and_refresh_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps = _no_sleep(monkeypatch)
    refresh_attempts = {"count": 0}

    def fake_form(url: str, fields: Mapping[str, str], **_kwargs: object) -> tuple[int, dict[str, object]]:
        if url.endswith("/device_authorization"):
            return 200, {
                "device_code": "dc-9",
                "user_code": "KIMI-9",
                "verification_uri": "https://kimi.com/device",
                "verification_uri_complete": "https://kimi.com/device?user_code=KIMI-9",
                "interval": 1,
                "expires_in": 600,
            }
        assert fields["grant_type"] in ("urn:ietf:params:oauth:grant-type:device_code", "refresh_token")
        if fields["grant_type"] == "refresh_token":
            refresh_attempts["count"] += 1
            if refresh_attempts["count"] < 3:
                return 500, {"error": "server_error"}
            return 200, {"access_token": "acc-k2", "refresh_token": "ref-k2", "expires_in": 7200}
        return 200, {"access_token": "acc-k1", "refresh_token": "ref-k1", "expires_in": 7200}

    monkeypatch.setattr(oauth_kimi, "http_form", fake_form)
    credential = oauth_kimi.FLOW.login(FakeInteraction(), LoginOptions())
    assert (credential.access, credential.refresh) == ("acc-k1", "ref-k1")

    refreshed = oauth_kimi.FLOW.refresh(credential)
    assert (refreshed.access, refreshed.refresh) == ("acc-k2", "ref-k2")
    assert sleeps[-2:] == [1.0, 2.0]


def test_copilot_device_login_exchange_and_models(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_sleep(monkeypatch)

    def fake_form(url: str, fields: Mapping[str, str], **_kwargs: object) -> tuple[int, dict[str, object]]:
        if url.endswith("/login/device/code"):
            assert fields["client_id"] == oauth_copilot._CLIENT_ID
            return 200, {
                "device_code": "dc-gh",
                "user_code": "GH-1",
                "verification_uri": "https://github.com/login/device",
                "interval": 1,
                "expires_in": 600,
            }
        assert url.endswith("/login/oauth/access_token")
        return 200, {"access_token": "gho_github"}

    def fake_get(url: str, **_kwargs: object) -> tuple[int, dict[str, object]]:
        if url.endswith("/copilot_internal/v2/token"):
            return 200, {"token": "tid=1;proxy-ep=proxy.individual.githubcopilot.com;", "expires_at": 4102444800}
        assert url.endswith("/models")
        return 200, {
            "data": [
                {"id": "gpt-5", "capabilities": {"supports": {"tool_calls": True}}, "model_picker_enabled": True, "policy": {"state": "enabled"}},
                {"id": "claude-x", "capabilities": {"supports": {"tool_calls": True}}, "model_picker_enabled": False, "policy": {"state": "enabled"}},
            ]
        }

    monkeypatch.setattr(oauth_copilot, "http_form", fake_form)
    monkeypatch.setattr(oauth_copilot, "http_get_json", fake_get)
    credential = oauth_copilot.FLOW.login(FakeInteraction(text=""), LoginOptions())
    assert credential.refresh == "gho_github"
    assert credential.access.startswith("tid=1;")
    assert credential.extra["availableModelIds"] == ("gpt-5",)  # own_json_object freezes arrays to tuples
    assert "enterpriseUrl" not in credential.extra
    assert oauth_copilot.copilot_base_url(credential.access, None) == "https://api.individual.githubcopilot.com"


def test_openrouter_manual_paste_login(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_json(url: str, payload: Mapping[str, object], **_kwargs: object) -> tuple[int, dict[str, object]]:
        assert payload["code"] == "mint-code"
        return 200, {"key": "sk-or-minted"}

    monkeypatch.setattr(oauth_openrouter, "http_json", fake_json)
    interaction = FakeInteraction(manual=lambda placeholder: f"{placeholder}?code=mint-code")
    credential = oauth_openrouter.FLOW.login(interaction, LoginOptions())
    assert credential.access == "sk-or-minted"
    assert credential.refresh == ""
    assert oauth_openrouter.FLOW.refresh(credential) == credential
    authorize = urllib.parse.urlparse(interaction.auth_urls[0])
    params = urllib.parse.parse_qs(authorize.query)
    assert params["code_challenge_method"] == ["S256"]


def test_anthropic_copy_code_login(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_json(url: str, payload: Mapping[str, object], **_kwargs: object) -> tuple[int, dict[str, object]]:
        captured.update(payload)
        return 200, {"access_token": "acc-ant", "refresh_token": "ref-ant", "expires_in": 3600}

    monkeypatch.setattr(oauth_anthropic, "http_json", fake_json)
    interaction = FakeInteraction(select=oauth_anthropic._COPY_CODE_METHOD)
    state_from_url: dict[str, str] = {}

    def manual(_placeholder: str) -> str:
        authorize = urllib.parse.urlparse(interaction.auth_urls[0])
        state_from_url["state"] = urllib.parse.parse_qs(authorize.query)["state"][0]
        return f"the-code#{state_from_url['state']}"

    interaction._manual = manual  # noqa: SLF001 - test script hook
    credential = oauth_anthropic.FLOW.login(interaction, LoginOptions())
    assert credential.access == "acc-ant"
    assert captured["redirect_uri"] == oauth_anthropic._COPY_CODE_REDIRECT_URI
    assert captured["state"] == state_from_url["state"]
    assert captured["client_id"] == oauth_anthropic._CLIENT_ID


def test_anthropic_browser_login_via_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_json(url: str, payload: Mapping[str, object], **_kwargs: object) -> tuple[int, dict[str, object]]:
        assert payload["code"] == "browser-code"
        return 200, {"access_token": "acc-br", "refresh_token": "ref-br", "expires_in": 3600}

    monkeypatch.setattr(oauth_anthropic, "http_json", fake_json)
    blocker = threading.Event()

    def fetch_callback(authorize_url: str) -> None:
        params = urllib.parse.parse_qs(urllib.parse.urlparse(authorize_url).query)
        redirect = params["redirect_uri"][0]
        state = params["state"][0]
        for _attempt in range(50):
            try:
                urllib.request.urlopen(f"{redirect}?code=browser-code&state={state}", timeout=5).read()
                return
            except OSError:
                time.sleep(0.05)

    interaction = FakeInteraction(select=oauth_anthropic._BROWSER_METHOD, manual=lambda _p: blocker.wait())
    interaction._on_auth_url = lambda url: threading.Thread(target=fetch_callback, args=(url,), daemon=True).start()
    credential = oauth_anthropic.FLOW.login(interaction, LoginOptions(callback_port=0))
    assert credential.access == "acc-br"


def test_openai_chatgpt_manual_login_and_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_form(url: str, fields: Mapping[str, str], **_kwargs: object) -> tuple[int, dict[str, object]]:
        if fields["grant_type"] == "authorization_code":
            assert fields["client_id"] == "issued-1"
            return 200, {"access_token": "acc-oa", "refresh_token": "ref-oa", "expires_in": 3600, "id_token": "h.p.s"}
        assert fields["client_id"] == "issued-1"
        return 200, {"access_token": "acc-oa2", "refresh_token": "ref-oa2", "expires_in": 3600, "id_token": "h.p.s"}

    monkeypatch.setattr(oauth_openai_chatgpt, "http_form", fake_form)
    interaction = FakeInteraction()

    def manual(placeholder: str) -> str:
        authorize = urllib.parse.urlparse(interaction.auth_urls[0])
        state = urllib.parse.parse_qs(authorize.query)["state"][0]
        return f"{placeholder}?code=code-1&state={state}&client_id=issued-1"

    interaction._manual = manual  # noqa: SLF001 - test script hook
    credential = oauth_openai_chatgpt.FLOW.login(interaction, LoginOptions(device_id="123e4567-e89b-12d3-a456-426614174000", callback_port=0))
    assert credential.access == "acc-oa"
    assert credential.extra["clientId"] == "issued-1"
    assert oauth_openai_chatgpt.FLOW.refresh(credential).access == "acc-oa2"
    with pytest.raises(OAuthLoginError, match="issued client ID"):
        oauth_openai_chatgpt.FLOW.refresh(OAuthCredential(access="a", refresh="r", expires=1))


def test_refresh_stored_credentials_refreshes_only_expired_with_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_sleep(monkeypatch)
    calls: list[dict[str, str]] = []

    def fake_form(url: str, fields: Mapping[str, str], **_kwargs: object) -> tuple[int, dict[str, object]]:
        calls.append(dict(fields))
        return 200, {"access_token": "acc-new", "refresh_token": "ref-new", "expires_in": 3600}

    monkeypatch.setattr(oauth_xai, "http_form", fake_form)
    store = AuthStore(tmp_path / "state" / "auth.json")
    now_ms = int(time.time() * 1000)
    store.put("xai", OAuthCredential(access="acc-old", refresh="ref-old", expires=now_ms))
    store.put("openrouter", OAuthCredential(access="sk-or", refresh="", expires=now_ms))
    updated = refresh_stored_credentials(store, store.read_all(), now_ms=now_ms)
    assert updated["xai"].access == "acc-new"  # type: ignore[attr-defined]
    assert store.read("xai").access == "acc-new"  # type: ignore[attr-defined]
    assert updated["openrouter"].access == "sk-or"  # type: ignore[attr-defined]
    assert len(calls) == 1


def test_anthropic_config_carries_auth_header() -> None:
    from voidcode.capabilities.providers.native.config import parse_provider_configs_payload

    configs = parse_provider_configs_payload({"kimi-code": {"api_key": "k", "auth_header": "Authorization"}}, source="test")
    assert configs is not None
    entry = configs.entry("kimi-code")
    assert entry is not None and entry.auth_header == "Authorization"


@pytest.mark.parametrize("bad_refresh", [None, "", "   "])
def test_refresh_credential_missing_refresh_token_fails_visibly(bad_refresh: object) -> None:
    cred = OAuthCredential(access="acc-only", refresh="placeholder", expires=1)
    object.__setattr__(cred, "refresh", bad_refresh)

    class _PinnedStore:
        def read(self, provider_id: str) -> OAuthCredential | None:
            _ = provider_id
            return cred

        def modify(self, provider_id: str, fn: Callable[[object], object]) -> object:
            _ = provider_id
            result = fn(cred)
            raise AssertionError(f"modify should not commit when refresh token is missing: {result!r}")

    with pytest.raises(OAuthLoginError, match="voidcode auth login xai"):
        refresh_credential(_PinnedStore(), "xai", now_ms=10_000)  # ty: ignore[invalid-argument-type]


def test_oauth_common_retries_429_and_5xx_only(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    from email.message import Message

    sleeps = _no_sleep(monkeypatch)

    def _http_error(url: str, code: int, body: bytes, *, retry_after: str | None = None) -> urllib.error.HTTPError:
        headers = Message()
        if retry_after is not None:
            headers["Retry-After"] = retry_after
        return urllib.error.HTTPError(url, code, f"HTTP {code}", headers, io.BytesIO(body))

    class _OkResponse:
        status = 200
        headers: dict[str, str] = {}

        def __enter__(self) -> _OkResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return b'{"access_token":"ok"}'

    # 429 (with Retry-After) -> 503 (exponential fallback 1.0s) -> 200 succeeds.
    outcomes: list[object] = [
        _http_error("https://oauth.test/token", 429, b'{"error":"rate_limited"}', retry_after="2"),
        _http_error("https://oauth.test/token", 503, b'{"error":"unavailable"}'),
        _OkResponse(),
    ]
    calls = 0

    def fake_urlopen(request: urllib.request.Request, timeout: float = 30.0) -> object:
        nonlocal calls
        _ = request, timeout
        item = outcomes[calls]
        calls += 1
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    status, body = oauth_common.http_form("https://oauth.test/token", {"grant_type": "refresh_token"})
    assert status == 200
    assert body == {"access_token": "ok"}
    assert calls == 3
    assert sleeps == [2.0, 1.0]

    # 401/400/403 never retry and never sleep.
    for non_retryable in (400, 401, 403):
        sleeps.clear()
        calls = 0
        outcomes = [_http_error("https://oauth.test/token", non_retryable, b'{"error":"invalid_grant"}')]
        status, body = oauth_common.http_form("https://oauth.test/token", {"grant_type": "refresh_token"})
        assert status == non_retryable
        assert body == {"error": "invalid_grant"}
        assert calls == 1
        assert sleeps == []

    # Retry-After > cap stops immediately without sleeping.
    sleeps.clear()
    calls = 0
    outcomes = [_http_error("https://oauth.test/token", 429, b'{"error":"slow_down"}', retry_after="60")]
    status, body = oauth_common.http_form("https://oauth.test/token", {"grant_type": "refresh_token"})
    assert status == 429
    assert body == {"error": "slow_down"}
    assert calls == 1
    assert sleeps == []

    # Sustained 500 exhausts after 3 attempts with exponential backoff [0.5, 1.0].
    sleeps.clear()
    calls = 0
    outcomes = [
        _http_error("https://oauth.test/token", 500, b'{"error":"boom"}'),
        _http_error("https://oauth.test/token", 500, b'{"error":"boom"}'),
        _http_error("https://oauth.test/token", 500, b'{"error":"boom"}'),
    ]
    status, body = oauth_common.http_get_json("https://oauth.test/userinfo")
    assert status == 500
    assert body == {"error": "boom"}
    assert calls == 3
    assert sleeps == [0.5, 1.0]
