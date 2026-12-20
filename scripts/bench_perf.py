"""Repeat isolated, offline VoidCode workloads and compare their wall-clock medians."""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from functools import partial
from pathlib import Path
from typing import TypedDict

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKER = Path(__file__).with_name("perf_workloads.py").resolve()
DEFAULT_GROUPS = ("cli", "core", "files", "runtime")
# Bump when changes to the fixture or timing boundaries invalidate old samples.
SUITE_VERSION = 1
type Samples = dict[str, list[float]]


class Summary(TypedDict):
    median_ms: dict[str, float]
    p95_ms: dict[str, float | None]
    change_percent: dict[str, float]


def _environment(home: Path, checkout: Path = REPO_ROOT) -> dict[str, str]:
    # Never read a user's credential store, per-project env file, or plugin configuration.
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT") if k in os.environ}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        XDG_STATE_HOME=str(home / "state"),
        XDG_CONFIG_HOME=str(home / "config"),
        XDG_CACHE_HOME=str(home / "cache"),
        PYTHONPATH=str(checkout / "src"),
        PYTHONHASHSEED="0",
        PYTHONUTF8="1",
        NO_COLOR="1",
    )
    return env


def _run(root: Path, env: dict[str, str], args: tuple[str, ...], profile: Path | None = None) -> tuple[float, str]:
    command = [sys.executable, "-X", "utf8"]
    if profile is not None:
        command.extend(("-m", "cProfile", "-o", str(profile)))
    command.extend(args)
    start = time.perf_counter_ns()
    result = subprocess.run(command, cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=120)
    elapsed = (time.perf_counter_ns() - start) / 1_000_000
    if result.returncode:
        raise RuntimeError(f"{' '.join(args)} exited {result.returncode}\n{result.stderr or result.stdout}")
    return elapsed, result.stdout


def _timings(value: object) -> dict[str, float]:
    if not isinstance(value, dict) or not value:
        raise ValueError("Expected a nonempty timing map")
    times: dict[str, float] = {}
    for name, ms in value.items():
        if not isinstance(name, str) or type(ms) not in (float, int) or not math.isfinite(ms) or ms <= 0:
            raise ValueError(f"Invalid timing for {name!r}")
        times[name] = float(ms)
    return times


def _sample(group: str, profile_dir: Path | None = None, *, checkout: Path = REPO_ROOT) -> dict[str, float]:
    with tempfile.TemporaryDirectory(prefix="voidcode-perf-") as directory:
        root = Path(directory)
        (root / "home").mkdir()
        run = partial(_run, root, _environment(root / "home", checkout))
        if group != "cli":
            profile = profile_dir / f"{group}.prof" if profile_dir else None
            _, output = run((str(WORKER), group), profile)
            return _timings(json.loads(output))

        # Time complete commands, including interpreter startup, rendering and teardown.
        workspace = root / "workspace"
        workspace.mkdir()
        cli = ("-m", "voidcode", "--workspace", str(workspace), "--state-dir", str(root / "state"))
        python, _ = run(("-c", "pass"))
        help_ms, help_text = run((*cli, "--help"), profile_dir / "help.prof" if profile_dir else None)
        catalog_ms, catalog = run((*cli, "rpc", "catalog"), profile_dir / "catalog.prof" if profile_dir else None)
        if "usage: voidcode" not in help_text or not any(row["name"] == "help" for row in json.loads(catalog)["commands"]):
            raise RuntimeError("CLI help or command catalog is incomplete")
        return {"python": python, "help": help_ms, "catalog": catalog_ms}


def _baseline(path: Path) -> dict[str, float]:
    saved = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(saved, dict) or saved.get("suite_version") != SUITE_VERSION:
        raise ValueError("Incompatible benchmark suite. Capture a new baseline with this script.")
    return _timings(saved.get("median_ms"))


def _collect(groups: tuple[str, ...], *, repeat: int, warmup: int, baseline_root: Path | None, progress: bool) -> tuple[Samples, Samples]:
    current: Samples = {}
    reference: Samples = {}
    runs = [(REPO_ROOT, current)]
    if baseline_root is not None:
        baseline_root = baseline_root.resolve()
        package = baseline_root / "src" / "voidcode"
        if not (package / "__init__.py").is_file() or package.samefile(REPO_ROOT / "src" / "voidcode"):
            raise ValueError("--baseline-root must point to a separate VoidCode source checkout")
        runs.append((baseline_root, reference))

    for group in groups:
        for i in range(warmup + repeat):
            if progress:
                print(f"\r{group:10} {i + 1}/{warmup + repeat}", end="", file=sys.stderr, flush=True)
            # Alternate which checkout starts each pair to distribute timing drift.
            for checkout, samples in runs if i % 2 == 0 else reversed(runs):
                times = _sample(group, checkout=checkout)
                if i >= warmup:
                    for name, elapsed in times.items():
                        samples.setdefault(f"{group}.{name}", []).append(elapsed)
        if progress:
            print(file=sys.stderr)
    if any(len(values) != repeat for _, samples in runs for values in samples.values()):
        raise ValueError("Inconsistent metrics across repetitions")
    if baseline_root is not None and reference.keys() != current.keys():
        raise ValueError("Inconsistent metrics across checkouts")
    return current, reference


