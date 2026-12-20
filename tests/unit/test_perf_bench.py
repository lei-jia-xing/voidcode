"""Repeatable offline performance measurements and baseline comparison."""

import json
from pathlib import Path

import pytest

from scripts import bench_perf


def test_core_sample_uses_private_home_and_runs_two_real_read_turns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-benchmark-credential")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "wrong-checkout"))
    env = bench_perf._environment(tmp_path / "fixture")
    assert "OPENAI_API_KEY" not in env
    assert env["PYTHONPATH"] == str(bench_perf.REPO_ROOT / "src")
    times = bench_perf._sample("core")
    assert {"open_fresh", "first_read_turn", "next_read_turn", "close", "reopen"} <= times.keys()
    assert not (tmp_path / "voidcode").exists()


@pytest.mark.parametrize("group", ["history", "history-usage"])
def test_opt_in_history_workload_checks_fifty_turns_in_one_session(group: str) -> None:
    assert group not in bench_perf.DEFAULT_GROUPS
    times = bench_perf._sample(group)
    assert list(times) == ["turns_01_10", "turns_11_20", "turns_21_30", "turns_31_40", "turns_41_50"]
    assert all(ms > 0 for ms in times.values())


def test_json_baseline_discards_warmup_and_compares_medians(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    samples = iter((999, 10, 100, 11, 12, 10, 9))
    monkeypatch.setattr(bench_perf, "_sample", lambda group, *, checkout: {"test": next(samples)})
    baseline = tmp_path / "perf.json"
    args = ["--group", "files", "--json", "--repeat", "3"]
    assert bench_perf.main([*args, "--output", str(baseline)]) == 0
    saved = json.loads(baseline.read_text(encoding="utf-8"))
    assert saved == json.loads(capsys.readouterr().out)
    assert saved["samples_ms"] == {"files.test": [10, 100, 11]}
    assert saved["p95_ms"] == {"files.test": None}
    assert bench_perf.main([*args, "--warmup", "0", "--baseline", str(baseline)]) == 0
    assert json.loads(capsys.readouterr().out)["change_percent"]["files.test"] == pytest.approx(-100 / 11)


def test_checkout_comparison_alternates_order_and_discards_both_warmups(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    package = tmp_path / "src" / "voidcode"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    assert bench_perf._environment(tmp_path / "home", tmp_path)["PYTHONPATH"] == str(tmp_path / "src")
    order: list[Path] = []
    times = iter((999, 888, 10, 15, 13, 10))

    def sample(group: str, *, checkout: Path) -> dict[str, float]:
        assert group == "files"
        order.append(checkout)
        return {"test": next(times)}

    monkeypatch.setattr(bench_perf, "_sample", sample)
    args = ["--group", "files", "--repeat", "2", "--baseline-root", str(tmp_path), "--json", "--fail-above", "30"]
    assert bench_perf.main(args) == 1
    report = json.loads(capsys.readouterr().out)
    current = bench_perf.REPO_ROOT
    assert order == [current, tmp_path, tmp_path, current, current, tmp_path]
    assert report["samples_ms"] == {"files.test": [15, 13]}
    assert report["baseline"]["samples_ms"] == {"files.test": [10, 10]}
    assert report["baseline"]["median_ms"] == {"files.test": 10}
    assert report["change_percent"] == {"files.test": 40}


def test_baseline_checkout_must_be_a_distinct_source_tree(tmp_path: Path) -> None:
    for checkout in (tmp_path, bench_perf.REPO_ROOT):
        with pytest.raises(ValueError, match="separate VoidCode source"):
            bench_perf._collect(("cli",), repeat=1, warmup=0, baseline_root=checkout, progress=False)


def test_p95_and_opt_in_regression_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stats = bench_perf._summary({"ms": list(range(20, 0, -1))}, None)
    assert stats["p95_ms"] == {"ms": 19}
    baseline = tmp_path / "perf.json"
    baseline.write_text(json.dumps({"suite_version": bench_perf.SUITE_VERSION, "median_ms": {"files.test": 100}}), encoding="utf-8")
    args = ["--group", "files", "--warmup", "0", "--repeat", "1", "--baseline", str(baseline), "--fail-above", "10"]
    monkeypatch.setattr(bench_perf, "_sample", lambda group, *, checkout: {"test": 110.0})
    assert bench_perf.main(args) == 0
    monkeypatch.setattr(bench_perf, "_sample", lambda group, *, checkout: {"test": 111.0})
    assert bench_perf.main([*args, "--json"]) == 1


@pytest.mark.parametrize("value", [True, 0, -1, "5", float("nan"), float("inf")])
def test_invalid_baseline_timings_are_not_treated_as_measurements(value: object) -> None:
    with pytest.raises(ValueError, match="Invalid timing"):
        bench_perf._timings({"cli.help": value})


def test_incompatible_or_missing_baseline_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "legacy.json"
    path.write_text('{"cold_boot":{"import_cli_ms":1}}', encoding="utf-8")
    with pytest.raises(ValueError, match="Incompatible"):
        bench_perf._baseline(path)
    with pytest.raises(ValueError, match="lacks metrics"):
        bench_perf._summary({"files.glob": [1.0]}, {"cli.help": 1.0})
