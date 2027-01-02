# ----------------------------------------------------------------------------------------------
# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.
# ----------------------------------------------------------------------------------------------

"""``waggle bench``: two programs run in turns and compared, and every reason to stop.

Most tests run a stand-in that saves a session with the times it is told, so nothing here depends on
how fast the machine is."""

from __future__ import annotations

import json
import os
import re
import signal
import sys
from pathlib import Path

import pytest
from waggle.cli import main

STAND_IN = '''
import json, os, sys
from pathlib import Path

name, times, *flags = sys.argv[1:]
log = Path(__file__).with_name("log")
runs = log.read_text().split() if log.exists() else []
nth = runs.count(name)  # 0 is the warm-up
log.write_text(" ".join([*runs, name]))
print("hello from", name)
if f"fail{nth}" in flags:
    sys.exit("out of cheese")
if f"interrupt{nth}" in flags:
    import signal
    os.kill(os.getppid(), signal.SIGINT)
    import time
    time.sleep(30)
if "silent" in flags:
    sys.exit()
times = [float(t) for t in times.split(",")]
ms = times[nth % len(times)]
power = "battery" if f"battery{nth}" in flags else "ac"
meta = {"hostname": "air", "executable": name, "start_time": f"2026-12-25T10:{len(runs):02}:00",
        "conditions": {"power": {"start": "ac", "end": power, "changes": [] if power == "ac" else [[0.5, power]]}, "duration_s": ms / 1000}}
zone = {"name": "gemm", "call_count": 1, "exclusive_ms": ms, "inclusive_ms": ms, "children": []}
session = {"format": "waggle-session", "version": 1, "label": name, "meta": meta, "threads": {"0": {"name": "main", "children": [zone]}},
           "extensions": {"environment": {k: v for k, v in os.environ.items() if k.startswith("WAGGLE_")}}}
for flag in flags:
    if flag.startswith("bench="):
        # Its own choice of calls, unless there is a plan: different in every run, as real ones are.
        plan = os.environ.get("WAGGLE_BENCH_PLAN")
        fixed = {line.split(" ", 3)[3]: line.split(" ")[:3] for line in Path(plan).read_text().splitlines()} if plan else {}
        session["extensions"]["benchmarks"] = [
            dict(zip(("warmup", "calls", "batches"), map(int, fixed.get(b, (2, 100 + len(runs), 10)))), name=b, ns=ms, min_ns=ms, max_ns=ms)
            for b in flag[6:].split(",")]
if "samples" in flags:
    session["extensions"]["cpu"] = {"sampling": {"rate_hz": 1000}}
Path(os.environ["WAGGLE_SAVE"]).write_text(json.dumps({"sessions": [session] * (2 if "twice" in flags else 1)}))
'''


@pytest.fixture
def bench(tmp_path, capsys, monkeypatch):
    """Run ``waggle bench`` on two stand-ins, each given as its times and flags."""
    for name in [n for n in os.environ if n.startswith("WAGGLE_")]:
        monkeypatch.delenv(name)
    script = tmp_path / "program.py"
    script.write_text(STAND_IN)

    def call(a, b, *options):
        code = main(["bench", *(f'"{sys.executable}" "{script}" {name} {rest}' for name, rest in (("old", a), ("new", b))), *options])
        return code, *capsys.readouterr()

    call.runs = lambda: (tmp_path / "log").read_text().split()
    return call


def test_a_slower_program_is_marked_and_the_order_swaps_each_round(bench):
    code, out, err = bench("100,101,102", "120,121,122", "--rounds", "4", "--format", "json")
    assert code == 0
    (row,) = json.loads(out)
    assert row["name"] == "gemm" and row["significant"]
    # The first run of each is not counted, though it is one of the times.
    assert row["delta_pct"] == pytest.approx(100 * 20 / 101)
    assert bench.runs() == ["old", "new"] + ["old", "new", "new", "old"] * 2
    assert re.search(r"^4 rounds, about \d+ s$", err, re.M) and re.search(r"^round 4 of 4: A \d+\.\d\d s, B \d+\.\d\d s$", err, re.M)


def test_two_programs_alike_are_not_marked(bench):
    code, out, _ = bench("100,103,101,102", "102,100,103,101")
    assert code == 0
    assert "7 runs, interleaved with A's" in out
    assert "%*" not in out


def test_the_first_run_does_not_count(bench):
    _, out, _ = bench("900,100,101", "100,101,100", "--rounds", "2", "--format", "json")
    assert json.loads(out)[0]["a_max_ms"] == 101


def test_a_check_can_fail(bench):
    code, _, err = bench("100", "120", "--rounds", "2", "--fail-above", "10")
    assert code == 1
    assert "gemm (+20.0%)" in err


def test_the_same_command_twice_is_said_to_be_noise(tmp_path, capsys):
    script = tmp_path / "program.py"
    script.write_text(STAND_IN)
    command = f'"{sys.executable}" "{script}" old 100'
    main(["bench", command, command, "--rounds", "2"])
    assert "A and B are the same command, so what is marked below is noise." in capsys.readouterr().out


def test_battery_at_the_start_stops_it_unless_allowed(bench):
    with pytest.raises(SystemExit, match="on battery, where timings mislead"):
        bench("100 battery0", "100")
    assert bench.runs() == ["old"]
    code, _, _ = bench("100 battery2", "100", "--rounds", "2", "--on-battery")
    assert code == 0


def test_battery_later_on_leaves_the_rounds_before_it(bench):
    code, out, err = bench("100", "120 battery3", "--rounds", "5")
    assert code == 1
    assert "Stopped in round 3: the machine is on battery" in err
    assert "Comparing the 2 complete rounds." in err
    assert "2 runs" in out and "may not be comparable" not in out


