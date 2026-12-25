"""Product configuration schema, voidcode.toml parser, and provider resolution."""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from ._config_toml import dumps_toml as dumps_toml
from ._config_toml import surgical_section_update as _surgical_section_update
from .capabilities.model_roles import VALID_MODEL_ROLES, ModelRoleName
from .capabilities.providers.native.credentials import ApiKeyCredential, Credential, OAuthCredential
from .capabilities.providers.registry import PROVIDER_TABLE, PROVIDER_TABLE_BY_ID
from .sdk.commands import normalize_default_shortcut
from .sdk.json_values import own_json_object
from .sdk.provider import ProviderReasoningEffort
from .sdk.ui import ColorRef, HighlightGroup, StyleColor, ThemeBackground

CONFIG_FILE_NAME = "voidcode.toml"
CONFIG_SCHEMA_VERSION = 1
_MAX_CONFIG_BYTES: Final = 256 * 1024


ReasoningEffort = ProviderReasoningEffort

type ModelRole = ModelRoleName


def _validate_provider_model_target(value: str | None, *, field_name: str) -> str | None:
    if value is None:
        return None
    if value != value.strip() or not value:
        raise ValueError(f"{field_name} must be a non-empty '<provider>/<model>' string without surrounding whitespace")
    provider, sep, model_name = value.partition("/")
    if not sep or not provider.strip() or not model_name.strip() or provider != provider.strip() or model_name != model_name.strip():
        raise ValueError(f"{field_name} must use '<provider>/<model>' format")
    return value


class ModelRolesConfig(BaseModel):
    """Optional task-role model routing overrides."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    smol: str | None = None
    slow: str | None = None
    plan: str | None = None
    compaction: str | None = None
    judge: str | None = None

    @field_validator("smol", "slow", "plan", "compaction", "judge")
    @classmethod
    def _validate_role_target(cls, v: str | None) -> str | None:
        return _validate_provider_model_target(v, field_name="model.roles target")

    def as_mapping(self) -> dict[ModelRole, str]:
        out: dict[ModelRole, str] = {}
        for role in VALID_MODEL_ROLES:
            val = getattr(self, role)
            if val is not None:
                out[role] = val
        return out


class ModelConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    model: str | None = None
    reasoning_effort: ReasoningEffort | None = None
    roles: ModelRolesConfig = Field(default_factory=ModelRolesConfig)

    @field_validator("model")
    @classmethod
    def _validate_model(cls, v: str | None) -> str | None:
        return _validate_provider_model_target(v, field_name="model.model")

    @field_validator("reasoning_effort")
    @classmethod
    def _validate_reasoning_effort(cls, v: ReasoningEffort | None) -> ReasoningEffort | None:
        if isinstance(v, int) and v < 0:
            raise ValueError("reasoning_effort budget must be >= 0")
        return v


class BannerConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    text: str | None = None
    colors: Annotated[tuple[StyleColor, ...], Field(min_length=1)] = (
        "#9d7cfe",
        "#9388fe",
        "#8997fb",
        "#7da7f7",
        "#75b9f6",
        "#76ccf5",
        "#7dcfff",
    )

    @field_validator("colors", mode="before")
    @classmethod
    def _freeze_colors(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value


TuiStyleName = Literal["classic", "boxed", "minimal", "zen", "rail", "dense"]
TuiBorderName = Literal["lines", "box", "borderless", "rail", "rule", "band", "pi", "field"]
TuiSurfacesMode = Literal["transparent", "outputs", "tinted"]
#: Theme-name pattern shared by voidcode.toml themes and theme files.
THEME_NAME_PATTERN: Final = r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$"

_THEME_NAME_FIELD = Annotated[str, Field(min_length=1, max_length=64, pattern=THEME_NAME_PATTERN)]
_PALETTE_KEY_FIELD = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")]
_SEGMENT_NAME_FIELD = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,63}$")]
NON_REMAPPABLE_EDITOR_KEYS: Final[frozenset[str]] = frozenset(
    {
        "enter",
        "tab",
        "shift+tab",
        "escape",
        "esc",
        "ctrl+c",
        "ctrl+d",
        "ctrl+s",
        "ctrl+j",
        "ctrl+enter",
        "shift+enter",
        "alt+enter",
        "ctrl+a",
        "ctrl+e",
        "ctrl+u",
        "ctrl+k",
        "ctrl+w",
        "ctrl+-",
        "ctrl+_",
        "ctrl+y",
        "alt+left",
        "alt+right",
        "alt+b",
        "alt+f",
        "ctrl+left",
        "ctrl+right",
        "alt+backspace",
        "ctrl+backspace",
        "alt+delete",
        "alt+d",
        "alt+e",
        "shift+alt+e",
        "alt+c",
        "shift+alt+c",
        "alt+x",
        "shift+alt+x",
    }
)
_NON_REMAPPABLE_EDITOR_KEYS = NON_REMAPPABLE_EDITOR_KEYS


class HighlightRuleConfig(BaseModel):
    """One Neovim-style highlight group override or link."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    fg: ColorRef | None = None
    bg: ColorRef | None = None
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    dim: bool | None = None
    strike: bool | None = None
    reverse: bool | None = None
    link: HighlightGroup | None = None

    @model_validator(mode="after")
    def _validate_link_exclusivity(self) -> HighlightRuleConfig:
        if self.link is not None and any(
            getattr(self, attr) is not None for attr in ("fg", "bg", "bold", "italic", "underline", "dim", "strike", "reverse")
        ):
            raise ValueError("highlight 'link' cannot be combined with fg, bg, or style attributes")
        return self


