"""Argument models for the ast_grep search/preview and replace tools."""

from __future__ import annotations

from typing import Final, Literal

from pydantic import Field, ValidationInfo, field_validator, model_validator

from voidcode.capabilities.files._common import MAX_RESULT_LIMIT, validate_glob_patterns
from voidcode.sdk.arguments import Arguments
from voidcode.sdk.services.common import SHA256_PATTERN

_DEFAULT_LIMIT: Final[int] = 200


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


class AstGrepReplaceTarget(Arguments):
    path: str = Field(min_length=1, description="One workspace-relative or absolute regular file.")
    expectedHash: str = Field(
        min_length=64,
        max_length=64,
        pattern=SHA256_PATTERN.pattern,
        description="Current SHA-256 of the target file's bytes, from read or read(hash_only=true).",
    )

    @field_validator("path")
    @classmethod
    def _nonempty_target_path(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("path must not be empty")
        return value


class AstGrepReplaceArgs(Arguments):
    pattern: str = Field(min_length=1, description="ast-grep pattern.")
    rewrite: str = Field(description="Rewrite template for matched AST nodes.")
    path: str | None = Field(default=None, min_length=1, description="One workspace-relative or absolute regular file.")
    lang: str | None = Field(default=None, description="Optional language identifier; inferred from file target(s) when omitted.")
    apply: Literal[True] = Field(description="Must be True; omitted or false is rejected.")
    expectedHash: str | None = Field(
        default=None,
        min_length=64,
        max_length=64,
        pattern=SHA256_PATTERN.pattern,
        description="Current SHA-256 of the target file's bytes, from read or read(hash_only=true).",
    )
    targets: list[AstGrepReplaceTarget] | None = Field(
        default=None,
        min_length=1,
        description="Multi-file staged preflight targets, each carrying path and expectedHash.",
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

    @model_validator(mode="after")
    def _single_or_multi_target(self) -> AstGrepReplaceArgs:
        if self.targets is not None:
            if self.path is not None or self.expectedHash is not None:
                raise ValueError("specify either path+expectedHash or targets, not both")
            return self
        if self.path is None:
            raise ValueError("path (with expectedHash) or targets is required")
        if self.expectedHash is None:
            raise ValueError("expectedHash is required when replacing a single path")
        return self


__all__ = ["AstGrepArgs", "AstGrepReplaceArgs", "AstGrepReplaceTarget"]
