"""Provider configuration: wire payloads, resolved configs, and parsing.

Implementation lives in ``_config_payloads`` (per-shape config types, the
payload validation root, and the wire registry derived from them) and
``_config_parse`` (payload -> resolved ``ProviderConfigs``); this module is
the single import surface existing callers use.
"""

from __future__ import annotations

# ruff: noqa: F401 - compatibility re-exports are the point of this facade.
from ._config_parse import parse_provider_configs_payload
from ._config_payloads import (
    PROVIDER_CONFIG_FIELDS,
    PROVIDER_CONFIG_PAYLOAD_KEYS,
    PROVIDER_WIRES,
    AnthropicProviderConfig,
    CopilotAuthMethod,
    CopilotProviderAuthConfig,
    CopilotProviderConfig,
    EndpointAuthScheme,
    GoogleAuthMethod,
    GoogleProviderAuthConfig,
    GoogleProviderConfig,
    OpenAICompatibleProviderConfig,
    OpenAIProviderConfig,
    ProviderConfigEntry,
    ProviderConfigs,
    ProviderConfigsPayload,
    ProviderEndpointConfig,
    RoutedWire,
    openai_compatible_endpoint_config,
)

__all__ = [
    "PROVIDER_CONFIG_FIELDS",
    "PROVIDER_CONFIG_PAYLOAD_KEYS",
    "PROVIDER_WIRES",
    "AnthropicProviderConfig",
    "CopilotAuthMethod",
    "CopilotProviderAuthConfig",
    "CopilotProviderConfig",
    "EndpointAuthScheme",
    "GoogleAuthMethod",
    "GoogleProviderAuthConfig",
    "GoogleProviderConfig",
    "OpenAICompatibleProviderConfig",
    "OpenAIProviderConfig",
    "ProviderConfigEntry",
    "ProviderConfigs",
    "ProviderConfigsPayload",
    "ProviderEndpointConfig",
    "RoutedWire",
    "openai_compatible_endpoint_config",
    "parse_provider_configs_payload",
]
