"""Retry scheduling follows structured provider hints, not guessed prose."""

from collections.abc import Mapping

import pytest

from voidcode.capabilities.providers.native.errors import parse_provider_error


def _configs(raw: Mapping[str, object]):
    """The parsed provider configs; an accepted configuration is never None."""
    from voidcode.capabilities.providers.native.config import parse_provider_configs_payload

    configs = parse_provider_configs_payload(raw, source="test")
    assert configs is not None
    return configs


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf"), float("-inf"), "NaN", "Infinity", True])
def test_invalid_retry_delays_are_ignored(value):
    assert parse_provider_error({"status_code": 429, "retry_after": value}).retry_after is None
    assert parse_provider_error({"status_code": 429, "headers": {"Retry-After": value}}).retry_after is None


def test_structured_delays_preserve_zero_and_choose_longest():
    assert parse_provider_error({"retry_after": 0}).retry_after == 0
    error = parse_provider_error({"status_code": 429, "headers": {"Retry-After": "2", "retry-after-ms": "5000"}})
    assert error.retry_after == 5
    assert error.kind == "rate_limit"
    assert parse_provider_error({"retry_after": 7200}).retry_after == 3600


def test_error_prose_is_not_a_retry_schedule():
    error = parse_provider_error({"status_code": 429, "message": "Try again in 2 hours; reset at 2099-01-01 12:00:00"})
    assert error.retry_after is None
    assert "Try again" in error.message


def test_google_stream_error_keeps_stream_identity():
    from google.genai.errors import APIError

    from voidcode.capabilities.providers.native.google_native import GoogleGenAIProvider

    error = GoogleGenAIProvider._map_exception(
        APIError(429, {"error": {"message": "rate limited"}}), provider_name="google", model_name="model", source="stream"
    )
    assert error.kind == "rate_limit"
    assert (error.details or {})["source"] == "stream"
    assert error.message == "rate limited"


def test_unsupported_retry_configuration_is_rejected():
    from voidcode.capabilities.providers.dispatch import provider_configs

    with pytest.raises(ValueError, match="transient_retry"):
        provider_configs({"providers": {"openai": {"transient_retry": {"max_retries": 3}}}})


@pytest.mark.parametrize("field", ["refresh_token", "refresh_leeway_seconds"])
def test_unimplemented_token_refresh_configuration_is_rejected(field):
    from voidcode.capabilities.providers.dispatch import provider_configs

    with pytest.raises(ValueError, match=field):
        provider_configs({"providers": {"github-copilot": {"auth": {"method": "oauth", "token": "supplied-token", field: "unused"}}}})


def test_copilot_auth_requires_a_token_from_the_admitted_config():
    from voidcode.capabilities.providers.native.config import CopilotProviderConfig, parse_provider_configs_payload

    with pytest.raises(ValueError, match="requires token"):
        parse_provider_configs_payload({"github-copilot": {"auth": {"method": "token"}}}, source="test")
    configs = _configs({"github-copilot": {"auth": {"method": "token", "token": "test-token"}}})
    copilot = configs.entry("github-copilot")
    assert isinstance(copilot, CopilotProviderConfig) and copilot.auth is not None
    assert copilot.auth.token == "test-token"


@pytest.mark.parametrize("value", [0, -1, True, "30", float("nan"), float("inf"), float("-inf")])
def test_provider_timeout_requires_a_finite_positive_number(value):
    from voidcode.capabilities.providers.native.config import parse_provider_configs_payload

    with pytest.raises(ValueError, match="timeout_seconds"):
        parse_provider_configs_payload({"openai": {"timeout_seconds": value}}, source="test")


@pytest.mark.parametrize("value", [None, 1, 0.25])
def test_provider_timeout_accepts_null_and_positive_numbers(value):

    configs = _configs({"openai": {"timeout_seconds": value}})
    openai = configs.entry("openai")
    assert openai is not None
    assert openai.timeout_seconds == value


@pytest.mark.parametrize("api", ["chat", "responses_api", "", None])
def test_openai_api_protocol_is_explicit_and_strict(api):
    from voidcode.capabilities.providers.native.config import parse_provider_configs_payload

    with pytest.raises(ValueError, match="api"):
        parse_provider_configs_payload({"openai": {"api": api}}, source="test")