def _summary(samples: Samples, baseline: dict[str, float] | None) -> Summary:
    medians = {name: statistics.median(values) for name, values in samples.items()}
    if baseline is not None and (missing := medians.keys() - baseline.keys()):
        raise ValueError(f"Baseline lacks metrics: {', '.join(sorted(missing))}")
    changes = {} if baseline is None else {name: 100 * (value - baseline[name]) / baseline[name] for name, value in medians.items()}
    return {
        "median_ms": medians,
        "p95_ms": {name: sorted(values)[math.ceil(0.95 * len(values)) - 1] if len(values) >= 20 else None for name, values in samples.items()},
        "change_percent": changes,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--group",
        action="append",
        choices=(*DEFAULT_GROUPS, "history", "history-usage"),
        help="Repeat to select several groups. Both 50-turn history workloads are opt-in.",
    )
    parser.add_argument("--repeat", type=int, default=7, help="Recorded samples per group (default 7, use at least 20 for p95).")
    parser.add_argument("--warmup", type=int, default=1, help="Discarded samples per group (default 1).")
    parser.add_argument("--json", action="store_true", help="Print only the machine-readable report.")
    parser.add_argument("--output", type=Path, help="Save the report, including raw samples.")
    comparison = parser.add_mutually_exclusive_group()
    comparison.add_argument("--baseline", type=Path, help="Compare with medians in a previous report.")
    comparison.add_argument("--baseline-root", type=Path, help="Alternate samples with the source in another trusted checkout.")
    parser.add_argument("--fail-above", type=float, metavar="PERCENT", help="Exit 1 for median slowdowns above this percentage.")
    parser.add_argument("--profile", type=Path, metavar="DIR", help="Save cProfile data from an extra, untimed pass.")
    args = parser.parse_args(argv)
    if args.repeat < 1 or args.warmup < 0:
        parser.error("--repeat must be positive and --warmup must be nonnegative")
    if args.fail_above is not None and (not (args.baseline or args.baseline_root) or not math.isfinite(args.fail_above) or args.fail_above < 0):
        parser.error("--fail-above requires a baseline and a finite nonnegative percentage")
    if args.output and args.baseline and args.output.resolve() == args.baseline.resolve():
        parser.error("--output must not overwrite --baseline")

    groups = tuple(dict.fromkeys(args.group or DEFAULT_GROUPS))
    try:
        baseline = _baseline(args.baseline) if args.baseline else None
        samples, reference = _collect(
            groups, repeat=args.repeat, warmup=args.warmup, baseline_root=args.baseline_root, progress=not args.json and sys.stderr.isatty()
        )
        reference_summary = _summary(reference, None) if reference else None
        if reference_summary:
            baseline = reference_summary["median_ms"]
        summary = _summary(samples, baseline)
        report = {
            "suite_version": SUITE_VERSION,
            "environment": {
                "python": platform.python_version(),
                "implementation": platform.python_implementation(),
                "platform": platform.platform(),
                "machine": platform.machine(),
                "cpus": os.process_cpu_count(),
            },
            "groups": groups,
            "repeat": args.repeat,
            "warmup": args.warmup,
            "samples_ms": samples,
            **summary,
        }
        if reference_summary:
            report["baseline"] = {"samples_ms": reference, **reference_summary}
        if args.profile:
            args.profile.mkdir(parents=True, exist_ok=True)
            for group in groups:
                _sample(group, args.profile.resolve())
        encoded = json.dumps(report, indent=2, allow_nan=False)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(encoded + "\n", encoding="utf-8")
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))

    changes = summary["change_percent"]
    if args.json:
        print(encoded)
    else:
        print(f"VoidCode   Python {platform.python_version()}   {args.repeat} samples   {args.warmup} warmup")
        comparison_header = f" {'Base ms':>11} {'vs baseline':>13}" if baseline else ""
        print(f"{'Workload':32} {'Median ms':>11} {'p95 ms':>11}{comparison_header}")
        for name, median in summary["median_ms"].items():
            p95 = summary["p95_ms"][name]
            tail = f"{p95:.3f}" if p95 is not None else "-"
            delta = f" {baseline[name]:11.3f} {changes[name]:+12.1f}%" if baseline else ""
            print(f"{name:32} {median:11.3f} {tail:>11}{delta}")
    return int(args.fail_above is not None and any(change > args.fail_above for change in changes.values()))


if __name__ == "__main__":
    raise SystemExit(main())
