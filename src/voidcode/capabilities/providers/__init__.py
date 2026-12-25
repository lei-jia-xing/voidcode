"""Shared provider adapters and the optional provider information plugin.

Catalog/protocol data, SDK wire adapters and registered providers are shared by
core defaults and plugin admission. The factory adds read-only information views.
"""

from collections.abc import Mapping
from contextlib import ExitStack

from voidcode.capabilities.model_roles import (
    MODEL_ROLES,
    VALID_MODEL_ROLE_MAP,
    ModelRoleAnswer,
    ModelRoleName,
    ModelRoleRequest,
)
from voidcode.sdk.plugin import Plugin, PluginQueryCaller, strict_plugin_config


def _parse_model_roles(config: Mapping[str, object] | None) -> dict[ModelRoleName, str]:
    raw = None if config is None else config.get("model_roles")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("providers config model_roles must be a mapping")
    parsed: dict[ModelRoleName, str] = {}
    for role_name, target in raw.items():
        typed_role = VALID_MODEL_ROLE_MAP.get(role_name) if isinstance(role_name, str) else None
        if typed_role is None:
            raise ValueError(f"unsupported model role: {role_name!r}")
        if not isinstance(target, str) or "/" not in target or not target.strip():
            raise ValueError(f"model_roles[{role_name!r}] must be a non-empty '<provider>/<model>' string")
        parsed[typed_role] = target
    return parsed


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    # Deferred: importing dispatch pulls every native wire + vendor SDK (~2.6s);
    # config-only callers (resolve_providers, catalog reads) must not pay it.
    from .dispatch import build_registered_providers, native_provider_inputs
    from .panels import ProviderFacts, create_model_command, create_model_view, create_providers_command, create_providers_view
    from .retry import RetryingTurnProvider

    config = strict_plugin_config(config, "providers", keep_injected=("providers", "model_roles", "oauth_refresh"))
    registered = build_registered_providers(native_provider_inputs(dict(config or {})))
    providers = tuple(RetryingTurnProvider(provider, policy_for=provider.retry_policy_for) for provider in registered)
    facts = ProviderFacts.from_config(config)
    roles = _parse_model_roles(config)

    def _query_model_role(request: ModelRoleRequest, caller: PluginQueryCaller) -> ModelRoleAnswer | None:
        _ = caller
        target = roles.get(request.role)
        return None if target is None else ModelRoleAnswer(role=request.role, model=target)

    def close() -> None:
        with ExitStack() as stack:
            for provider in registered:
                stack.callback(provider.close)

    return Plugin(
        commands=(
            create_providers_command(facts),
            create_model_command(facts, registered),
        ),
        providers=providers,
        views=(create_providers_view(facts), create_model_view(facts)),
        queries=(MODEL_ROLES.bind(_query_model_role),),
        close=close,
    )
