"""Provider registry: canonical definitions, default hosts, wires, and credential metadata.

The shipped provider table lives here as typed literals — the single source
for provider ids, labels, wires, default endpoints, credential environment
variables, and upstream catalog keys. Per-row comments carry the probe and
divergence provenance that used to ride in a JSON ``notes`` field.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal, TypeIs, assert_never

type ProviderWire = Literal["openai-completions", "anthropic-messages", "google-generative-ai"]
type ProviderConfigKind = Literal["openai", "anthropic", "google", "copilot", "endpoint", "openai_compatible"]


_WIRES: Final[tuple[ProviderWire, ...]] = ("openai-completions", "anthropic-messages", "google-generative-ai")


def is_provider_wire(value: object) -> TypeIs[ProviderWire]:
    """Whether a wire token names one shipped provider wire."""
    return value in _WIRES


@dataclass(frozen=True, slots=True)
class ProviderTableRow:
    """One built-in provider.

    ``env_vars`` are the environment variables that configure it, credential
    first: an OpenAI-compatible vendor reads the rest as fallbacks, the generic
    ``endpoint`` provider takes its base URL from the second, and every other
    provider takes only the first. ``models_dev_keys`` are the upstream
    models.dev keys the model-catalog generator reads; an empty tuple means the
    provider has no generated catalog entry.

    """

    id: str
    label: str
    config_kind: ProviderConfigKind
    default_base_url: str
    env_vars: tuple[str, ...]
    models_dev_keys: tuple[str, ...]

    @property
    def wire(self) -> ProviderWire:
        match self.config_kind:
            case "anthropic":
                return "anthropic-messages"
            case "google":
                return "google-generative-ai"
            case "openai" | "copilot" | "endpoint" | "openai_compatible":
                return "openai-completions"
        assert_never(self.config_kind)


def _build_table(rows: tuple[ProviderTableRow, ...]) -> tuple[ProviderTableRow, ...]:
    seen: set[str] = set()
    for row in rows:
        if row.id in seen:
            raise ValueError(f"provider table declares {row.id!r} twice")
        seen.add(row.id)
    return rows


PROVIDER_TABLE: Final[tuple[ProviderTableRow, ...]] = _build_table(
    (
        # pi routes OpenAI via openai-responses; voidcode has no Responses adapter by default,
        # stays openai-completions, except a stored ChatGPT sign-in which pins api="responses"
        # at resolution unless the file sets api explicitly.
        ProviderTableRow(
            id="openai",
            label="OpenAI",
            config_kind="openai",
            default_base_url="https://api.openai.com/v1",
            env_vars=("OPENAI_API_KEY",),
            models_dev_keys=("openai",),
        ),
        # OAuth access tokens (Claude Pro/Max) arrive via `voidcode auth login anthropic`;
        # stored logins resolve as Bearer auth on this wire. Pi's anthropic-messages API
        # additionally treats sk-ant-oat tokens with Claude Code identity headers; that path is
        # unverified here.
        ProviderTableRow(
            id="anthropic",
            label="Anthropic",
            config_kind="anthropic",
            default_base_url="https://api.anthropic.com",
            env_vars=("ANTHROPIC_API_KEY",),
            models_dev_keys=("anthropic",),
        ),
        # upstream env list = [GOOGLE_API_KEY, GOOGLE_GENERATIVE_AI_API_KEY, GEMINI_API_KEY]; pi
        # names GEMINI_API_KEY, voidcode GOOGLE_API_KEY.
        ProviderTableRow(
            id="google",
            label="Google",
            config_kind="google",
            default_base_url="https://generativelanguage.googleapis.com",
            env_vars=("GOOGLE_API_KEY",),
            models_dev_keys=("google",),
        ),
        ProviderTableRow(
            id="deepseek",
            label="DeepSeek",
            config_kind="openai_compatible",
            default_base_url="https://api.deepseek.com",
            env_vars=("DEEPSEEK_API_KEY",),
            models_dev_keys=("deepseek",),
        ),
        # renamed from grok (id/env only, host unchanged); pi wire=openai-responses, voidcode
        # stays openai-completions. Device-code subscription login via `voidcode auth login xai`
        # stores the access token as this row's key.
        ProviderTableRow(
            id="xai",
            label="xAI",
            config_kind="openai_compatible",
            default_base_url="https://api.x.ai",
            env_vars=("XAI_API_KEY",),
            models_dev_keys=("xai",),
        ),
        # id kept; source key moved to alibaba-cn (upstream api exactly .../compatible-mode/v1 +
        # DASHSCOPE_API_KEY). qwen-portal absent upstream and is another host (portal.qwen.ai).
        ProviderTableRow(
            id="qwen",
            label="Qwen",
            config_kind="openai_compatible",
            default_base_url="https://dashscope.aliyuncs.com/compatible-mode",
            env_vars=("DASHSCOPE_API_KEY",),
            models_dev_keys=("alibaba-cn",),
        ),
        # pi wire=anthropic-messages; voidcode stays openai-completions. upstream key zai
        # declares env ZHIPU_API_KEY, voidcode uses ZAI_API_KEY.
        ProviderTableRow(
            id="zai",
            label="Z.AI",
            config_kind="openai_compatible",
            default_base_url="https://api.z.ai/api/paas/v4",
            env_vars=("ZAI_API_KEY",),
            models_dev_keys=("zai",),
        ),
        # id kept; source key zhipuai (upstream api exactly .../api/paas/v4). zhipuai-coding-
        # plan is a separate product line (/api/coding/paas/v4).
        ProviderTableRow(
            id="zhipuai",
            label="ZhipuAI",
            config_kind="openai_compatible",
            default_base_url="https://open.bigmodel.cn/api/paas/v4",
            env_vars=("ZHIPU_API_KEY", "ZAI_API_KEY"),
            models_dev_keys=("zhipuai",),
        ),
        # renamed from kimi; MOONSHOT_API_KEY first, KIMI_API_KEY kept as fallback.
        ProviderTableRow(
            id="moonshot",
            label="Moonshot",
            config_kind="openai_compatible",
            default_base_url="https://api.moonshot.ai",
            env_vars=("MOONSHOT_API_KEY", "KIMI_API_KEY"),
            models_dev_keys=("moonshotai",),
        ),
        # no longer merges minimax-cn. pi wire=anthropic-messages; voidcode stays openai-
        # completions.
        ProviderTableRow(
            id="minimax",
            label="MiniMax",
            config_kind="openai_compatible",
            default_base_url="https://api.minimax.io",
            env_vars=("MINIMAX_API_KEY",),
            models_dev_keys=("minimax",),
        ),
        # split out of minimax; Anthropic wire. env deliberately distinct from minimax (upstream
        # key minimax-cn declares MINIMAX_API_KEY; upstream host is api.minimax.cn, voidcode
        # host api.minimaxi.com).
        ProviderTableRow(
            id="minimax-cn",
            label="MiniMax CN",
            config_kind="anthropic",
            default_base_url="https://api.minimaxi.com/anthropic",
            env_vars=("MINIMAX_CN_API_KEY",),
            models_dev_keys=("minimax-cn",),
        ),
        # Protocol-specific defaults follow https://opencode.ai/v2/docs/console/api/inference/;
        # the wrapper selects the protocol from catalog metadata.
        ProviderTableRow(
            id="opencode-zen",
            label="OpenCode Zen",
            config_kind="endpoint",
            default_base_url="https://opencode.ai/inference/openai/v1",
            env_vars=("OPENCODE_API_KEY",),
            models_dev_keys=("opencode",),
        ),
        # Shares the documented Console inference protocols; Go allowance billing is reported by
        # the service. https://opencode.ai/v2/docs/console/api/inference/
        ProviderTableRow(
            id="opencode-go",
            label="OpenCode Go",
            config_kind="openai_compatible",
            default_base_url="https://opencode.ai/inference/openai/v1",
            env_vars=("OPENCODE_API_KEY",),
            models_dev_keys=("opencode-go",),
        ),
        # renamed from copilot (id only, host kept). upstream key env=GITHUB_TOKEN; pi
        # COPILOT_GITHUB_TOKEN; voidcode GITHUB_COPILOT_TOKEN kept as fallback. `voidcode auth
        # login github-copilot` runs pi's device flow and token exchange (stored refresh =
        # GitHub token, access = Copilot token, base URL derived from the token's proxy-ep) and
        # chat turns now carry the Copilot identity headers; the catalog still records upstream
        # truth (claude-* -> anthropic-messages, gpt-5*/grok-4.5/4.6/oswe*/mai-* -> openai-
        # responses) but dispatch stays on our implemented chat-completions wire and per-account
        # model filtering is not applied yet.
        ProviderTableRow(
            id="github-copilot",
            label="GitHub Copilot",
            config_kind="copilot",
            default_base_url="https://api.individual.githubcopilot.com",
            env_vars=("GITHUB_COPILOT_TOKEN",),
            models_dev_keys=("github-copilot",),
        ),
        ProviderTableRow(
            id="groq",
            label="Groq",
            config_kind="openai_compatible",
            default_base_url="https://api.groq.com/openai/v1",
            env_vars=("GROQ_API_KEY",),
            models_dev_keys=("groq",),
        ),
        # host api.together.ai kept (working today); pi declares api.together.xyz.
        ProviderTableRow(
            id="together",
            label="Together",
            config_kind="openai_compatible",
            default_base_url="https://api.together.ai/v1",
            env_vars=("TOGETHER_API_KEY",),
            models_dev_keys=("togetherai",),
        ),
        # pi does not reference this key in its descriptors, but upstream models.dev DOES carry
        # fireworks-ai (34 models) at .../inference/v1/.
        ProviderTableRow(
            id="fireworks",
            label="Fireworks",
            config_kind="openai_compatible",
            default_base_url="https://api.fireworks.ai/inference/v1",
            env_vars=("FIREWORKS_API_KEY",),
            models_dev_keys=("fireworks-ai",),
        ),
        ProviderTableRow(
            id="mistral",
            label="Mistral",
            config_kind="openai_compatible",
            default_base_url="https://api.mistral.ai/v1",
            env_vars=("MISTRAL_API_KEY",),
            models_dev_keys=("mistral",),
        ),
        # runtime-only (no models.dev key). pi wire=openrouter pseudo-wire; voidcode stays
        # openai-completions. `voidcode auth login openrouter` mints a permanent API key via
        # pi's PKCE flow.
        ProviderTableRow(
            id="openrouter",
            label="OpenRouter",
            config_kind="endpoint",
            default_base_url="https://openrouter.ai/api/v1",
            env_vars=("OPENROUTER_API_KEY",),
            models_dev_keys=(),
        ),
        # voidcode-only user-supplied OpenAI-compatible gateway; no pi counterpart.
        ProviderTableRow(
            id="endpoint",
            label="Endpoint",
            config_kind="endpoint",
            default_base_url="http://127.0.0.1:4000/v1",
            env_vars=("ENDPOINT_API_KEY", "ENDPOINT_BASE_URL"),
            models_dev_keys=(),
        ),
        # renamed from kimi-coding. KIMI_CODING_API_KEY is deliberately not shared with
        # moonshot: api.kimi.com/coding vs api.moonshot.ai. Device-code OAuth login via
        # `voidcode auth login kimi-code` stores a Bearer token for this Anthropic-wire row; pi
        # serves kimi-coding over openai-completions at api.kimi.com/coding/v1, a divergence
        # that stays unverified here.
        ProviderTableRow(
            id="kimi-code",
            label="Kimi For Coding",
            config_kind="anthropic",
            default_base_url="https://api.kimi.com/coding",
            env_vars=("KIMI_CODING_API_KEY",),
            models_dev_keys=(),
        ),
        # Probe: unauthenticated `GET
        # https://api.aiand.com/v1/models` -> 200 (JSON listing `data[11]`). Re-run it before
        # enabling anything that assumes this host. pi attests api=openai-completions (pi-
        # provider-table.md).
        ProviderTableRow(
            id="aiand",
            label="ai&",
            config_kind="openai_compatible",
            default_base_url="https://api.aiand.com/v1",
            env_vars=("AIAND_API_KEY",),
            models_dev_keys=("aiand",),
        ),
        # Probe: unauthenticated `GET https://token-plan.ap-
        # southeast-1.maas.aliyuncs.com/compatible-mode/v1/models` -> 401 (JSON error
        # `{"request_id": "8baeb3bb-7244-4a77-94f6-3aba67452fcc", "code`). Re-run it before
        # enabling anything that assumes this host. upstream api matches pi exactly; key
        # alibaba-token-plan (28 models).
        ProviderTableRow(
            id="alibaba-token-plan",
            label="Alibaba Token Plan",
            config_kind="openai_compatible",
            default_base_url="https://token-plan.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1",
            env_vars=("ALIBABA_TOKEN_PLAN_API_KEY",),
            models_dev_keys=("alibaba-token-plan",),
        ),
        # Probe: unauthenticated `GET
        # https://inference.baseten.co/v1/models` -> 401 (non-json body). Re-run it before
        # enabling anything that assumes this host. pi attests api=openai-completions (pi-
        # provider-table.md).
        ProviderTableRow(
            id="baseten",
            label="Baseten",
            config_kind="openai_compatible",
            default_base_url="https://inference.baseten.co/v1",
            env_vars=("BASETEN_API_KEY",),
            models_dev_keys=("baseten",),
        ),
        # Probe: unauthenticated `GET
        # https://api.cline.bot/api/v1/models` -> 200 (JSON listing `data[458]`). Re-run it
        # before enabling anything that assumes this host. pi attests api=openai-completions
        # (pi-provider-table.md).
        ProviderTableRow(
            id="cline-pass",
            label="ClinePass",
            config_kind="openai_compatible",
            default_base_url="https://api.cline.bot/api/v1",
            env_vars=("CLINE_API_KEY",),
            models_dev_keys=("cline-pass",),
        ),
        # Probe: unauthenticated `GET
        # https://api.inference.wandb.ai/v1/models` -> 403 (JSON error `{"error": {"code":
        # "unsupported_country_region_territory", "`). Re-run it before enabling anything that
        # assumes this host. upstream key wandb (29 models); upstream env WANDB_API_KEY kept as
        # the fallback after pi's COREWEAVE_API_KEY.
        ProviderTableRow(
            id="coreweave",
            label="CoreWeave",
            config_kind="openai_compatible",
            default_base_url="https://api.inference.wandb.ai/v1",
            env_vars=("COREWEAVE_API_KEY", "WANDB_API_KEY"),
            models_dev_keys=("wandb",),
        ),
        # Probe: unauthenticated `GET https://api.gmi-
        # serving.com/v1/models` -> 401 (JSON error `{"group": "api_key", "message": "API key is
        # required."}`). Re-run it before enabling anything that assumes this host. upstream key
        # gmicloud (15 models); upstream env GMICLOUD_API_KEY kept as the fallback.
        ProviderTableRow(
            id="gmi-cloud",
            label="GMI Cloud",
            config_kind="openai_compatible",
            default_base_url="https://api.gmi-serving.com/v1",
            env_vars=("GMI_API_KEY", "GMICLOUD_API_KEY"),
            models_dev_keys=("gmicloud",),
        ),
        # Probe: unauthenticated `GET
        # https://router.huggingface.co/v1/models` -> 200 (JSON listing `data[136]`). Re-run it
        # before enabling anything that assumes this host. upstream env HF_TOKEN kept as the
        # fallback after pi's HUGGINGFACE_HUB_TOKEN.
        ProviderTableRow(
            id="huggingface",
            label="Hugging Face",
            config_kind="openai_compatible",
            default_base_url="https://router.huggingface.co/v1",
            env_vars=("HUGGINGFACE_HUB_TOKEN", "HF_TOKEN"),
            models_dev_keys=("huggingface",),
        ),
        # Probe: unauthenticated `GET
        # https://api.kilo.ai/api/gateway/v1/models` -> 200 (JSON listing `data[394]`). Re-run
        # it before enabling anything that assumes this host. pi attests api=openai-completions
        # (pi-provider-table.md).
        ProviderTableRow(
            id="kilo",
            label="Kilo Gateway",
            config_kind="openai_compatible",
            default_base_url="https://api.kilo.ai/api/gateway",
            env_vars=("KILO_API_KEY",),
            models_dev_keys=("kilo",),
        ),
        # Probe: unauthenticated `GET
        # https://api.novita.ai/openai/v1/models` -> 200 (JSON listing `data[122]`). Re-run it
        # before enabling anything that assumes this host. pi attests .../openai/v1 (pi-
        # provider-table.md) while upstream spells the same host without the segment.
        ProviderTableRow(
            id="novita",
            label="NovitaAI",
            config_kind="openai_compatible",
            default_base_url="https://api.novita.ai/openai/v1",
            env_vars=("NOVITA_API_KEY",),
            models_dev_keys=("novita-ai",),
        ),
        # Probe: unauthenticated `GET
        # https://integrate.api.nvidia.com/v1/models` -> 200 (JSON listing `data[82]`). Re-run
        # it before enabling anything that assumes this host. pi attests api=openai-completions
        # (pi-provider-table.md).
        ProviderTableRow(
            id="nvidia",
            label="Nvidia",
            config_kind="openai_compatible",
            default_base_url="https://integrate.api.nvidia.com/v1",
            env_vars=("NVIDIA_API_KEY",),
            models_dev_keys=("nvidia",),
        ),
        # Probe: unauthenticated `GET
        # https://api.venice.ai/api/v1/models` -> 200 (JSON listing `data[123]`). Re-run it
        # before enabling anything that assumes this host. upstream carries no api, the host is
        # pi's (pi-provider-table.md).
        ProviderTableRow(
            id="venice",
            label="Venice AI",
            config_kind="openai_compatible",
            default_base_url="https://api.venice.ai/api/v1",
            env_vars=("VENICE_API_KEY",),
            models_dev_keys=("venice",),
        ),
        # Probe: unauthenticated `GET
        # https://pass.wafer.ai/v1/models` -> 200 (JSON listing `data[8]`). Re-run it before
        # enabling anything that assumes this host. upstream key wafer.ai (5 models); upstream
        # env WAFER_API_KEY kept as the fallback.
        ProviderTableRow(
            id="wafer-serverless",
            label="Wafer",
            config_kind="openai_compatible",
            default_base_url="https://pass.wafer.ai/v1",
            env_vars=("WAFER_SERVERLESS_API_KEY", "WAFER_API_KEY"),
            models_dev_keys=("wafer.ai",),
        ),
        # Probe: unauthenticated `GET
        # https://api.xiaomimimo.com/v1/models` -> 401 (JSON error `{"error": {"message":
        # "Invalid API Key", "param": "Please pr`). Re-run it before enabling anything that
        # assumes this host. pi attests api=openai-completions (pi-provider-table.md).
        ProviderTableRow(
            id="xiaomi",
            label="Xiaomi",
            config_kind="openai_compatible",
            default_base_url="https://api.xiaomimimo.com/v1",
            env_vars=("XIAOMI_API_KEY",),
            models_dev_keys=("xiaomi",),
        ),
        # Probe: unauthenticated `GET https://token-plan-
        # ams.xiaomimimo.com/v1/models` -> 401 (JSON error `{"error": {"message": "Invalid API
        # Key", "param": "Please pr`). Re-run it before enabling anything that assumes this
        # host. upstream env XIAOMI_API_KEY kept as the fallback.
        ProviderTableRow(
            id="xiaomi-token-plan-ams",
            label="Xiaomi Token Plan (Europe)",
            config_kind="openai_compatible",
            default_base_url="https://token-plan-ams.xiaomimimo.com/v1",
            env_vars=("XIAOMI_TOKEN_PLAN_AMS_API_KEY", "XIAOMI_API_KEY"),
            models_dev_keys=("xiaomi-token-plan-ams",),
        ),
        # Probe: unauthenticated `GET https://token-plan-
        # cn.xiaomimimo.com/v1/models` -> 401 (JSON error `{"error": {"message": "Invalid API
        # Key", "param": "Please pr`). Re-run it before enabling anything that assumes this
        # host. upstream env XIAOMI_API_KEY kept as the fallback.
        ProviderTableRow(
            id="xiaomi-token-plan-cn",
            label="Xiaomi Token Plan (China)",
            config_kind="openai_compatible",
            default_base_url="https://token-plan-cn.xiaomimimo.com/v1",
            env_vars=("XIAOMI_TOKEN_PLAN_CN_API_KEY", "XIAOMI_API_KEY"),
            models_dev_keys=("xiaomi-token-plan-cn",),
        ),
        # Probe: unauthenticated `GET https://token-plan-
        # sgp.xiaomimimo.com/v1/models` -> 401 (JSON error `{"error": {"message": "Invalid API
        # Key", "param": "Please pr`). Re-run it before enabling anything that assumes this
        # host. upstream env XIAOMI_API_KEY kept as the fallback.
        ProviderTableRow(
            id="xiaomi-token-plan-sgp",
            label="Xiaomi Token Plan (Singapore)",
            config_kind="openai_compatible",
            default_base_url="https://token-plan-sgp.xiaomimimo.com/v1",
            env_vars=("XIAOMI_TOKEN_PLAN_SGP_API_KEY", "XIAOMI_API_KEY"),
            models_dev_keys=("xiaomi-token-plan-sgp",),
        ),
        # Probe: unauthenticated `GET
        # https://zenmux.ai/api/v1/models` -> 200 (JSON listing `data[203]`). Re-run it before
        # enabling anything that assumes this host. This build only verified the chat-
        # completions listing, so dispatch stays on the row's own wire and the catalog's `api`
        # is recorded upstream truth we do not serve yet (same shape as github-copilot) until an
        # aggregator route or a Zen-style adapter is verified.
        ProviderTableRow(
            id="zenmux",
            label="ZenMux",
            config_kind="openai_compatible",
            default_base_url="https://zenmux.ai/api/v1",
            env_vars=("ZENMUX_API_KEY",),
            models_dev_keys=("zenmux",),
        ),
        # Probe: unauthenticated `GET
        # https://api.aimlapi.com/v1/models` -> 200 (JSON listing). Re-run it before enabling
        # anything that assumes this host. Upstream models.dev key aimlapi (149 models).
        ProviderTableRow(
            id="aimlapi",
            label="AI/ML API",
            config_kind="openai_compatible",
            default_base_url="https://api.aimlapi.com/v1",
            env_vars=("AIMLAPI_API_KEY",),
            models_dev_keys=("aimlapi",),
        ),
        # Probe: unauthenticated `GET https://coding-
        # intl.dashscope.aliyuncs.com/v1/models` -> 200 (JSON listing). Re-run it before
        # enabling anything that assumes this host. Upstream models.dev key alibaba-coding-plan
        # (6 models).
        ProviderTableRow(
            id="alibaba-coding-plan",
            label="Alibaba Coding Plan",
            config_kind="openai_compatible",
            default_base_url="https://coding-intl.dashscope.aliyuncs.com/v1",
            env_vars=("ALIBABA_CODING_PLAN_API_KEY",),
            models_dev_keys=("alibaba-coding-plan",),
        ),
        # Probe: unauthenticated `GET
        # https://api.cerebras.ai/v1/models` -> 403 (JSON `Not authenticated`). Re-run it before
        # enabling anything that assumes this host. Upstream models.dev key cerebras (2 models).
        ProviderTableRow(
            id="cerebras",
            label="Cerebras",
            config_kind="openai_compatible",
            default_base_url="https://api.cerebras.ai/v1",
            env_vars=("CEREBRAS_API_KEY",),
            models_dev_keys=("cerebras",),
        ),
        # Probe: unauthenticated `GET
        # https://llm.chutes.ai/v1/models` -> 200 (JSON listing). Re-run it before enabling
        # anything that assumes this host. Upstream models.dev key chutes (27 models).
        ProviderTableRow(
            id="chutes",
            label="Chutes",
            config_kind="openai_compatible",
            default_base_url="https://llm.chutes.ai/v1",
            env_vars=("CHUTES_API_KEY",),
            models_dev_keys=("chutes",),
        ),
        # Probe: unauthenticated `GET
        # https://api.commandcode.ai/provider/v1/models` -> 403 (Cloudflare challenge HTML). Re-
        # run it before enabling anything that assumes this host. Upstream models.dev key
        # commandcode (90 models).
        ProviderTableRow(
            id="commandcode",
            label="CommandCode",
            config_kind="openai_compatible",
            default_base_url="https://api.commandcode.ai/provider/v1",
            env_vars=("COMMAND_CODE_API_KEY", "COMMANDCODE_API_KEY", "CMD_API_KEY"),
            models_dev_keys=("commandcode",),
        ),
        # Probe: unauthenticated `GET
        # https://inference.coralbricks.ai/v1/models` -> 200 (JSON listing). Re-run it before
        # enabling anything that assumes this host. Upstream models.dev key coralbricks (4
        # models).
        ProviderTableRow(
            id="coralbricks",
            label="CoralBricks",
            config_kind="openai_compatible",
            default_base_url="https://inference.coralbricks.ai/v1",
            env_vars=("CORAL_API_KEY", "CORALBRICKS_API_KEY"),
            models_dev_keys=("coralbricks",),
        ),
        # Probe: unauthenticated `GET
        # https://api.deepinfra.com/v1/openai/models` -> 200 (JSON listing). Re-run it before
        # enabling anything that assumes this host. Upstream models.dev key deepinfra (81
        # models).
        ProviderTableRow(
            id="deepinfra",
            label="Deep Infra",
            config_kind="openai_compatible",
            default_base_url="https://api.deepinfra.com/v1/openai",
            env_vars=("DEEPINFRA_API_KEY",),
            models_dev_keys=("deepinfra",),
        ),
        # Probe: unauthenticated `GET
        # https://api.inceptionlabs.ai/v1/models` -> 200 (JSON listing). Re-run it before
        # enabling anything that assumes this host. Upstream models.dev key inception (4
        # models).
        ProviderTableRow(
            id="inception",
            label="Inception",
            config_kind="openai_compatible",
            default_base_url="https://api.inceptionlabs.ai/v1",
            env_vars=("INCEPTION_API_KEY",),
            models_dev_keys=("inception",),
        ),
        # Probe: unauthenticated `GET
        # https://router.inference.ai.exchange/v1/models` -> 200 (JSON listing). Re-run it
        # before enabling anything that assumes this host. Upstream models.dev key liquid (8
        # models).
        ProviderTableRow(
            id="liquid",
            label="Architect Inference",
            config_kind="openai_compatible",
            default_base_url="https://router.inference.ai.exchange/v1",
            env_vars=("LIQUID_API_KEY",),
            models_dev_keys=("liquid",),
        ),
        # Probe: unauthenticated `GET
        # https://api.meta.ai/v1/models` -> 401 (JSON `invalid_api_key`). Re-run it before
        # enabling anything that assumes this host. Upstream models.dev key meta (8 models).
        ProviderTableRow(
            id="meta",
            label="Meta",
            config_kind="openai_compatible",
            default_base_url="https://api.meta.ai/v1",
            env_vars=("MODEL_API_KEY", "META_API_KEY", "META_MODEL_API_KEY"),
            models_dev_keys=("meta",),
        ),
        # Probe: unauthenticated `GET https://inference.us-
        # west.modal.direct/v1/models` -> 401 (JSON `invalid proxy auth credentials`; dedicated
        # endpoints override base_url). Re-run it before enabling anything that assumes this
        # host. Upstream models.dev key modal (10 models).
        ProviderTableRow(
            id="modal",
            label="Modal",
            config_kind="openai_compatible",
            default_base_url="https://inference.us-west.modal.direct/v1",
            env_vars=("MODAL_PROXY_TOKEN",),
            models_dev_keys=("modal",),
        ),
        # Probe: unauthenticated `GET
        # https://api.modular.com/v1/models` -> 401 (Client authentication failed). Re-run it
        # before enabling anything that assumes this host. Upstream models.dev key modular (8
        # models).
        ProviderTableRow(
            id="modular",
            label="Modular",
            config_kind="openai_compatible",
            default_base_url="https://api.modular.com/v1",
            env_vars=("MODULAR_API_KEY",),
            models_dev_keys=("modular",),
        ),
        # Probe: unauthenticated `GET
        # https://ollama.com/v1/models` -> 200 (JSON listing). Re-run it before enabling
        # anything that assumes this host. Upstream models.dev key ollama-cloud (30 models).
        ProviderTableRow(
            id="ollama-cloud",
            label="Ollama Cloud",
            config_kind="openai_compatible",
            default_base_url="https://ollama.com/v1",
            env_vars=("OLLAMA_CLOUD_API_KEY", "OLLAMA_API_KEY"),
            models_dev_keys=("ollama-cloud",),
        ),
        # Probe: unauthenticated `GET
        # https://api.refuseless.com/v1/models` -> 403 (HTML challenge page). Re-run it before
        # enabling anything that assumes this host. Upstream models.dev key refuseless (5
        # models).
        ProviderTableRow(
            id="refuseless",
            label="Refuseless",
            config_kind="openai_compatible",
            default_base_url="https://api.refuseless.com/v1",
            env_vars=("REFUSELESS_API_KEY",),
            models_dev_keys=("refuseless",),
        ),
        # Probe: unauthenticated `GET
        # https://api.sakana.ai/v1/models` -> 401 (JSON `Missing API key`). Re-run it before
        # enabling anything that assumes this host. Upstream models.dev key sakana (4 models).
        ProviderTableRow(
            id="sakana",
            label="Sakana AI",
            config_kind="openai_compatible",
            default_base_url="https://api.sakana.ai/v1",
            env_vars=("SAKANA_API_KEY", "FUGU_API_KEY"),
            models_dev_keys=("sakana",),
        ),
        # Probe: unauthenticated `GET
        # https://api.sambanova.ai/v1/models` -> 200 (JSON listing). Re-run it before enabling
        # anything that assumes this host. Upstream models.dev key sambanova (4 models).
        ProviderTableRow(
            id="sambanova",
            label="SambaNova",
            config_kind="openai_compatible",
            default_base_url="https://api.sambanova.ai/v1",
            env_vars=("SAMBANOVA_API_KEY",),
            models_dev_keys=("sambanova",),
        ),
        # Probe: unauthenticated `GET
        # https://api.scaleway.ai/v1/models` -> 401 (JSON missing Authorization header). Re-run
        # it before enabling anything that assumes this host. Upstream models.dev key scaleway
        # (17 models).
        ProviderTableRow(
            id="scaleway",
            label="Scaleway",
            config_kind="openai_compatible",
            default_base_url="https://api.scaleway.ai/v1",
            env_vars=("SCW_SECRET_KEY", "SCW_API_KEY", "SCALEWAY_API_KEY"),
            models_dev_keys=("scaleway",),
        ),
        # Probe: unauthenticated `GET
        # https://api.siliconflow.com/v1/models` -> 401 (JSON token invalid (code 30014)). Re-
        # run it before enabling anything that assumes this host. Upstream models.dev key
        # siliconflow (57 models).
        ProviderTableRow(
            id="siliconflow",
            label="SiliconFlow",
            config_kind="openai_compatible",
            default_base_url="https://api.siliconflow.com/v1",
            env_vars=("SILICONFLOW_API_KEY",),
            models_dev_keys=("siliconflow",),
        ),
        # Probe: unauthenticated `GET
        # https://api.siliconflow.cn/v1/models` -> 401 (JSON token invalid (code 30014)). Re-run
        # it before enabling anything that assumes this host. Upstream models.dev key
        # siliconflow-cn (39 models).
        ProviderTableRow(
            id="siliconflow-cn",
            label="SiliconFlow (China)",
            config_kind="openai_compatible",
            default_base_url="https://api.siliconflow.cn/v1",
            env_vars=("SILICONFLOW_CN_API_KEY",),
            models_dev_keys=("siliconflow-cn",),
        ),
        # Probe: unauthenticated `GET
        # https://api.stepfun.com/v1/models` -> 401 (JSON `Incorrect API key provided`). Re-run
        # it before enabling anything that assumes this host. Upstream models.dev key stepfun
        # (10 models).
        ProviderTableRow(
            id="stepfun",
            label="StepFun (China)",
            config_kind="openai_compatible",
            default_base_url="https://api.stepfun.com/v1",
            env_vars=("STEPFUN_API_KEY",),
            models_dev_keys=("stepfun",),
        ),
        # Probe: unauthenticated `GET
        # https://api.synthetic.new/openai/v1/models` -> 200 (JSON listing). Re-run it before
        # enabling anything that assumes this host. Upstream models.dev key synthetic (7
        # models).
        ProviderTableRow(
            id="synthetic",
            label="Synthetic",
            config_kind="openai_compatible",
            default_base_url="https://api.synthetic.new/openai/v1",
            env_vars=("SYNTHETIC_API_KEY",),
            models_dev_keys=("synthetic",),
        ),
        # Probe: unauthenticated `GET
        # https://inference.verda.com/v1/models` -> 401 (JSON `invalid_api_key`). Re-run it
        # before enabling anything that assumes this host. Upstream models.dev key verda (3
        # models).
        ProviderTableRow(
            id="verda",
            label="Verda",
            config_kind="openai_compatible",
            default_base_url="https://inference.verda.com/v1",
            env_vars=("VERDA_INFERENCE_API_KEY",),
            models_dev_keys=("verda",),
        ),
        # Probe: unauthenticated `GET https://ai-
        # gateway.vercel.sh/v1/models` -> 200 (JSON listing at /v1/models (root /models is 404);
        # pi declares the root base and adds /v1 itself). Re-run it before enabling anything
        # that assumes this host. Upstream models.dev key vercel (425 models).
        ProviderTableRow(
            id="vercel-ai-gateway",
            label="Vercel AI Gateway",
            config_kind="openai_compatible",
            default_base_url="https://ai-gateway.vercel.sh/v1",
            env_vars=("AI_GATEWAY_API_KEY", "VERCEL_AI_GATEWAY_API_KEY"),
            models_dev_keys=("vercel",),
        ),
        # Probe: unauthenticated GET /api/v2/models -> 401 JSON unauthorized
        # (api.arkanecloud.com itself failed TLS). omp discovery base; runtime-only (no
        # models.dev key).
        ProviderTableRow(
            id="arkanecloud",
            label="ArkaneCloud",
            config_kind="openai_compatible",
            default_base_url="https://console.arkanecloud.com/api/v2",
            env_vars=("ARKANECLOUD_API_KEY",),
            models_dev_keys=(),
        ),
        # Probe: unauthenticated GET /v1/models -> 200 JSON listing (allow-
        # unauthenticated gateway). Runtime-only: omp deliberately keeps it out of generated
        # catalogs.
        ProviderTableRow(
            id="charm-hyper",
            label="Charm Hyper",
            config_kind="openai_compatible",
            default_base_url="https://hyper.charm.land/v1",
            env_vars=("CHARM_HYPER_API_KEY", "HYPER_API_KEY"),
            models_dev_keys=(),
        ),
        # Probe: unauthenticated GET /models -> 401 API-key-required JSON on the
        # fireworks host. Dedicated fpk_ keys never authorize /models (omp seed is
        # authoritative). Runtime-only.
        ProviderTableRow(
            id="firepass",
            label="FirePass",
            config_kind="openai_compatible",
            default_base_url="https://api.fireworks.ai/inference/v1",
            env_vars=("FIREPASS_API_KEY",),
            models_dev_keys=(),
        ),
        # Probe inconclusive (TLS EOF on unauthenticated /v1/models); omp seed
        # base-url. Runtime-only.
        ProviderTableRow(
            id="helmcode",
            label="Helmcode",
            config_kind="openai_compatible",
            default_base_url="https://api.helmcode.com/v1",
            env_vars=("HELMCODE_API_KEY",),
            models_dev_keys=(),
        ),
        # Addition; omp seed base on the anthropic wire (probe inconclusive, TLS EOF).
        # Separate coding-plan credential from the minimax PAYG row. Runtime-only.
        ProviderTableRow(
            id="minimax-code",
            label="MiniMax Code",
            config_kind="anthropic",
            default_base_url="https://api.minimax.io/anthropic",
            env_vars=("MINIMAX_CODE_API_KEY",),
            models_dev_keys=(),
        ),
        # Probe: unauthenticated GET /anthropic/v1/models -> 401
        # authentication_error JSON. Separate coding-plan credential from minimax-cn. Runtime-
        # only.
        ProviderTableRow(
            id="minimax-code-cn",
            label="MiniMax Code CN",
            config_kind="anthropic",
            default_base_url="https://api.minimaxi.com/anthropic",
            env_vars=("MINIMAX_CODE_CN_API_KEY",),
            models_dev_keys=(),
        ),
        # Probe: unauthenticated GET /models -> 401 incorrect-api-key JSON.
        # models.dev key moonshotai-cn (6 models). Sibling of moonshot (global).
        ProviderTableRow(
            id="moonshotai-cn",
            label="Moonshot AI (China)",
            config_kind="openai_compatible",
            default_base_url="https://api.moonshot.cn/v1",
            env_vars=("MOONSHOT_API_KEY",),
            models_dev_keys=("moonshotai-cn",),
        ),
        # Probe: unauthenticated GET /models -> 200 JSON listing at omp's default
        # base. Runtime-only.
        ProviderTableRow(
            id="nanogpt",
            label="NanoGPT",
            config_kind="openai_compatible",
            default_base_url="https://nano-gpt.com/api/v1",
            env_vars=("NANO_GPT_API_KEY",),
            models_dev_keys=(),
        ),
        # Probe inconclusive (TLS EOF); omp OTARI_US_BASE_URL. Workspace-scoped
        # gateway: roster is per-key, runtime discovery only.
        ProviderTableRow(
            id="otari",
            label="Otari",
            config_kind="openai_compatible",
            default_base_url="https://api.otari.ai/api/v1",
            env_vars=("OTARI_API_KEY",),
            models_dev_keys=(),
        ),
        # Probe: unauthenticated GET /models -> 429 OverRateLimit JSON (endpoint
        # exists, rate-limited unauthenticated). Runtime-only.
        ProviderTableRow(
            id="qianfan",
            label="Qianfan",
            config_kind="openai_compatible",
            default_base_url="https://qianfan.baidubce.com/v2",
            env_vars=("QIANFAN_API_KEY",),
            models_dev_keys=(),
        ),
        # Probe inconclusive (TLS EOF); omp openai-completions descriptor base.
        # Portal host deliberately distinct from the qwen dashscope row. omp's Qwen OAuth login
        # is not ported; env token only.
        ProviderTableRow(
            id="qwen-portal",
            label="Qwen Portal",
            config_kind="openai_compatible",
            default_base_url="https://portal.qwen.ai/v1",
            env_vars=("QWEN_OAUTH_TOKEN", "QWEN_PORTAL_API_KEY"),
            models_dev_keys=(),
        ),
        # Probe: unauthenticated GET /v1/models -> 401 Invalid API key JSON. Pay-
        # as-you-go gateway; runtime discovery only (per-key roster).
        ProviderTableRow(
            id="singularityapi-dev",
            label="SingularityAPI",
            config_kind="openai_compatible",
            default_base_url="https://api.singularityapi.dev/v1",
            env_vars=("SINGULARITYAPI_DEV_API_KEY",),
            models_dev_keys=(),
        ),
        # Probe: unauthenticated GET /v1/models -> 401 no-api-key JSON. Reserved-
        # lane gateway; a valid key without a slot answers 403 at inference.
        ProviderTableRow(
            id="singularityapi-tech",
            label="SingularityAPI Tech",
            config_kind="openai_compatible",
            default_base_url="https://api.singularityapi.tech/v1",
            env_vars=("SINGULARITYAPI_TECH_API_KEY",),
            models_dev_keys=(),
        ),
        # Addition; omp anthropic-messages descriptor at the root base (/anthropic/v1/models
        # is 404 upstream; /v1/models probe inconclusive). Runtime-only.
        ProviderTableRow(
            id="umans",
            label="Umans AI",
            config_kind="anthropic",
            default_base_url="https://api.code.umans.ai",
            env_vars=("UMANS_AI_CODING_PLAN_API_KEY",),
            models_dev_keys=(),
        ),
        # Probe: unauthenticated GET /v1/models -> 403 Cloudflare HTML. omp seed
        # documentation is the base source. Runtime-only.
        ProviderTableRow(
            id="yolo-auto",
            label="Yolo-Auto",
            config_kind="openai_compatible",
            default_base_url="https://yolo-auto.com/v1",
            env_vars=("YOLO_AUTO_API_KEY",),
            models_dev_keys=(),
        ),
        # Probe inconclusive (TLS EOF); models.dev zai-coding-plan api matches
        # this path exactly (8 models).
        ProviderTableRow(
            id="zai-coding-cn",
            label="Z.AI Coding Plan (CN)",
            config_kind="openai_compatible",
            default_base_url="https://api.z.ai/api/coding/paas/v4",
            env_vars=("ZAI_CODING_CN_API_KEY",),
            models_dev_keys=("zai-coding-plan",),
        ),
        # Addition; coding-plan path variant of the zhipuai host (general PAYG row stays
        # zhipuai). Probe inconclusive (TLS EOF); omp seed base. Runtime-only.
        ProviderTableRow(
            id="zhipu-coding-plan",
            label="Zhipu Coding Plan",
            config_kind="openai_compatible",
            default_base_url="https://open.bigmodel.cn/api/coding/paas/v4",
            env_vars=("ZHIPU_API_KEY",),
            models_dev_keys=(),
        ),
        # OMP/pi addition; root GET /v1/models -> 404 HTML expected (vertex lists live under a
        # project path). Shares the google provider shape: configure project/region explicitly,
        # never ambient ADC after admission.
        ProviderTableRow(
            id="google-vertex",
            label="Google Vertex AI",
            config_kind="google",
            default_base_url="https://aiplatform.googleapis.com",
            env_vars=("GOOGLE_CLOUD_API_KEY",),
            models_dev_keys=("google-vertex",),
        ),
        # Local addition; omp default http://127.0.0.1:11434 (its wire adds /v1; the SDK
        # base carries /v1 here). Keyless by default; configure [providers.ollama] and discover
        # via live /models. Not probed (no local engine running).
        ProviderTableRow(
            id="ollama",
            label="Ollama",
            config_kind="openai_compatible",
            default_base_url="http://127.0.0.1:11434/v1",
            env_vars=("OLLAMA_API_KEY",),
            models_dev_keys=(),
        ),
        # Local addition; keyless by default. Configure [providers.lm-studio] and discover
        # via live /models. Not probed (no local engine running).
        ProviderTableRow(
            id="lm-studio",
            label="LM Studio",
            config_kind="openai_compatible",
            default_base_url="http://127.0.0.1:1234/v1",
            env_vars=("LM_STUDIO_API_KEY",),
            models_dev_keys=(),
        ),
        # Local addition; omp default http://127.0.0.1:8080 (+/v1 here for the SDK). Keyless
        # unless the server requires auth. Not probed (no local engine running).
        ProviderTableRow(
            id="llama.cpp",
            label="llama.cpp",
            config_kind="openai_compatible",
            default_base_url="http://127.0.0.1:8080/v1",
            env_vars=("LLAMA_CPP_API_KEY",),
            models_dev_keys=(),
        ),
        # Local addition; omp default http://127.0.0.1:8000/v1. Keyless when the server is
        # unauthenticated. Not probed (no local engine running).
        ProviderTableRow(
            id="vllm",
            label="vLLM",
            config_kind="openai_compatible",
            default_base_url="http://127.0.0.1:8000/v1",
            env_vars=("VLLM_API_KEY",),
            models_dev_keys=(),
        ),
        # Local-gateway addition; omp default http://localhost:4000/v1 (LITELLM_BASE_URL
        # overrides). A self-hosted proxy deployment, like the custom endpoint row with a named
        # default. Not probed (no local proxy running).
        ProviderTableRow(
            id="litellm",
            label="LiteLLM",
            config_kind="endpoint",
            default_base_url="http://localhost:4000/v1",
            env_vars=("LITELLM_API_KEY",),
            models_dev_keys=(),
        ),
        # Local-gateway addition; omp default http://localhost:8080/v1 (BIFROST_BASE_URL
        # overrides). A self-hosted gateway deployment. Not probed (no local gateway running).
        ProviderTableRow(
            id="bifrost",
            label="Bifrost",
            config_kind="endpoint",
            default_base_url="http://localhost:8080/v1",
            env_vars=("BIFROST_API_KEY",),
            models_dev_keys=(),
        ),
        # Probe: unauthenticated GET /v1/models -> 401 missing_api_key JSON.
        # Responses-only gateway (omp seed api=openai-responses): dispatch pins api=responses
        # for this row; the bundled fallback models are not catalogued here, discovery is
        # runtime-only.
        ProviderTableRow(
            id="abliteration",
            label="Abliteration",
            config_kind="endpoint",
            default_base_url="https://api.abliteration.ai/v1",
            env_vars=("ABLITERATION_API_KEY", "ABLIT_KEY"),
            models_dev_keys=(),
        ),
    )
)

PROVIDER_TABLE_BY_ID: Final[Mapping[str, ProviderTableRow]] = {row.id: row for row in PROVIDER_TABLE}


def require_provider_id(provider_id: str, *, source: str) -> str:
    """``provider_id`` when the table declares it, else a loud import-time failure.

    The thinking rules address
    providers by id; a typo there would otherwise become a table nothing ever
    consults, so the citation is checked against the one provider table instead.
    """
    if provider_id not in PROVIDER_TABLE_BY_ID:
        raise ValueError(f"{source} names an unknown provider {provider_id!r} (not in the provider table)")
    return provider_id


__all__ = [
    "PROVIDER_TABLE",
    "PROVIDER_TABLE_BY_ID",
    "ProviderConfigKind",
    "ProviderTableRow",
    "ProviderWire",
    "is_provider_wire",
    "require_provider_id",
]
