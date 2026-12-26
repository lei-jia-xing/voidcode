"""Declarative shell completion generators driven directly by ``CLI_SPEC``."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Literal

from ._cli_schema import CLI_SPEC, CliCommand, CliOption

ShellName = Literal["bash", "zsh", "fish"]

_HELP_OPTION = CliOption(("-h", "--help"), value_kind="none", is_global=True, help="Show help message")


def _all_invocations(cmd: CliCommand) -> Iterator[str]:
    yield cmd.name
    yield from cmd.aliases


def _collect_all_value_flags(spec: CliCommand) -> tuple[str, ...]:
    seen: list[str] = []
    seen_set: set[str] = set()

    def _walk(node: CliCommand) -> None:
        for opt in node.options:
            if opt.takes_value:
                for flag in opt.flags:
                    if flag not in seen_set:
                        seen_set.add(flag)
                        seen.append(flag)
        for sub in node.subcommands:
            _walk(sub)

    _walk(spec)
    return tuple(seen)


def _collect_flag_value_kinds(
    spec: CliCommand,
) -> tuple[dict[str, tuple[str, ...]], tuple[str, ...], tuple[str, ...]]:
    choices_by_flag: dict[str, tuple[str, ...]] = {}
    dir_flags: list[str] = []
    file_flags: list[str] = []

    def _walk(node: CliCommand) -> None:
        for opt in node.options:
            if opt.choices:
                for flag in opt.flags:
                    choices_by_flag.setdefault(flag, opt.choices)
            elif opt.value_kind == "dir":
                for flag in opt.flags:
                    if flag not in dir_flags:
                        dir_flags.append(flag)
            elif opt.value_kind in ("file", "path"):
                for flag in opt.flags:
                    if flag not in file_flags:
                        file_flags.append(flag)
        for sub in node.subcommands:
            _walk(sub)

    _walk(spec)
    return choices_by_flag, tuple(dir_flags), tuple(file_flags)


def _render_bash(spec: CliCommand) -> str:
    global_opts = (*tuple(opt for opt in spec.options if opt.is_global), _HELP_OPTION)
    global_flags = [flag for opt in global_opts for flag in opt.flags]
    value_flags = "|".join(_collect_all_value_flags(spec))
    choices_by_flag, dir_flags, file_flags = _collect_flag_value_kinds(spec)

    prev_cases: list[str] = []
    for flag, ch in choices_by_flag.items():
        prev_cases.append(f'        {flag}) COMPREPLY=( $(compgen -W "{" ".join(ch)}" -- "$cur") ); return 0 ;;')
    for flags, kind in ((dir_flags, "-d"), (file_flags, "-f")):
        if flags:
            prev_cases.append(
                f"        {'|'.join(flags)})\n"
                "            compopt -o filenames 2>/dev/null || :\n"
                f'            while IFS= read -r candidate; do COMPREPLY+=("$candidate"); done < <(compgen {kind} -- "$cur")\n'
                "            return 0 ;;"
            )

    root_only_flags = [flag for opt in spec.options if not opt.is_global for flag in opt.flags]
    root_flag_words = " ".join((*root_only_flags, *global_flags))
    top_cmd_words = " ".join(name for sub in spec.subcommands for name in _all_invocations(sub))

    path_cases: list[str] = []
    for sub in spec.subcommands:
        sub_flag_words = " ".join([*(flag for opt in sub.options for flag in opt.flags), *global_flags])
        sub_pattern = "|".join(_all_invocations(sub))
        if sub.subcommands:
            child_words = " ".join(name for child in sub.subcommands for name in _all_invocations(child))
            child_cases: list[str] = []
            for child in sub.subcommands:
                child_flag_words = " ".join([*(flag for opt in child.options for flag in opt.flags), *global_flags])
                child_pos = " ".join(c for pos in child.positionals for c in pos.choices)
                words = f"{child_flag_words} {child_pos}".strip()
                child_pattern = "|".join(_all_invocations(child))
                child_cases.append(f'                {child_pattern}) COMPREPLY=( $(compgen -W "{words}" -- "$cur") ); return 0 ;;')
            path_cases.append(
                f"        {sub_pattern})\n"
                '            if [[ -z "$sub" ]]; then\n'
                '                if [[ "$cur" == -* ]]; then\n'
                f'                    COMPREPLY=( $(compgen -W "{sub_flag_words}" -- "$cur") )\n'
                "                else\n"
                f'                    COMPREPLY=( $(compgen -W "{child_words}" -- "$cur") )\n'
                "                fi\n"
                "                return 0\n"
                "            fi\n"
                '            case "$sub" in\n' + "\n".join(child_cases) + "\n            esac\n"
                f'            COMPREPLY=( $(compgen -W "{sub_flag_words}" -- "$cur") )\n'
                "            return 0 ;;"
            )
        else:
            pos_words = " ".join(c for pos in sub.positionals for c in pos.choices)
            if pos_words:
                path_cases.append(
                    f"        {sub_pattern})\n"
                    '            if [[ "$cur" == -* ]]; then\n'
                    f'                COMPREPLY=( $(compgen -W "{sub_flag_words}" -- "$cur") )\n'
                    "            else\n"
                    f'                COMPREPLY=( $(compgen -W "{pos_words} {sub_flag_words}" -- "$cur") )\n'
                    "            fi\n"
                    "            return 0 ;;"
                )
            else:
                path_cases.append(f'        {sub_pattern}) COMPREPLY=( $(compgen -W "{sub_flag_words}" -- "$cur") ); return 0 ;;')

    prev_block = '    case "$prev" in\n' + "\n".join(prev_cases) + "\n    esac\n" if prev_cases else ""
    skip_block = f"            {value_flags}) ((i++)); continue ;;\n" if value_flags else ""
    return (
        f"# bash completion for {spec.name} (generated from CLI_SPEC)\n"
        "_voidcode_completions() {\n"
        '    local cur="${COMP_WORDS[COMP_CWORD]}"\n'
        '    local prev=""\n'
        '    if (( COMP_CWORD > 0 )); then prev="${COMP_WORDS[COMP_CWORD - 1]}"; fi\n'
        '    local cmd="" sub="" i word candidate\n'
        "    COMPREPLY=()\n"
        "    for (( i=1; i<COMP_CWORD; i++ )); do\n"
        '        word="${COMP_WORDS[i]}"\n'
        '        if [[ "$word" == "--" ]]; then return 0; fi\n'
        '        case "$word" in\n'
        f"{skip_block}"
        "            -*) continue ;;\n"
        "        esac\n"
        '        if [[ -z "$cmd" ]]; then\n'
        '            cmd="$word"\n'
        '        elif [[ -z "$sub" ]]; then\n'
        '            sub="$word"\n'
        "        fi\n"
        "    done\n"
        f"{prev_block}"
        '    if [[ -z "$cmd" ]]; then\n'
        '        if [[ "$cur" == -* ]]; then\n'
        f'            COMPREPLY=( $(compgen -W "{root_flag_words}" -- "$cur") )\n'
        "        else\n"
        f'            COMPREPLY=( $(compgen -W "{top_cmd_words}" -- "$cur") )\n'
        "        fi\n"
        "        return 0\n"
        "    fi\n"
        '    case "$cmd" in\n' + "\n".join(path_cases) + "\n    esac\n"
        f'    COMPREPLY=( $(compgen -W "{root_flag_words}" -- "$cur") )\n'
        "}\n"
        f"complete -F _voidcode_completions {spec.name}\n"
    )


def _zsh_escape(text: str) -> str:
    return text.replace("'", "'\\''").replace("[", "\\[").replace("]", "\\]").replace(":", "\\:")


def _zsh_fn_name(path: tuple[str, ...]) -> str:
    return "_voidcode" if not path else "_voidcode_" + "_".join(part.replace("-", "_") for part in path)


def _zsh_opt_spec(opt: CliOption) -> str:
    desc = _zsh_escape(opt.help or opt.flags[-1].lstrip("-"))
    excl = f"({' '.join(opt.flags)})" if len(opt.flags) > 1 else ""
    rep = "*" if opt.repeatable else ""
    if len(opt.flags) == 1:
        prefix = f"'{rep}{opt.flags[0]}[{desc}]"
    else:
        braced = "{" + ",".join(opt.flags) + "}"
        prefix = f"'{rep}{excl}'{braced}'[{desc}]"
    if not opt.takes_value:
        return f"{prefix}'"
    label = _zsh_escape(opt.metavar or "value")
    if opt.choices:
        return f"{prefix}:{label}:({' '.join(opt.choices)})'"
    if opt.value_kind == "dir":
        return f"{prefix}:{label}:_files -/'"
    if opt.value_kind in ("file", "path"):
        return f"{prefix}:{label}:_files'"
    return f"{prefix}:{label}:'"


def _render_zsh_node(
    node: CliCommand,
    *,
    path: tuple[str, ...],
    global_opts: tuple[CliOption, ...],
    out_functions: list[str],
) -> None:
    fn_name = _zsh_fn_name(path)
    seen_flags: set[str] = set()
    arg_specs: list[str] = []
    for opt in (*node.options, *global_opts):
        if any(flag in seen_flags for flag in opt.flags):
            continue
        seen_flags.update(opt.flags)
        arg_specs.append(f"        {_zsh_opt_spec(opt)}")

    if node.subcommands:
        sub_var = "commands" if not path else "subcommands"
        label = "command or prompt" if not path and node.positionals else "command"
        arg_specs.append(f"        '1:{label}:->cmd'")
        arg_specs.append("        '*::arg:->args'")
        entries = "\n".join(f"        '{inv}:{_zsh_escape(sub.help or inv)}'" for sub in node.subcommands for inv in _all_invocations(sub))
        cases: list[str] = []
        for sub in node.subcommands:
            child_path = (*path, sub.name)
            _render_zsh_node(sub, path=child_path, global_opts=global_opts, out_functions=out_functions)
            cases.append(f"                {'|'.join(_all_invocations(sub))}) {_zsh_fn_name(child_path)} ;;")
        args_body = " \\\n".join(arg_specs)
        out_functions.append(
            f"{fn_name}() {{\n"
            f"    local -a {sub_var}=(\n{entries}\n    )\n"
            f"    _arguments -C \\\n{args_body}\n\n"
            "    case $state in\n"
            f"        cmd) _describe 'command' {sub_var} ;;\n"
            "        args)\n"
            "            case $words[1] in\n" + "\n".join(cases) + "\n            esac\n"
            "            ;;\n"
            "    esac\n"
            "}\n"
        )
        return

    for idx, pos in enumerate(node.positionals, start=1):
        label = _zsh_escape(pos.metavar or pos.name)
        if pos.choices:
            arg_specs.append(f"        '{idx}:{label}:({' '.join(pos.choices)})'")
        else:
            arg_specs.append(f"        '{idx}:{label}:'")
    args_body = " \\\n".join(arg_specs)
    out_functions.append(f"{fn_name}() {{\n    _arguments \\\n{args_body}\n}}\n")


def _render_zsh(spec: CliCommand) -> str:
    global_opts = (*tuple(opt for opt in spec.options if opt.is_global), _HELP_OPTION)
    functions: list[str] = []
    _render_zsh_node(spec, path=(), global_opts=global_opts, out_functions=functions)
    return f"#compdef {spec.name}\n# generated from CLI_SPEC\n\n" + "\n".join(functions) + f"\ncompdef _voidcode {spec.name}\n"


def _fish_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "\\'")


def _fish_opt_flags(opt: CliOption) -> str:
    parts: list[str] = []
    for flag in opt.flags:
        if flag.startswith("--"):
            parts.append(f"-l {flag[2:]}")
        elif flag.startswith("-") and len(flag) == 2:
            parts.append(f"-s {flag[1:]}")
    if opt.takes_value:
        parts.append("-r")
    if opt.choices:
        parts.append(f"-x -a '{' '.join(opt.choices)}'")
    elif opt.value_kind in ("file", "path"):
        parts.append("-F")
    elif opt.value_kind == "dir":
        parts.append("-x -a '(__fish_complete_directories)'")
    if opt.help:
        parts.append(f"-d '{_fish_escape(opt.help)}'")
    return " ".join(parts)


def _render_fish(spec: CliCommand) -> str:
    prog = spec.name
    lines: list[str] = [
        f"# fish completion for {prog} (generated from CLI_SPEC)",
        f"complete -c {prog} -e",
    ]
    for opt in (*spec.options, _HELP_OPTION):
        flag_spec = _fish_opt_flags(opt)
        if not flag_spec:
            continue
        if opt.is_global:
            lines.append(f"complete -c {prog} {flag_spec}")
        else:
            lines.append(f"complete -c {prog} -n '__fish_use_subcommand' {flag_spec}")

    for sub in spec.subcommands:
        for inv in _all_invocations(sub):
            lines.append(f"complete -c {prog} -f -n '__fish_use_subcommand' -a '{inv}' -d '{_fish_escape(sub.help or inv)}'")
        if sub.subcommands:
            child_names = " ".join(name for c in sub.subcommands for name in _all_invocations(c))
            parent_cond = f"__fish_seen_subcommand_from {' '.join(_all_invocations(sub))}; and not __fish_seen_subcommand_from {child_names}"
            for opt in sub.options:
                if opt.is_global:
                    continue
                flag_spec = _fish_opt_flags(opt)
                if flag_spec:
                    lines.append(f"complete -c {prog} -n '{parent_cond}' {flag_spec}")
            for child in sub.subcommands:
                for inv in _all_invocations(child):
                    lines.append(f"complete -c {prog} -f -n '{parent_cond}' -a '{inv}' -d '{_fish_escape(child.help or inv)}'")
                child_cond = (
                    f"__fish_seen_subcommand_from {' '.join(_all_invocations(sub))}; "
                    f"and __fish_seen_subcommand_from {' '.join(_all_invocations(child))}"
                )
                for opt in child.options:
                    if opt.is_global:
                        continue
                    flag_spec = _fish_opt_flags(opt)
                    if flag_spec:
                        lines.append(f"complete -c {prog} -n '{child_cond}' {flag_spec}")
                for pos in child.positionals:
                    if pos.choices:
                        lines.append(f"complete -c {prog} -f -n '{child_cond}' -a '{' '.join(pos.choices)}'")
        else:
            sub_cond = f"__fish_seen_subcommand_from {' '.join(_all_invocations(sub))}"
            for opt in sub.options:
                if opt.is_global:
                    continue
                flag_spec = _fish_opt_flags(opt)
                if flag_spec:
                    lines.append(f"complete -c {prog} -n '{sub_cond}' {flag_spec}")
            for pos in sub.positionals:
                if pos.choices:
                    lines.append(f"complete -c {prog} -f -n '{sub_cond}' -a '{' '.join(pos.choices)}'")

    return "\n".join(lines) + "\n"


def render_completions(shell: ShellName, *, spec: CliCommand = CLI_SPEC) -> str:
    """Render shell completion script for ``bash``, ``zsh``, or ``fish`` from declarative ``CLI_SPEC``."""
    if shell == "bash":
        return _render_bash(spec)
    if shell == "zsh":
        return _render_zsh(spec)
    if shell == "fish":
        return _render_fish(spec)
    raise ValueError(f"unsupported shell: {shell}")