@pytest.mark.parametrize(("field", "value"), [("store", "false"), ("store", 0), ("stream_only", "true"), ("stream_only", 1)])
def test_responses_boolean_options_reject_non_booleans(field, value):
    from voidcode.capabilities.providers.native.config import parse_provider_configs_payload

    with pytest.raises(ValueError, match=field):
        parse_provider_configs_payload({"openai": {"api": "responses", field: value}}, source="test")


@pytest.mark.parametrize(
    ("raw", "field"),
    [
        ({"openai": {"store": False}}, "store"),
        ({"openai": {"stream_only": True}}, "stream_only"),
        ({"endpoint": {"store": False}}, "store"),
        ({"custom": {"gw": {"base_url": "http://127.0.0.1:4000/v1", "stream_only": True}}}, "stream_only"),
    ],
)
def test_responses_options_require_responses_api(raw, field):
    from voidcode.capabilities.providers.native.config import parse_provider_configs_payload

    with pytest.raises(ValueError, match=rf"{field} requires api = 'responses'"):
        parse_provider_configs_payload(raw, source="test")


def test_abliteration_accepts_responses_options_without_explicit_api():
    from voidcode.capabilities.providers.native.config import ProviderEndpointConfig

    configs = _configs({"abliteration": {"store": False, "stream_only": True}})
    entry = configs.entry("abliteration")
    assert isinstance(entry, ProviderEndpointConfig)
    assert entry.store is False
    assert entry.stream_only is True


@pytest.mark.parametrize(("field", "value"), [("api_key", 123), ("base_url", False), ("ssl_verify", "false"), ("ssl_verify", 1)])
def test_provider_config_does_not_coerce_strings_or_booleans(field, value):
    from voidcode.capabilities.providers.native.config import parse_provider_configs_payload

    with pytest.raises(ValueError, match=field):
        parse_provider_configs_payload({"endpoint": {field: value}}, source="test")


def test_google_oauth_still_rejects_an_explicit_api_key():
    from voidcode.capabilities.providers.native.config import parse_provider_configs_payload

    with pytest.raises(ValueError, match="api_key.*must not be set"):
        parse_provider_configs_payload({"google": {"auth": {"method": "oauth", "access_token": "token", "api_key": "explicit-key"}}}, source="test")


def test_provider_config_representations_omit_credentials():
    secret = "credential-sentinel-do-not-print"
    raw = {
        "openai": {"api_key": secret},
        "anthropic": {"api_key": secret},
        "google": {"auth": {"method": "oauth", "access_token": secret}},
        "github-copilot": {"auth": {"method": "token", "token": secret}},
        "endpoint": {"api_key": secret},
        "deepseek": {"api_key": secret},
        "custom": {"gateway": {"api_key": secret}},
    }
    configs = _configs(raw)
    assert secret not in repr(configs)
    assert all(secret not in repr(entry) for entry in (*configs.entries.values(), *configs.custom.values()))
    from voidcode.capabilities.providers.native.config import CopilotProviderConfig, GoogleProviderConfig, OpenAIProviderConfig

    openai = configs.entry("openai")
    google = configs.entry("google")
    copilot = configs.entry("github-copilot")
    assert isinstance(openai, OpenAIProviderConfig) and isinstance(google, GoogleProviderConfig) and isinstance(copilot, CopilotProviderConfig)
    assert google.auth is not None and copilot.auth is not None
    assert openai.api_key == secret
    assert google.auth.access_token == secret
    assert copilot.auth.token == secret


@pytest.mark.parametrize("provider", ["openai", "google", "custom"])
def test_invalid_provider_config_traceback_omits_credential_input(provider: str):
    import traceback

    from voidcode.capabilities.providers.native.config import parse_provider_configs_payload

    secret = "credential-sentinel-do-not-print"
    entry = {"api_key": {"unexpected": secret}}
    raw = {provider: {"gateway": entry} if provider == "custom" else entry}
    with pytest.raises(ValueError, match=rf"test\.{provider}.*\.api_key") as caught:
        parse_provider_configs_payload(raw, source="test")
    assert secret not in "".join(traceback.format_exception(caught.value))


