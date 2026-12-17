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


def test_json_baseline_discards_warmup_and_compares_medians(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    samples = iter((999, 10, 100, 11, 12, 10, 9))
    monkeypatch.setattr(bench_perf, "_sample", lambda group: {"test": next(samples)})
    baseline = tmp_path / "perf.json"
    args = ["--group", "files", "--json", "--repeat", "3"]
    assert bench_perf.main([*args, "--output", str(baseline)]) == 0
    saved = json.loads(baseline.read_text(encoding="utf-8"))
    assert saved == json.loads(capsys.readouterr().out)
    assert saved["samples_ms"] == {"files.test": [10, 100, 11]}
    assert saved["p95_ms"] == {"files.test": None}
    assert bench_perf.main([*args, "--warmup", "0", "--baseline", str(baseline)]) == 0
    assert json.loads(capsys.readouterr().out)["change_percent"]["files.test"] == pytest.approx(-100 / 11)


def test_p95_and_opt_in_regression_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stats = bench_perf._summary({"ms": list(range(20, 0, -1))}, None)
    assert stats["p95_ms"] == {"ms": 19}
    baseline = tmp_path / "perf.json"
    baseline.write_text(json.dumps({"suite_version": bench_perf.SUITE_VERSION, "median_ms": {"files.test": 100}}), encoding="utf-8")
    args = ["--group", "files", "--warmup", "0", "--repeat", "1", "--baseline", str(baseline), "--fail-above", "10"]
    monkeypatch.setattr(bench_perf, "_sample", lambda group: {"test": 110.0})
    assert bench_perf.main(args) == 0
    monkeypatch.setattr(bench_perf, "_sample", lambda group: {"test": 111.0})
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