class CustomThemeConfig(BaseModel):
    """User-defined named theme inside ``voidcode.toml``."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    background: ThemeBackground = "dark"
    base: _THEME_NAME_FIELD | None = None
    palette: Mapping[_PALETTE_KEY_FIELD, StyleColor] = Field(default_factory=dict)
    highlights: Mapping[HighlightGroup, HighlightRuleConfig] = Field(default_factory=dict)


class StatuslineConfig(BaseModel):
    """Lualine-style declarative statusline configuration."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    segments: tuple[_SEGMENT_NAME_FIELD, ...] | None = None
    separator: Annotated[str, Field(min_length=1, max_length=12)] | None = None

    @field_validator("segments", mode="before")
    @classmethod
    def _freeze_segments(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value


class TuiConfig(BaseModel):
    """Local TUI chrome & theme prefs: display-only, never admitted, never snapshotted."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    theme: _THEME_NAME_FIELD = "native"
    style: TuiStyleName = "classic"
    border: TuiBorderName = "rail"
    footer: Literal["full", "compact", "off"] = "full"
    surfaces: TuiSurfacesMode = "transparent"
    show_session: bool = False
    banner: BannerConfig | None = Field(default_factory=BannerConfig)
    statusline: StatuslineConfig = Field(default_factory=StatuslineConfig)
    palette: Mapping[_PALETTE_KEY_FIELD, StyleColor] = Field(default_factory=dict)
    highlights: Mapping[HighlightGroup, HighlightRuleConfig] = Field(default_factory=dict)
    themes: Mapping[_THEME_NAME_FIELD, CustomThemeConfig] = Field(default_factory=dict)
    keys: Mapping[str, str | Literal[False]] = Field(default_factory=dict)

    @field_validator("banner", mode="before")
    @classmethod
    def _validate_banner(cls, value: object) -> object:
        if value is False:
            return None
        if value is True:
            raise ValueError("tui.banner cannot be true; omit it or configure [tui.banner]")
        return value

    @field_validator("keys")
    @classmethod
    def _validate_keys(cls, value: Mapping[str, str | Literal[False]]) -> dict[str, str | Literal[False]]:
        normalized: dict[str, str | Literal[False]] = {}
        for raw_chord, target in value.items():
            chord = normalize_default_shortcut(raw_chord)
            if chord in _NON_REMAPPABLE_EDITOR_KEYS:
                raise ValueError(f"shortcut '{raw_chord}' is reserved for core editor navigation")
            if chord in normalized:
                raise ValueError(f"duplicate normalized shortcut in tui.keys: '{chord}'")
            if target is not False:
                if not isinstance(target, str) or not target.strip() or any(ch.isspace() for ch in target.strip()):
                    raise ValueError(f"tui.keys target for '{chord}' must be a non-empty action/command id or false")
                normalized[chord] = target.strip()
            else:
                normalized[chord] = False
        return normalized


class PolicyConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    approval_mode: Literal["ask", "write", "yolo"] = "ask"
    read_only: bool = False
    max_root_children: int = Field(default=4, ge=1, le=64)


def _is_absolute_sandbox_root(root: str) -> bool:
    """Validate POSIX ``/abs`` or Windows drive ``C:\\abs`` paths without relative/UNC quirks."""
    if not root or "\0" in root or root.startswith("//") or root.startswith("\\\\"):
        return False
    if PurePosixPath(root).is_absolute():
        return True
    win = PureWindowsPath(root)
    return len(win.drive) == 2 and win.drive[0].isascii() and win.drive[0].isalpha() and win.drive[1] == ":" and win.root in ("\\", "/")


class SandboxConfig(BaseModel):
    """Optional transparent exec backend: absent section means unconfined, today's behavior."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    mode: Literal["workspace-write", "read-only", "danger-full-access"] = "workspace-write"
    network: bool | None = None
    writable_roots: tuple[str, ...] = ()

    @field_validator("writable_roots", mode="before")
    @classmethod
    def _validate_roots(cls, v: object) -> tuple[str, ...]:
        if not isinstance(v, (list, tuple)):
            raise ValueError("sandbox writable_roots must be a list of absolute paths")
        for root in v:
            if not isinstance(root, str) or not root or "\0" in root or not _is_absolute_sandbox_root(root):
                raise ValueError(f"sandbox writable_roots must be absolute paths: {root!r}")
        return tuple(v)

    @model_validator(mode="after")
    def _validate_mode(self) -> SandboxConfig:
        if self.mode == "danger-full-access" and self.network is False:
            raise ValueError("sandbox danger-full-access with network=false is contradictory")
        if self.mode == "read-only" and self.writable_roots:
            raise ValueError("sandbox writable_roots must be empty under read-only")
        if self.mode == "danger-full-access" and self.writable_roots:
            raise ValueError("sandbox danger-full-access takes no confinement options")
        return self

    @property
    def effective_network(self) -> bool:
        if self.network is not None:
            return self.network
        return self.mode == "danger-full-access"


class ProviderEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, arbitrary_types_allowed=True, hide_input_in_errors=True)

    api_key: str | None = Field(default=None, min_length=1, repr=False)
    base_url: str | None = Field(default=None, min_length=1)
    extra: Mapping[str, object] = Field(default_factory=dict, repr=False)

    @model_validator(mode="before")
    @classmethod
    def _extract_vendor_fields(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        raw = dict(data)
        if "extra" in raw:
            raise ValueError("nested 'extra' in provider entry is forbidden; configure provider fields flat")
        has_key = "api_key" in raw
        has_url = "base_url" in raw
        api_key = raw.pop("api_key", None)
        base_url = raw.pop("base_url", None)
        for k in raw:
            if not isinstance(k, str) or not k:
                raise ValueError("provider field names must be non-empty strings")
        result: dict[str, object] = {"extra": raw}
        if has_key:
            result["api_key"] = None if api_key is False else api_key
        if has_url:
            result["base_url"] = base_url
        return result

    @field_validator("extra", mode="after")
    @classmethod
    def _freeze_extra(cls, v: object) -> Mapping[str, object]:
        if not isinstance(v, Mapping):
            raise ValueError("provider extra fields must be an object")
        return own_json_object(v)


class PluginEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, arbitrary_types_allowed=True, hide_input_in_errors=True)

    enabled: bool = True
    config: Mapping[str, object] = Field(default_factory=dict)
    path: str | None = None

    @field_validator("path")
    @classmethod
    def _validate_path(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("plugin entry path must be a non-empty string")
        return v

    @field_validator("config", mode="after")
    @classmethod
    def _freeze_config(cls, v: object) -> Mapping[str, object]:
        if not isinstance(v, Mapping):
            raise ValueError("plugin entry config must be an object")
        return own_json_object(v)


#: The one plugin/provider id pattern, shared by config validation and discovery.
PLUGIN_ID_PATTERN: Final = re.compile(r"^[a-z][a-z0-9_-]*$")


class Config(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, hide_input_in_errors=True)

    schema_version: Literal[1] = 1
    model: ModelConfig = Field(default_factory=ModelConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    sandbox: SandboxConfig | None = None
    providers: Mapping[
        Annotated[str, Field(pattern=PLUGIN_ID_PATTERN.pattern)],
        ProviderEntry,
    ] = Field(default_factory=dict)
    plugins: Mapping[
        Annotated[str, Field(pattern=PLUGIN_ID_PATTERN.pattern)],
        PluginEntry,
    ] = Field(default_factory=dict)
    tui: TuiConfig = Field(default_factory=TuiConfig)

    @field_validator("schema_version", mode="before")
    @classmethod
    def _validate_schema_version(cls, v: object) -> int:
        if type(v) is not int or v != CONFIG_SCHEMA_VERSION:
            raise ValueError(f"config schema_version must be {CONFIG_SCHEMA_VERSION}")
        return v


def _format_validation_error(err: ValidationError) -> str:
    """Format Pydantic validation errors cleanly without URLs, types, or raw dumps."""
    parts: list[str] = []
    for error in err.errors(include_url=False, include_context=False, include_input=False):
        raw_loc = error.get("loc", ())
        loc = ""
        for item in raw_loc:
            loc += f"[{item}]" if type(item) is int else f".{item}" if loc else str(item)
        if error.get("type") == "extra_forbidden":
            parts.append(f"unsupported field: {loc}" if loc else "unsupported field")
            continue
        msg = str(error.get("msg", "invalid value"))
        if msg.startswith("Value error, "):
            msg = msg.removeprefix("Value error, ")
        if loc and not (msg.startswith(f"{loc} ") or msg.startswith(f"{loc}:")):
            parts.append(f"{loc}: {msg}")
        else:
            parts.append(msg)
    return "; ".join(parts) if parts else "invalid configuration"


def parse_config(payload: object) -> Config:
    """Validate an untrusted ``voidcode.toml`` payload."""
    if not isinstance(payload, dict):
        raise ValueError("config must be a TOML table")
    try:
        return Config.model_validate(payload)
    except ValidationError as err:
        raise ValueError(_format_validation_error(err)) from err


def _stored_oauth_resolution(
    name: str,
    credential: OAuthCredential,
    entry: ProviderEntry | None,
) -> tuple[str | None, dict[str, object], str | None]:
    """Map a stored OAuth credential into the resolved provider entry.

    Returns ``(key, extra_updates, base_url_override)``. Providers whose
    native shape nests the credential (Google, GitHub Copilot) keep the
    nested ``auth`` form; flat-key providers take the access token as their
    key, with the vendor's bearer/routing requirements pinned only when the
    file does not already say otherwise. Anything else fails visibly rather
    than silently falling back to an environment key.
    """
    explicit_base_url = None if entry is None else entry.base_url
    entry_extra: Mapping[str, object] = {} if entry is None else entry.extra
    row = PROVIDER_TABLE_BY_ID.get(name)
    if row is not None and row.config_kind == "google":
        return None, {"auth": {"method": "oauth", "access_token": credential.access}}, None
    if row is not None and row.config_kind == "copilot":
        if explicit_base_url is not None:
            base_url_override = None
        else:
            from .capabilities.providers.native.oauth_copilot import copilot_base_url

            enterprise_raw = credential.extra.get("enterpriseUrl")
            derived = copilot_base_url(credential.access, enterprise_raw if isinstance(enterprise_raw, str) else None)
            base_url_override = derived if derived != row.default_base_url else None
        return None, {"auth": {"method": "oauth", "token": credential.access}}, base_url_override
    if name in ("anthropic", "kimi-code"):
        # Bearer-token providers on the Anthropic wire: send the access token
        # as Authorization instead of x-api-key.
        updates: dict[str, object] = {}
        if "auth_header" not in entry_extra:
            updates["auth_header"] = "Authorization"
        return credential.access, updates, None
    if name == "openai":
        # ChatGPT sign-in tokens reach only the stateless streaming Responses
        # API (store=false, stream=true); explicit fields in the file still win.
        updates = {}
        if "api" not in entry_extra:
            updates["api"] = "responses"
        effective_api = entry_extra.get("api", updates.get("api"))
        if effective_api == "responses":
            if "store" not in entry_extra:
                updates["store"] = False
            if "stream_only" not in entry_extra:
                updates["stream_only"] = True
        return credential.access, updates, None
    if row is not None and row.config_kind in ("openai_compatible", "endpoint"):
        return credential.access, {}, None
    raise ValueError(
        f"stored OAuth credential for provider {name!r} has no native auth shape yet; "
        f"run `voidcode auth login {name} --api-key` to store an API key instead"
    )


def provider_env_vars(name: str) -> tuple[str, ...]:
    """Credential env vars for one provider, in precedence order.

    The endpoint row's second var (``ENDPOINT_BASE_URL``) names a base URL, not a
    credential, so endpoint contributes only its first var here.
    """
    row = PROVIDER_TABLE_BY_ID.get(name)
    if row is None:
        return ()
    return row.env_vars[:1] if row.id == "endpoint" else row.env_vars


def _stored_env_key(name: str, env: Mapping[str, str]) -> str | None:
    variables = provider_env_vars(name) + (f"{name.upper().replace('-', '_')}_API_KEY",)
    for variable in variables:
        value = env.get(variable)
        if value is not None and value.strip():
            return value
    return None


def resolve_providers(
    config: Config,
    *,
    use_environment: bool = True,
    discover: bool = True,
    stored_credentials: Mapping[str, Credential] | None = None,
) -> dict[str, object]:
    """Resolve live credentials once; recorded admissions never read the environment.

    Precedence per provider: explicit ``api_key`` in the file (including
    ``false``), then an explicit nested ``auth`` block, then a stored login
    credential (``voidcode auth login``), then table-declared environment
    variables, then the generic ``<PROVIDER>_API_KEY`` fallback.
    """
    stored: Mapping[str, Credential] = stored_credentials or {}
    credentials: dict[str, str] = {}
    if use_environment:
        for row in PROVIDER_TABLE:
            if not discover and row.id not in config.providers:
                continue
            variables = provider_env_vars(row.id)
            for variable in variables:
                key = os.environ.get(variable)
                if key and key.strip():
                    credentials[row.id] = key
                    break

    private: dict[str, object] = {}
    for name in sorted(config.providers.keys() | credentials.keys() | stored.keys()):
        entry = config.providers.get(name)
        row = PROVIDER_TABLE_BY_ID.get(name)
        base_url = None if entry is None else entry.base_url
        if base_url is None and row is not None:
            base_url = os.environ.get("ENDPOINT_BASE_URL") if use_environment and name == "endpoint" else None
            base_url = base_url or row.default_base_url
        if base_url is None and row is not None:
            raise ValueError(f"provider {name} requires an explicit base_url")
        extra: dict[str, object] = {} if entry is None else {str(k): v for k, v in entry.extra.items()}
        if entry is not None and "api_key" in entry.model_fields_set:
            key = entry.api_key
        elif entry is not None and "auth" in entry.extra:
            # A nested auth block is the provider's own credential choice (for
            # example Google OAuth or a service-account file). A flat key
            # discovered from the table would conflict with it at the plugin
            # boundary, so explicit auth stays authoritative.
            key = None
        else:
            stored_credential = stored.get(name)
            if isinstance(stored_credential, OAuthCredential):
                key, oauth_updates, base_url_override = _stored_oauth_resolution(name, stored_credential, entry)
                extra.update(oauth_updates)
                if base_url_override is not None:
                    base_url = base_url_override
            elif isinstance(stored_credential, ApiKeyCredential):
                key = stored_credential.key or None
                if key is None and use_environment:
                    key = _stored_env_key(name, stored_credential.env) or credentials.get(name)
                if key is None and use_environment:
                    key = os.environ.get(f"{name.upper().replace('-', '_')}_API_KEY")
            else:
                key = credentials.get(name)
                if key is None and use_environment:
                    key = os.environ.get(f"{name.upper().replace('-', '_')}_API_KEY")
        private[name] = {**extra, "api_key": key, "base_url": base_url}
    return private


def load_config(workspace: Path, *, allow_missing: bool = False) -> Config:
    path = workspace / CONFIG_FILE_NAME
    if not path.exists():
        if allow_missing:
            return Config()
        raise FileNotFoundError(f"configuration not found: {path.name}")
    if not path.is_file():
        raise ValueError(f"not a regular file: {path.name}")
    size = path.stat().st_size
    if size > _MAX_CONFIG_BYTES:
        raise ValueError(f"{path.name} exceeds the 256 KiB size limit ({size:,} bytes)")
    try:
        payload = tomllib.loads(path.read_bytes().decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"invalid configuration TOML: {error}") from error
    return parse_config(payload)


type ModelField = Literal["model", "reasoning_effort"]
type TuiField = Literal["theme", "style", "border", "footer", "show_session"]


def _update_config_section(workspace: Path, section_name: str, field: str, value: object) -> Config:
    """Validate and atomically rewrite one field in ``voidcode.toml``.

    The edit is surgical: only the target assignment line changes, so comments
    and formatting elsewhere survive. The mutated payload is validated first
    (an invalid value leaves the file untouched), the edited text is re-parsed
    and must equal that payload exactly, and only then is the compare-and-swap
    replace attempted.
    """
    path = workspace / CONFIG_FILE_NAME
    payload: dict[str, object]
    if path.exists():
        if not path.is_file():
            raise ValueError(f"not a regular file: {path.name}")
        size = path.stat().st_size
        if size > _MAX_CONFIG_BYTES:
            raise ValueError(f"{path.name} exceeds the 256 KiB size limit ({size:,} bytes)")
        expected: bytes | None = path.read_bytes()
        try:
            parsed = tomllib.loads(expected.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
            raise ValueError(f"invalid configuration TOML: {error}") from error
        payload = dict(parsed)
    else:
        expected = None
        payload = {"schema_version": CONFIG_SCHEMA_VERSION}
    raw_section = payload.get(section_name)
    if raw_section is None:
        section: dict[str, object] = {}
    elif isinstance(raw_section, dict):
        section = dict(raw_section)
    else:
        raise ValueError(f"{section_name} section must be a table")
    field_present = isinstance(raw_section, dict) and field in raw_section
    section_present = raw_section is not None
    section[field] = value
    payload[section_name] = section
    config = parse_config(payload)
    if expected is None:
        content = dumps_toml(payload).encode("utf-8")
    else:
        new_text = _surgical_section_update(
            expected.decode("utf-8"),
            section_name=section_name,
            field=field,
            value=value,
            section_present=section_present,
            field_present=field_present,
        )
        try:
            reparsed = tomllib.loads(new_text)
        except tomllib.TOMLDecodeError as error:
            raise ValueError(f"surgical TOML update produced invalid TOML: {error}") from error
        if reparsed != payload:
            raise ValueError("surgical TOML update would alter other values; refusing to rewrite voidcode.toml")
        content = new_text.encode("utf-8")
    from .capabilities.atomic_file import replace_file

    replace_file(path, content, expected_content=expected)
    return config


def update_model_section(workspace: Path, field: ModelField, value: object) -> Config:
    """Validate and atomically rewrite one ``model`` field in ``voidcode.toml``.

    The whole payload is revalidated before the compare-and-swap replace, so an
    invalid value or an unknown/ill-typed section leaves the file untouched.
    ``value`` is validated by the product schema (named effort levels or a
    non-negative integer budget); callers never normalize it themselves.
    """
    if field not in ("model", "reasoning_effort"):
        raise ValueError(f"unsupported model field: {field}")
    return _update_config_section(workspace, "model", field, value)


def update_tui_section(workspace: Path, field: TuiField, value: object) -> Config:
    """Validate and atomically rewrite one ``tui`` field in ``voidcode.toml``."""
    if field not in ("theme", "style", "border", "footer", "show_session"):
        raise ValueError(f"unsupported tui field: {field}")
    return _update_config_section(workspace, "tui", field, value)
