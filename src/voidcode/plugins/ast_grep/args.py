"""Argument models for the ast_grep search/preview and replace tools."""

from __future__ import annotations

import re
from typing import Final, Literal

from pydantic import Field, ValidationInfo, field_validator

from voidcode.capabilities.files._common import MAX_RESULT_LIMIT, validate_glob_patterns
from voidcode.sdk.arguments import Arguments

_DEFAULT_LIMIT: Final[int] = 200
_SHA256_TEXT = re.compile(r"^[0-9a-f]{64}$")


class AstGrepArgs(Arguments):
    mode: Literal["search", "preview"] = Field(description="AST operation to perform.")
    pattern: str = Field(min_length=1, description="ast-grep pattern.")
    path: str = Field(min_length=1, description="Workspace-relative or absolute file or directory path.")
    rewrite: str | None = Field(default=None, description="Optional rewrite template (required for preview mode).")
    lang: str | None = Field(default=None, description="Language identifier; required for directory searches and previews.")
    include: list[str] | None = Field(default=None, description="Optional ast-grep --globs include patterns.")
    exclude: list[str] | None = Field(default=None, description="Optional ast-grep --globs exclude patterns.")
    include_hidden: bool = Field(
        default=True,
        description="Include hidden files and directories (name starts with '.'); defaults to true, matching grep and glob.",
    )
    respect_gitignore: bool = Field(
        default=False,
        description=(
            "Respect the search root's VCS ignore stack; defaults to false, matching grep and glob. Only VCS/root ignore sources are retained."
        ),
    )
    limit: int = Field(
        default=_DEFAULT_LIMIT,
        ge=1,
        le=MAX_RESULT_LIMIT,
        description="Maximum matches to return; defaults to 200. The full native JSONL stays in the artifact.",
    )

    @field_validator("pattern", "path", "lang")
    @classmethod
    def _nonempty_text(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None and not value.strip():
            raise ValueError(f"{info.field_name} must not be empty")
        return value

    _glob_patterns = field_validator("include", "exclude", mode="after")(validate_glob_patterns)


class AstGrepReplaceArgs(Arguments):
    pattern: str = Field(min_length=1, description="ast-grep pattern.")
    rewrite: str = Field(description="Rewrite template for matched AST nodes.")
    path: str = Field(min_length=1, description="One workspace-relative or absolute regular file.")
    lang: str | None = Field(default=None, description="Optional language identifier; inferred from a file target when omitted.")
    apply: Literal[True] = Field(description="Must be True; omitted or false is rejected.")
    expectedHash: str = Field(
        min_length=64,
        max_length=64,
        pattern=_SHA256_TEXT.pattern,
        description="Current SHA-256 of the target file's bytes, from read or read(hash_only=true).",
    )
    include_hidden: bool = Field(
        default=True,
        description="Accepted for surface parity with ast_grep; explicit file targets are always read.",
    )
    respect_gitignore: bool = Field(
        default=False,
        description="Accepted for surface parity with ast_grep; explicit file targets are always read.",
    )

    @field_validator("pattern", "path", "lang")
    @classmethod
    def _nonempty_text(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None and not value.strip():
            raise ValueError(f"{info.field_name} must not be empty")
        return value


__all__ = ["AstGrepArgs", "AstGrepReplaceArgs"]