def test_zen_google_route_preserves_configured_timeout():
    from voidcode.capabilities.providers.native.config import ProviderEndpointConfig
    from voidcode.capabilities.providers.native.google_native import GoogleGenAIProvider
    from voidcode.capabilities.providers.native.opencode import OpenCodeZenModelProvider

    gateway = OpenCodeZenModelProvider(config=ProviderEndpointConfig(api_key="gateway-key", timeout_seconds=17))
    provider = gateway._wire("google-generative-ai")
    assert isinstance(provider, GoogleGenAIProvider)
    provider_config = provider.config
    assert provider_config is not None and provider_config.auth is not None
    assert provider_config.timeout_seconds == 17
    assert provider_config.auth.api_key == "gateway-key"


@pytest.mark.parametrize("providers", [[], "invalid", {1: {}}, {" ": {}}, {"openai": []}, {"gateway": None}])
def test_registered_provider_ingress_rejects_malformed_shapes(providers):
    from voidcode.capabilities.providers.dispatch import build_registered_providers

    with pytest.raises(ValueError):
        build_registered_providers({"providers": providers})


@pytest.mark.parametrize("name", ["openai", "custom-gateway"])
def test_registered_provider_ingress_rejects_case_collisions(name):
    from voidcode.capabilities.providers.dispatch import build_registered_providers

    with pytest.raises(ValueError, match="duplicate provider id"):
        build_registered_providers({"providers": {name: {"api_key": "first"}, f" {name.upper()} ": {"api_key": "second"}}})


@pytest.mark.parametrize(
    ("name", "auth"),
    [("google", {"method": "oauth", "access_token": "supplied-token"}), ("github-copilot", {"method": "token", "token": "supplied-token"})],
)
def test_nested_auth_accepts_the_empty_flat_key_injected_by_core(name, auth):
    from voidcode.capabilities.providers.dispatch import provider_configs
    from voidcode.capabilities.providers.native.config import CopilotProviderConfig, GoogleProviderConfig

    configs = provider_configs({"providers": {name: {"api_key": None, "auth": auth}}})
    assert configs is not None
    entry = configs.entry(name)
    assert isinstance(entry, (GoogleProviderConfig, CopilotProviderConfig))
    assert entry.auth is not None
    assert entry.auth.method == auth["method"]


@pytest.mark.parametrize("name", ["google", "github-copilot"])
def test_nested_auth_rejects_a_conflicting_flat_key(name):
    from voidcode.capabilities.providers.dispatch import provider_configs

    with pytest.raises(ValueError, match="must not combine api_key"):
        provider_configs({"providers": {name: {"api_key": "flat-key", "auth": {"method": "oauth"}}}})


@pytest.mark.parametrize(
    ("provider", "field", "value"),
    [
        ("anthropic", "beta_headers", "header"),
        ("anthropic", "beta_headers", [123]),
        ("endpoint", "model_map", {"": "model"}),
        ("endpoint", "model_map", {"alias": ""}),
        ("endpoint", "model_map", {1: "model"}),
        ("endpoint", "model_map", {"alias": 123}),
        ("endpoint", "model_map", ["model"]),
        ("endpoint", "auth_scheme", "unknown"),
        ("google", "auth", {"method": "unknown"}),
        ("github-copilot", "auth", {"method": True}),
    ],
)
def test_provider_collection_and_literal_constraints_reject_invalid_values(provider, field, value):
    from voidcode.capabilities.providers.native.config import parse_provider_configs_payload

    with pytest.raises(ValueError, match=field):
        parse_provider_configs_payload({provider: {field: value}}, source="test")


def test_provider_collection_nulls_and_valid_values_have_one_typed_result():
    from voidcode.capabilities.providers.native.config import AnthropicProviderConfig, ProviderEndpointConfig

    empty = _configs({"anthropic": {"beta_headers": None}, "endpoint": {"model_map": None, "auth_scheme": None}})
    empty_anthropic = empty.entry("anthropic")
    empty_endpoint = empty.entry("endpoint")
    assert isinstance(empty_anthropic, AnthropicProviderConfig) and isinstance(empty_endpoint, ProviderEndpointConfig)
    assert empty_anthropic.beta_headers == ()
    assert empty_endpoint.model_map == {}
    assert empty_endpoint.auth_scheme == "bearer"
    configured = _configs(
        {"anthropic": {"beta_headers": ["feature-v1"]}, "endpoint": {"model_map": {"alias": "Case-Preserved"}, "auth_scheme": "none"}}
    )
    configured_anthropic = configured.entry("anthropic")
    configured_endpoint = configured.entry("endpoint")
    assert isinstance(configured_anthropic, AnthropicProviderConfig) and isinstance(configured_endpoint, ProviderEndpointConfig)
    assert configured_anthropic.beta_headers == ("feature-v1",)
    assert configured_endpoint.model_map == {"alias": "Case-Preserved"}
    assert configured_endpoint.auth_scheme == "none"