@pytest.mark.parametrize("times", ["fail0", "fail2"])
def test_a_program_that_fails_shows_what_it_said(bench, times):
    with pytest.raises(SystemExit) as stopped:
        bench("100", f"100 {times}")
    assert "exited with 1" in str(stopped.value)
    assert "hello from new" in str(stopped.value) and "out of cheese" in str(stopped.value)


def test_a_program_without_a_session_stops_it(bench):
    with pytest.raises(SystemExit, match=r"^B: .*saved no session"):
        bench("100", "100 silent")
    with pytest.raises(SystemExit, match="saved 2 sessions"):
        bench("100 twice", "100")


def test_a_program_that_is_not_there():
    with pytest.raises(SystemExit, match="A: cannot run 'no-such-program'"):
        main(["bench", "no-such-program", "other"])


@pytest.mark.skipif(os.name == "nt", reason="Windows sends no SIGINT to one process")
def test_ctrl_c_compares_the_complete_rounds(bench):
    # A shell starts a job in the background with the signal ignored, and Python leaves it so.
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        code, out, err = bench("100", "120 interrupt3")
    finally:
        signal.signal(signal.SIGINT, before)
    assert code == 130
    assert "Interrupted." in err and "Comparing the 2 complete rounds." in err
    assert "gemm" in out


def test_the_sessions_can_be_kept_and_compared_again(bench, tmp_path, capsys):
    prefix = tmp_path / "dot"
    _, out, _ = bench("100", "120", "--rounds", "3", "--save", str(prefix), "--format", "csv")
    files = [f"{prefix}-a.json", f"{prefix}-b.json"]
    assert main(["diff", *files, "--runs", "--format", "csv"]) == 0
    assert capsys.readouterr().out == out
    with pytest.raises(SystemExit, match="exists; name another --save"):
        bench("100", "120", "--save", str(prefix))


def test_what_the_programs_are_run_with(bench, tmp_path, monkeypatch):
    """No report in the working directory for each run, and samples where functions are asked for."""

    def environment(*options):
        prefix = tmp_path / f"run{len(list(tmp_path.iterdir()))}"
        bench("100 samples", "100 samples", "--rounds", "2", "--save", str(prefix), *options)
        return json.loads((tmp_path / f"{prefix.name}-a.json").read_text())["sessions"][0]["extensions"]["environment"]

    plain = environment()
    assert plain["WAGGLE_REPORT"] == "0" and "WAGGLE_SOURCES" not in plain
    assert environment("--functions")["WAGGLE_SOURCES"] == "sampling"
    monkeypatch.setenv("WAGGLE_REPORT", "1")
    assert environment()["WAGGLE_REPORT"] == "1"


def test_every_run_makes_the_calls_the_first_program_chose(bench, tmp_path):
    prefix = tmp_path / "kept"
    _, out, _ = bench("100 bench=dot,axpy", "120 bench=dot,axpy,new", "--rounds", "2", "--save", str(prefix), "--format", "json")
    assert [(row["name"], row["b_ns"]) for row in json.loads(out)] == [("dot", 120), ("axpy", 120)]
    calls = [
        {b["name"]: b["calls"] for b in session["extensions"]["benchmarks"]}
        for side in "ab"
        for session in json.loads((tmp_path / f"kept-{side}.json").read_text())["sessions"]
    ]
    # A's warm-up was the first run of all, B's the second.
    assert calls == [{"dot": 100, "axpy": 100}] * 2 + [{"dot": 100, "axpy": 100, "new": 101}] * 2


def test_different_benchmarks_are_noticed_before_the_rounds(bench):
    with pytest.raises(SystemExit, match="the same benchmarks"):
        bench("100 samples bench=dot", "100 samples bench=dot,new", "--functions")
    assert bench.runs() == ["old", "new"]


def test_missing_samples_are_noticed_before_the_rounds(bench):
    with pytest.raises(SystemExit, match="--functions needs samples"):
        bench("100", "100", "--functions")
    assert bench.runs() == ["old", "new"]


@pytest.mark.parametrize("options", [["--rounds", "1"], ["--zone", "gemm"], ["--functions", "--cpu"], ["--save", "no/such/place"]])
def test_what_cannot_work_is_refused_before_anything_runs(bench, options):
    with pytest.raises(SystemExit):
        bench("100", "100", *options)
    with pytest.raises(FileNotFoundError):
        bench.runs()


def test_real_programs(tmp_path, capsys, monkeypatch):
    """The whole way, with Waggle's own collector: one program sleeps several times as long."""
    core = pytest.importorskip("waggle._core", reason="waggle._core is not built (WAGGLE_BUILD_PYTHON=OFF)")
    for name in [n for n in os.environ if n.startswith("WAGGLE_")]:
        monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(Path(core.__file__).resolve().parents[1]))
    script = tmp_path / "sleeper.py"
    script.write_text("import sys, time, waggle\nwith waggle.Zone('sleep'):\n    time.sleep(float(sys.argv[1]))\n")
    commands = [f'"{sys.executable}" "{script}" {seconds}' for seconds in ("0.02", "0.2")]
    assert main(["bench", *commands, "--rounds", "2", "--on-battery", "--format", "json"]) == 0
    (row,) = [r for r in json.loads(capsys.readouterr().out) if r["name"] == "sleep"]
    assert row["significant"] and row["a_ms"] >= 20 and row["b_ms"] >= 200
    assert not (tmp_path / "profile.txt").exists()
