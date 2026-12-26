"""The ``skill://`` reader and ``skills`` command: workspace skill discovery and loading."""

from collections.abc import Mapping

from voidcode.sdk.hooks import FactObserver
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.resources import ResourceReader
from voidcode.sdk.state import JsonState

from .commands import (
    create_skill_show_command,
    create_skills_command,
)
from .config import parse_skills_config
from .context import FILE_RULES_QUERY, SkillsContextProvider
from .prompt_templates import create_prompt_command
from .reader import SkillReader
from .state import (
    RULES_STATE_SCHEMA_VERSION,
    TOUCHED_PATHS_LIMIT,
    prepare_skills_deactivation,
    skills_observer,
)


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    skills_config = parse_skills_config(config)
    reader = SkillReader(skills_config)
    return Plugin(
        resource_readers=(
            ResourceReader(
                "skill",
                reader.read,
                enumerate=reader.enumerate,
                search=reader.search,
                detail="Workspace skills (skill://<name>). Read skill:// for discovered skills and authoring layout.",
                inventory_uri="skill://",
                line_paging=True,
                byte_paging=True,
                pattern_filter=True,
            ),
        ),
        commands=(create_skills_command(skills_config), create_skill_show_command(skills_config), create_prompt_command(skills_config)),
        context=SkillsContextProvider(skills_config),
        queries=(FILE_RULES_QUERY,),
        observer=FactObserver(skills_observer, kinds=("invocation_finished",)),
        state=JsonState(
            version=RULES_STATE_SCHEMA_VERSION,
            schema={
                "type": "object",
                "required": ["schema_version", "touched_paths"],
                "additionalProperties": False,
                "properties": {
                    "schema_version": {"type": "integer", "enum": [RULES_STATE_SCHEMA_VERSION]},
                    "touched_paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": TOUCHED_PATHS_LIMIT,
                        "uniqueItems": True,
                    },
                },
            },
        ),
        prepare_deactivate=prepare_skills_deactivation,
    )
