"""Harbor framework adapter & ATIF trajectory exporter for VoidCode (zero hard dependency on harbor)."""

from __future__ import annotations

import importlib
import json
import math
import shlex
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeIs
from urllib.parse import quote

ATIF_SCHEMA_VERSION = "ATIF-v1.0"


@dataclass(frozen=True, slots=True)
class HarborAgentConfig:
    """Configuration for driving VoidCode inside Harbor / Docker benchmarks."""

    model: str
    max_steps: int = 40
    reasoning_effort: str | None = None
    approval_mode: str = "yolo"
    state_dir: str = "/tmp/voidcode-harbor-state"
    install_spec: str = "."


def _is_int(value: object) -> TypeIs[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: object) -> TypeIs[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _extract_composite_text(parts: Sequence[object]) -> str:
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        kind = part.get("kind")
        if kind == "text" and isinstance(part.get("text"), str) and part["text"]:
            chunks.append(part["text"])
        elif kind == "json" and isinstance(part.get("preview"), str) and part["preview"]:
            chunks.append(part["preview"])
        elif kind in ("media", "table") and isinstance(part.get("presentation"), str) and part["presentation"]:
            chunks.append(part["presentation"])
        elif kind == "table" and isinstance(part.get("columns"), list):
            cols = [str(col) for col in part["columns"]]
            rows = part.get("rows")
            row_count = len(rows) if isinstance(rows, list) else 0
            chunks.append(f"table({', '.join(cols)}; {row_count} rows)")
    return "\n".join(chunks)


def _extract_tool_output_text(raw_res: Mapping[str, object]) -> str:
    text = ""
    out = raw_res.get("output")
    if isinstance(out, Mapping):
        out_type = out.get("type")
        if out_type == "composite" and isinstance(out.get("parts"), list):
            text = _extract_composite_text(out["parts"])
        elif isinstance(out.get("text"), str):
            text = out["text"]
        elif isinstance(out.get("presentation"), str):
            text = out["presentation"]
    error = raw_res.get("error")
    if raw_res.get("status") == "error" and isinstance(error, str) and error:
        if not text:
            return error
        return text if error in text else f"{error}\n{text}"
    if text:
        return text
    if isinstance(error, str):
        return error
    return ""


def build_voidcode_config_toml(config: HarborAgentConfig) -> str:
    """Build deterministic ``voidcode.toml`` contents for an isolated benchmark container."""
    lines = [
        "schema_version = 1",
        "",
        "[model]",
        f"model = {_toml_string(config.model)}",
    ]
    if config.reasoning_effort is not None:
        lines.append(f"reasoning_effort = {_toml_string(config.reasoning_effort)}")
    lines.extend(
        [
            "",
            "[policy]",
            f"approval_mode = {_toml_string(config.approval_mode)}",
            "",
        ]
    )
    return "\n".join(lines)


def build_install_command(config: HarborAgentConfig) -> str:
    """Shell command installing VoidCode inside a Harbor task container."""
    spec = shlex.quote(config.install_spec)
    return f"uv tool install --force {spec} || pip install --no-cache-dir {spec}"


def build_run_command(
    instruction: str,
    config: HarborAgentConfig,
    *,
    workspace: str = ".",
    session_id: str = "harbor-task",
    trajectory_path: str | None = None,
) -> str:
    """Build the headless ``voidcode run --json`` command (and optional ATIF export)."""
    run_cmd = (
        f"voidcode --workspace {shlex.quote(workspace)} "
        f"--state-dir {shlex.quote(config.state_dir)} "
        f"--json run {shlex.quote(instruction)} "
        f"--session {shlex.quote(session_id)} "
        f"--max-steps {int(config.max_steps)}"
    )
    if trajectory_path is None:
        return run_cmd
    export_cmd = (
        f"python3 -m evals export-atif "
        f"--state-db {shlex.quote(config.state_dir + '/voidcode.db')} "
        f"--session {shlex.quote(session_id)} "
        f"--out {shlex.quote(trajectory_path)}"
    )
    return f"{run_cmd} ; rc=$? ; {export_cmd} || true ; exit $rc"


def session_events_to_atif(
    session_id: str,
    events: Sequence[tuple[int, str, Mapping[str, object]]],
    *,
    model_name: str = "",
) -> dict[str, Any]:
    """Convert VoidCode append-only session events into a portable ATIF trajectory dict."""
    steps: list[dict[str, Any]] = []
    step_id = 0
    total_in = 0
    total_out = 0
    total_cache = 0
    total_cost = 0.0
    pending_tool_results: dict[str, list[dict[str, Any]]] = {}
    seq_to_step: dict[int, dict[str, Any]] = {}
    call_id_to_step: dict[str, dict[str, Any]] = {}

    for seq, event_type, payload in events:
        if event_type == "core.tool_completed":
            call = payload.get("call")
            call_id = str(call.get("tool_call_id") or "") if isinstance(call, Mapping) else ""
            raw_res = payload.get("result")
            obs_text = _extract_tool_output_text(raw_res) if isinstance(raw_res, Mapping) else ""
            result_entry: dict[str, Any] = {
                "source_call_id": call_id,
                "content": obs_text,
            }
            target_step = call_id_to_step.get(call_id) if call_id else None
            if target_step is None:
                batch_seq = payload.get("batch_sequence")
                if _is_int(batch_seq):
                    target_step = seq_to_step.get(batch_seq)
            if target_step is None and steps and steps[-1]["source"] == "agent":
                target_step = steps[-1]
            if target_step is not None:
                obs = target_step.setdefault("observation", {"results": []})
                obs["results"].append(result_entry)
            elif call_id:
                pending_tool_results.setdefault(call_id, []).append(result_entry)
        elif event_type == "core.user_message":
            step_id += 1
            steps.append(
                {
                    "step_id": step_id,
                    "source": "user",
                    "message": str(payload.get("content") or ""),
                }
            )
        elif event_type == "core.model_turn":
            step_id += 1
            result = payload.get("result")
            message = ""
            tool_calls: list[dict[str, Any]] = []
            if isinstance(result, Mapping):
                if isinstance(result.get("output"), str):
                    message = result["output"]
                raw_calls = result.get("tool_calls")
                if isinstance(raw_calls, list):
                    for item in raw_calls:
                        if not isinstance(item, Mapping):
                            continue
                        tool_calls.append(
                            {
                                "tool_call_id": str(item.get("tool_call_id") or ""),
                                "function_name": str(item.get("tool_name") or ""),
                                "arguments": dict(item["arguments"]) if isinstance(item.get("arguments"), Mapping) else {},
                            }
                        )
            usage: object = result.get("usage") if isinstance(result, Mapping) else None
            if not isinstance(usage, Mapping):
                usage = payload.get("usage")
            metrics: dict[str, Any] = {}
            if isinstance(usage, Mapping):
                inp = usage.get("input_tokens")
                out = usage.get("output_tokens")
                cache = usage.get("cache_read_tokens")
                cost = usage.get("cost_usd")
                if _is_int(inp):
                    total_in += inp
                    metrics["prompt_tokens"] = inp
                if _is_int(out):
                    total_out += out
                    metrics["completion_tokens"] = out
                if _is_int(cache):
                    total_cache += cache
                    metrics["cached_tokens"] = cache
                if _is_finite_number(cost):
                    total_cost += float(cost)
                    metrics["cost_usd"] = float(cost)
            step: dict[str, Any] = {"step_id": step_id, "source": "agent", "message": message}
            if tool_calls:
                step["tool_calls"] = tool_calls
            if metrics:
                step["metrics"] = metrics
            seq_to_step[seq] = step
            for item in tool_calls:
                call_id = item["tool_call_id"]
                if call_id:
                    call_id_to_step[call_id] = step
                    early_results = pending_tool_results.pop(call_id, ())
                    if early_results:
                        obs = step.setdefault("observation", {"results": []})
                        obs["results"].extend(early_results)
            steps.append(step)

    return {
        "schema_version": ATIF_SCHEMA_VERSION,
        "session_id": session_id,
        "agent": {
            "name": "voidcode",
            "model_name": model_name,
        },
        "steps": steps,
        "final_metrics": {
            "total_prompt_tokens": total_in,
            "total_completion_tokens": total_out,
            "total_cached_tokens": total_cache,
            "total_cost_usd": total_cost,
            "total_steps": len(steps),
        },
    }


def export_atif_trajectory(db_path: Path | str, session_id: str, out_path: Path | str | None = None, *, model_name: str = "") -> dict[str, Any]:
    """Read one session's events strictly read-only from ``voidcode.db`` and export ATIF JSON."""
    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"session database does not exist: {resolved}")
    uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        rows = conn.execute(
            """
            SELECT sequence, event_type, payload_json
            FROM session_events
            WHERE session_id = ?
              AND event_type IN ('core.user_message', 'core.model_turn', 'core.tool_completed')
            ORDER BY sequence
            """,
            (session_id,),
        ).fetchall()
    finally:
        conn.close()
    parsed: list[tuple[int, str, Mapping[str, object]]] = []
    for seq, event_type, raw_payload in rows:
        loaded = json.loads(str(raw_payload))
        if isinstance(loaded, dict):
            parsed.append((int(seq), str(event_type), loaded))
    trajectory = session_events_to_atif(session_id, parsed, model_name=model_name)
    if out_path is not None:
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(trajectory, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return trajectory


def build_harbor_agent_class() -> type[Any]:
    """Return a Harbor ``BaseInstalledAgent`` subclass when ``harbor`` is installed."""
    try:
        harbor_base = importlib.import_module("harbor.agents.installed.base")
    except ImportError as exc:
        raise RuntimeError(
            "Harbor is not installed. Install it with `uv tool install harbor` or `uv pip install harbor` before running `harbor run`."
        ) from exc
    base_agent_cls: type[Any] = harbor_base.BaseInstalledAgent
    with_prompt_template: Any = harbor_base.with_prompt_template

    class VoidCodeHarborAgent(base_agent_cls):
        @staticmethod
        def name() -> str:
            return "voidcode"

        def _config(self) -> HarborAgentConfig:
            model_name = getattr(self, "model_name", None) or ""
            return HarborAgentConfig(model=str(model_name))

        async def install(self, environment: Any) -> None:
            cfg = self._config()
            await self.exec_as_agent(environment, command=build_install_command(cfg))

        @with_prompt_template
        async def run(self, instruction: str, environment: Any, context: Any) -> None:
            del context
            cfg = self._config()
            toml_text = build_voidcode_config_toml(cfg)
            await self.exec_as_agent(
                environment,
                command=f"cat > voidcode.toml <<'EOF'\n{toml_text}EOF",
            )
            await self.exec_as_agent(
                environment,
                command=build_run_command(instruction, cfg, trajectory_path="/tmp/voidcode-trajectory.json"),
            )

    return VoidCodeHarborAgent