@pytest.mark.parametrize(
    ("method", "required"), [("api_key", "api_key"), ("oauth", "access_token"), ("service_account", "service_account_json_path")]
)
def test_google_auth_requires_exactly_the_selected_credential(method, required):
    from voidcode.capabilities.providers.native.config import parse_provider_configs_payload

    def parse(auth):
        return parse_provider_configs_payload({"google": {"auth": auth}}, source="test")

    with pytest.raises(ValueError, match=f"{required}.*must be provided"):
        parse({"method": method})
    parsed = parse({"method": method, required: "configured-value"})

    from voidcode.capabilities.providers.native.config import GoogleProviderConfig

    google = parsed.entry("google") if parsed is not None else None
    assert isinstance(google, GoogleProviderConfig) and google.auth is not None
    assert getattr(google.auth, required) == "configured-value"
    for other in {"api_key", "access_token", "service_account_json_path"} - {required}:
        with pytest.raises(ValueError, match=f"{other}.*must not be set"):
            parse({"method": method, required: "configured-value", other: "conflicting-value"})


def test_openai_rejects_anthropic_cache_control_at_request_boundary():
    from voidcode.capabilities.providers.native.openai_native import OpenAIChatCompletionsProvider
    from voidcode.sdk.provider import ProviderExecutionError, ProviderTurnRequest

    with pytest.raises(ProviderExecutionError) as caught:
        OpenAIChatCompletionsProvider()._payload(ProviderTurnRequest(messages=(), model_name="model", cache_retention="long"), stream=False)
    assert caught.value.kind == "unsupported_feature"
    assert (caught.value.details or {})["reason"] == "unsupported_cache_retention"


@pytest.mark.parametrize(
    ("payload", "expected_kind", "expected_retryable"),
    [
        ({"status_code": 400, "message": "prompt is too long: 210000 tokens > 200000"}, "context_limit", False),
        ({"status_code": 413, "message": "413 Request Entity Too Large"}, "payload_rejected", False),
        ({"status_code": 413, "message": "request_too_large: too many tokens"}, "context_limit", False),
        (
            {"status_code": 400, "message": "Extra inputs are not permitted for cache_control"},
            "cache_control_unsupported",
            False,
        ),
        (
            {"status_code": 400, "message": "cache_control cannot be set on an empty text block"},
            "provider_error",
            False,
        ),
        ({"message": "detected thinking loop in model output"}, "thinking_loop", True),
        ({"message": "thought-only response without final output"}, "empty_output", True),
    ],
)
def test_provider_error_taxonomy_distinguishes_overflow_payload_cache_and_stream_faults(payload, expected_kind, expected_retryable):
    parsed = parse_provider_error(payload)
    assert parsed.kind == expected_kind
    assert parsed.retryable is expected_retryable
    assert parsed.guidance


def test_x_should_retry_header_overrides_status_heuristics_except_payload_rejected():
    vetoed_503 = parse_provider_error({"status_code": 503, "headers": {"X-Should-Retry": "false"}, "message": "upstream busy"})
    assert vetoed_503.retryable is False
    assert vetoed_503.details["x_should_retry"] is False

    vetoed_429 = parse_provider_error({"status_code": 429, "headers": {"x-should-retry": "false"}, "message": "rate limit"})
    assert vetoed_429.kind == "rate_limit"
    assert vetoed_429.retryable is False

    approved_400 = parse_provider_error({"status_code": 400, "headers": {"x-should-retry": "true"}, "message": "transient gateway"})
    assert approved_400.retryable is True

    rejected_413 = parse_provider_error({"status_code": 413, "headers": {"x-should-retry": "true"}, "message": "payload too large"})
    assert rejected_413.kind == "payload_rejected"
    assert rejected_413.retryable is False
