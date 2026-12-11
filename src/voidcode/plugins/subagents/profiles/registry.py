"""Load Markdown subagents from Claude Code's project and user locations."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from voidcode.capabilities.agent_queries import AgentDefinition, AgentSourceScope
from voidcode.capabilities.frontmatter import load_frontmatter_mapping, split_frontmatter
from voidcode.capabilities.model_roles import VALID_MODEL_ROLE_MAP, VALID_MODEL_ROLES

from .builtin import list_builtin_agents

_SUPPORTED_FIELDS = frozenset({"name", "description", "model", "maxTurns"})


@dataclass(frozen=True, slots=True)
class AgentRegistry:
    agents: Mapping[str, AgentDefinition]

    def __post_init__(self) -> None:
        object.__setattr__(self, "agents", MappingProxyType(dict(self.agents)))

    def get(self, name: str) -> AgentDefinition | None:
        return self.agents.get(name)


def user_agent_dir(env: Mapping[str, str] | None = None) -> Path:
    environment = os.environ if env is None else env
    return Path(environment.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))).expanduser() / "agents"


def project_agent_dir(workspace: Path) -> Path:
    return workspace.resolve() / ".claude" / "agents"


def load_agent_registry(
    workspace: Path,
    *,
    env: Mapping[str, str] | None = None,
    extra_dirs: tuple[Path, ...] = (),
) -> AgentRegistry:
    """Builtins, then user, then project, then configured extra dirs (later layers win).

    Extra dirs come from plugin configuration (e.g. a declarative bundle's
    ``agents`` directories); unlike the conventional locations they must exist —
    a configured-but-missing directory is a visible error, never a silent skip.
    """
    agents = {agent.name: agent for agent in list_builtin_agents()}
    layers: list[tuple[Path, AgentSourceScope, bool]] = [
        (user_agent_dir(env), "user", False),
        (project_agent_dir(workspace), "project", False),
        *((directory, "project", True) for directory in extra_dirs),
    ]
    for directory, scope, required in layers:
        if not directory.exists():
            if required:
                raise ValueError(f"configured agent directory does not exist: {directory}")
            continue
        if not directory.is_dir():
            raise ValueError(f"agent path must be a directory: {directory}")
        seen: dict[str, Path] = {}
        for path in sorted(directory.rglob("*.md")):
            try:
                agent = agent_from_markdown(path.read_text(encoding="utf-8"), scope=scope, source_path=str(path))
            except (ValueError, OSError) as exc:
                raise ValueError(f"invalid agent {path}: {exc}") from exc
            if agent.name in seen:
                raise ValueError(f"duplicate agent name '{agent.name}' in {seen[agent.name]} and {path}")
            seen[agent.name] = path
            agents[agent.name] = agent
    return AgentRegistry(agents)


def agent_from_markdown(contents: str, *, scope: AgentSourceScope, source_path: str | None = None) -> AgentDefinition:
    frontmatter, body = split_frontmatter(contents, require_body=True)
    payload = load_frontmatter_mapping(frontmatter)
    unknown = set(payload) - _SUPPORTED_FIELDS
    if unknown:
        raise ValueError(f"unsupported agent field '{sorted(unknown)[0]}'")
    name = _text(payload, "name")
    if len(name) > 256 or ":" in name:
        raise ValueError("agent name must be at most 256 characters and contain no ':'")
    description = _text(payload, "description")
    model = _parse_model(payload.get("model")) if "model" in payload else None
    turns = payload.get("maxTurns")
    if "maxTurns" in payload and (type(turns) is not int or turns < 1):
        raise ValueError("agent maxTurns must be a positive integer")
    return AgentDefinition(
        name=name,
        description=description,
        prompt=body,
        source_scope=scope,
        source_path=source_path,
        max_turns=turns if isinstance(turns, int) and not isinstance(turns, bool) else None,
        model=model,
    )


def _parse_model(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip() or raw != raw.strip() or "\0" in raw:
        raise ValueError("unsupported agent model: must be a non-empty string")
    if raw == "inherit":
        return None
    if raw in VALID_MODEL_ROLE_MAP:
        return raw
    provider, separator, model_id = raw.partition("/")
    if separator and provider and model_id and not any(ch.isspace() for ch in raw):
        return raw
    roles = ", ".join(VALID_MODEL_ROLES)
    raise ValueError(f"unsupported agent model {raw!r}; expected 'inherit', a role ({roles}), or '<provider>/<model>'")


def _text(payload: Mapping[str, object], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"agent field '{field}' must be a non-empty string")
    return value.strip()
