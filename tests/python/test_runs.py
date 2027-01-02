# ----------------------------------------------------------------------------------------------
# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.
# ----------------------------------------------------------------------------------------------

"""``waggle diff --runs``: which changes between two sets of runs are marked, in the times and in
the CPU section."""

from __future__ import annotations

import csv
import io
import json
import random

import pytest
from waggle.analysis import RunsRow, chance_of_separation, separated
from waggle.cli import main

QUIET = {
    "power": {"start": "ac", "end": "ac", "changes": []},
    "low_power_mode": False,
    "thermal": {"start": "nominal", "end": "nominal", "worst": "nominal"},
    "other_cpu": 0.4,
    "duration_s": 48.2,
    "cores": {"logical": 10},
    "env": {},
}


def run(minute, conditions=None, *, commit="a" * 40, settings=None, **zones):
    """A session started at @p minute whose zones took the given milliseconds, one or a list per thread."""
    threads: dict[str, dict] = {}
    for name, times in zones.items():
        for i, ms in enumerate(times if isinstance(times, list) else [times]):
            node = {"name": name, "call_count": 1, "exclusive_ms": ms, "inclusive_ms": ms, "children": []}
            threads.setdefault(str(i), {"name": f"t{i}", "children": []})["children"].append(node)
    client = {"name": "einsums", "git_commit": commit, "git_dirty": False, "build_type": "Release"}
    meta = {"hostname": "air", "executable": "decane", "start_time": f"2026-12-22T10:{minute:02}:00",
            "clients": [client], "conditions": QUIET | (conditions or {})}  # fmt: skip
    return {"format": "waggle-session", "version": 1, "label": "decane", "meta": meta, "threads": threads,
            "extensions": {"einsums.settings": settings} if settings else {}}  # fmt: skip


def interleaved(a_ms, b_ms, zone="gemm"):
    """Runs of A and B in turn, with the times given."""
    return [run(2 * i, **{zone: ms}) for i, ms in enumerate(a_ms)], [run(2 * i + 1, **{zone: ms}) for i, ms in enumerate(b_ms)]


@pytest.fixture
def diff(tmp_path, capsys):
    """Run ``waggle diff --runs`` on two lists of sessions; its exit code, output and errors."""

    def call(a, b, *options):
        paths = [tmp_path / "a.json", tmp_path / "b.json"]
        for path, sessions in zip(paths, (a, b)):
            path.write_text(json.dumps({"sessions": sessions}))
        code = main(["diff", *map(str, paths), "--runs", *options])
        return code, *capsys.readouterr()

    return call


@pytest.fixture
def rows(diff):
    """The compared zones by name."""
    return lambda a, b, *options: {r["name"]: r for r in json.loads(diff(a, b, "--format", "json", *options)[1])}


@pytest.mark.parametrize(
    ("a", "b", "marked"),
    [
        ([10.0, 10.2, 10.4], [9.0, 9.1, 9.9], True),  # every B below every A
        ([10.0, 10.2, 10.4], [10.5, 10.6, 11.0], True),  # every B above
        ([10.0, 10.2, 10.4], [9.0, 9.1, 10.1], False),  # one overlap
        ([10.0, 10.2, 10.4], [9.0, 9.1, 10.0], False),  # a tie is no separation
        ([10.0, 10.01, 10.02], [10.03, 10.04, 10.05], False),  # separate, but under 1%
        ([0.1, 0.1, 0.1], [0.5, 0.5, 0.5], False),  # under --min-ms on both sides
        ([0.5, 0.5, 0.5], [1.5, 1.5, 1.5], True),  # over it on one
        ([10.0], [5.0, 5.0, 5.0], False),  # one run measures no noise
        ([10.0], [5.0], False),
        ([9.01e3, 6.63e3, 6.67e3], [6.52e3, 6.15e3, 6.23e3], True),  # a cold first run, as F12's was
    ],
)
def test_a_change_is_marked_when_the_runs_separate_and_it_matters(rows, a, b, marked):
    assert rows(*interleaved(a, b))["gemm"]["significant"] is marked


def test_a_cold_first_run_moves_neither_the_median_nor_the_verdict(rows):
    row = rows(*interleaved([9010.0, 6630.0, 6670.0], [6520.0, 6150.0, 6230.0]))["gemm"]
    assert (row["a_ms"], row["a_min_ms"], row["a_max_ms"]) == (6670.0, 6630.0, 9010.0)
    assert row["b_ms"] == 6230.0 and row["delta_pct"] == pytest.approx(-6.6, abs=0.01)


def test_a_zone_missing_from_a_run_took_no_time_in_it(rows, diff):
    a = [run(0, gemm=5.0, sort=4.0), run(2, gemm=5.0), run(4, gemm=5.0, sort=4.0)]
    b = [run(1, gemm=5.0, sort=8.0, new=3.0), run(3, gemm=5.0, sort=8.0, new=3.0), run(5, gemm=5.0, sort=8.0, new=3.0)]
    found = rows(a, b)
    assert found["sort"]["a_min_ms"] == 0.0 and found["sort"]["a_ms"] == 4.0 and found["sort"]["significant"]
    # A zone only one side has is a change, but no percentage says how large.
    assert found["new"]["significant"] and found["new"]["delta_pct"] is None
    code, _, err = diff(a, b, "--fail-above", "10")
    assert code == 1 and "sort (+100.0%)" in err and "new" not in err


def test_a_run_counts_a_zone_over_all_its_threads(rows):
    a = [run(i, gemm=[2.0, 3.0]) for i in (0, 2)]
    b = [run(i, gemm=[4.0, 6.0]) for i in (1, 3)]
    assert (rows(a, b)["gemm"]["a_ms"], rows(a, b)["gemm"]["b_ms"]) == (5.0, 10.0)


@pytest.mark.parametrize(("runs", "chance"), [(2, 0.333), (3, 0.1), (4, 0.0286), (5, 0.00794), (7, 0.000583)])
def test_the_chance_of_a_false_mark_is_the_one_the_guide_gives(runs, chance):
    assert chance_of_separation(runs, runs) == pytest.approx(chance, rel=0.01)


@pytest.mark.parametrize(("runs_a", "runs_b"), [(2, 2), (3, 3), (4, 4), (2, 5)])
def test_runs_of_one_program_separate_as_often_as_said(runs_a, runs_b):
    rng = random.Random(20261223)
    draws = 20000
    # Wide and skewed, as times are, so that the 1% floor removes next to none.
    rows = [RunsRow("z", *([rng.lognormvariate(3, 0.5) for _ in range(n)] for n in (runs_a, runs_b))) for _ in range(draws)]
    chance = chance_of_separation(runs_a, runs_b)
    sigma = (chance * (1 - chance) / draws) ** 0.5
    assert sum(separated(r.a, r.b) for r in rows) / draws == pytest.approx(chance, abs=4 * sigma)
    assert sum(r.marked(1.0) for r in rows) / draws == pytest.approx(chance, abs=0.02 * chance + 4 * sigma)


def test_the_text_gives_medians_ranges_and_the_chance_figure(diff):
    a = [run(2 * i, gemm=ms, tiny=0.01) for i, ms in enumerate((418.2, 411.0, 429.3))]
    b = [run(2 * i + 1, gemm=ms, tiny=0.01) for i, ms in enumerate((184.1, 181.3, 190.2))]
    code, out, err = diff(a, b)
    lines = out.splitlines()
    assert code == 0 and err == ""
    assert lines[0].endswith("a.json, 3 runs") and lines[1].endswith("b.json, 3 runs, interleaved with A's")
    assert "1 zone(s) of at least 1 ms compared; chance alone would mark up to about 0.1 of them." in lines
    assert "-56.0%*    418.2 (411.0-429.3)    184.1 (181.3-190.2)  gemm" in lines
    assert "every run of one side beats every run of the other" in lines[-1]
    # No mark, no explanation of one.
    assert "beats" not in diff(*interleaved([5.0, 6.0], [5.5, 6.5]))[1]


def test_a_single_run_is_compared_without_marks_and_cannot_pass_a_check(diff):
    code, out, _ = diff(*interleaved([10.0], [20.0, 20.0]))
    assert code == 0 and "none is marked, as a single run has no measure of noise" in out and "+100.0%" in out and "*" not in out
    with pytest.raises(SystemExit, match="at least two runs on each side; only one in A"):
        diff(*interleaved([10.0], [20.0, 20.0]), "--fail-above", "5")


def test_fail_above_takes_only_marked_growth(diff):
    grew = interleaved([10.0, 10.1, 10.2], [12.0, 12.1, 12.2])
    assert diff(*grew, "--fail-above", "10")[0] == 1
    assert diff(*grew, "--fail-above", "30")[0] == 0
    overlapping = interleaved([10.0, 10.1, 12.1], [12.0, 12.1, 12.2])
    assert diff(*overlapping, "--fail-above", "10")[0] == 0
    faster = interleaved([12.0, 12.1, 12.2], [10.0, 10.1, 10.2])
    assert diff(*faster, "--fail-above", "10")[0] == 0


def test_runs_that_did_not_take_turns_are_pointed_out(diff):
    first = [run(i, gemm=5.0) for i in range(3)]
    second = [run(10 + i, gemm=5.0) for i in range(3)]
    code, out, _ = diff(first, second, "--strict")
    assert code == 0 and "Every A run came before every B run" in out and "interleaved with" not in out
    assert "Every B run came before every A run" in diff(second, first)[1]
    # Nothing is said of an order that is not known.
    first[0]["meta"]["start_time"] = ""
    out = diff(first, second)[1]
    assert "came before" not in out and "interleaved with" not in out


def test_warnings_say_which_runs_they_are_about(diff):
    battery = {"power": {"start": "battery", "end": "battery", "changes": []}}
    unplugged = {"power": {"start": "ac", "end": "battery", "changes": [[21.0, "battery"]]}}
    hot = {"thermal": {"start": "nominal", "end": "heavy", "worst": "heavy"}}
    a = [run(0, battery, gemm=5.0), run(2, battery, gemm=5.0), run(4, battery, gemm=5.0)]
    b = [run(1, {"other_cpu": 3.1}, gemm=5.0), run(3, unplugged | hot, gemm=5.0), run(5, {"other_cpu": 1.5}, gemm=5.0)]
    code, out, _ = diff(a, b, "--strict")
    assert code == 1
    assert out.split("These runs may not be comparable:\n")[1].split("\n\n")[0].splitlines() == [
        "  All 3 runs of A ran on battery",
        "  Run 2 of B went to battery power during the run, after 21 s",
        "  Run 2 of B reached heat level heavy, and other runs stayed nominal",
        "  Runs 1 and 3 of B shared the machine: other programs kept up to 3.1 cores busy (A: up to 0.4)",
    ]


def test_a_side_that_mixes_commits_or_settings_is_warned_of(diff):
    # As when a file from an earlier experiment is appended to.
    a = [run(0, gemm=5.0, commit="c" * 40, settings={"threads": 8}), run(2, gemm=5.0, settings={"threads": 4})]
    b = [run(1, gemm=5.0, settings={"threads": 4}), run(3, gemm=5.0, settings={"threads": 4})]
    code, out, _ = diff(a, b, "--strict")
    assert code == 1
    assert "The runs of A are of different commits of einsums: ccccccccc, aaaaaaaaa" in out
    assert "einsums.settings differs: threads 8, 4 (A) and 4 (B)" in out
    # One commit a side is what a comparison is for.
    code, out, _ = diff([run(i, gemm=5.0, commit="c" * 40) for i in (0, 2)], [run(i, gemm=5.0) for i in (1, 3)], "--strict")
    assert code == 0 and "Commits of einsums: ccccccccc and aaaaaaaaa" in out


def test_csv_and_json_hold_only_the_table(diff):
    sets = interleaved([10.0, 10.1], [12.0, 12.1])
    _, out, err = diff(*sets, "--format", "csv")
    [row] = csv.DictReader(io.StringIO(out))
    assert row["name"] == "gemm" and row["significant"] == "True" and "chance alone" in err


def test_sessions_cannot_be_picked_too(diff):
    with pytest.raises(SystemExit, match="--runs"):
        diff(*interleaved([10.0, 10.1], [12.0, 12.1]), "--sessions", "0", "1")


def test_runs_need_a_file_for_each_side(tmp_path):
    path = tmp_path / "a.json"
    path.write_text(json.dumps({"sessions": [run(0, gemm=5.0), run(1, gemm=5.0)]}))
    with pytest.raises(SystemExit, match="two files"):
        main(["diff", str(path), "--runs"])


# ---- The CPU section -------------------------------------------------------------------------


def counted(minute, ms, *, gflop=1.0, calls=1, own_ms=None, name="gemm", samples=None, blocked=None):
    """A run with one zone of @p ms that did @p gflop billion FLOPs, and with samples if given: how
    many fell in the zone, of 1000; and with blocked, how many looks found its thread blocked."""
    session = run(minute, **{name: ms})
    [node] = session["threads"]["0"]["children"]
    node.update(call_count=calls, exclusive_ms=ms if own_ms is None else own_ms)
    if gflop is not None:
        node["counters"] = {"fp64_flops": {"total": int(gflop * 1e9)}}
    if samples is not None:
        zones = [{"thread": 0, "path": [name], "samples": samples, "addresses": {"0x10": samples}}] if samples else []
        session["extensions"]["cpu"] = {
            "schema": "waggle.cpu/1",
            "sampling": {"event": "cycles", "rate_hz": 997, "threads": 1, "samples": 1000, "lost": 0},
            "zones": zones,
            "no_zone": {"samples": 1000 - samples, "addresses": {"0x99": 1000 - samples}},
        }
        if blocked is not None:
            session["extensions"]["cpu"]["sampling"].update(rate_hz=1000, blocked_samples=blocked)
            if zones and blocked:
                zones[0]["blocked"] = {"samples": blocked, "waits": [["0x70", "0x60", "0x71", blocked]]}
    return session


@pytest.fixture
def figures(diff):
    """The CPU figures by zone and metric."""
    return lambda a, b, *options: {
        (r["name"], r["metric"]): r for r in json.loads(diff(a, b, "--cpu", "--format", "json", *options)[1])
    }


def in_turn(a, b, **common):
    """Runs of A and B in turn, each given as the arguments of counted()."""
    return [counted(2 * i, **common | r) for i, r in enumerate(a)], [counted(2 * i + 1, **common | r) for i, r in enumerate(b)]


def test_a_cpu_figure_has_one_value_a_run_and_is_marked_when_they_separate(figures):
    # A cold first run of A, and still every B run beats every A run: 1 GFLOP in 200 to 400 ms, then in 100 to 125.
    found = figures(*in_turn([{"ms": 400.0}, {"ms": 200.0}, {"ms": 250.0}], [{"ms": 125.0}, {"ms": 100.0}, {"ms": 100.0}], calls=10))
    rate, time = found["gemm", "gflops"], found["gemm", "time_ms"]
    assert (rate["a"], rate["a_min"], rate["a_max"], rate["b"]) == (4.0, 2.5, 5.0, 10.0)
    assert rate["change_pct"] == pytest.approx(150.0) and rate["significant"]
    assert (time["a"], time["b"]) == (25.0, 10.0) and time["significant"]  # per call
    # One overlap withholds the marks, though the calls of a run have no spread.
    found = figures(*in_turn([{"ms": 400.0}, {"ms": 200.0}, {"ms": 250.0}], [{"ms": 210.0}, {"ms": 100.0}, {"ms": 100.0}]))
    assert not any(r["significant"] for r in found.values())


def test_a_change_that_a_pair_of_runs_would_mark_can_be_noise_between_runs(diff, figures, tmp_path):
    # Each run's calls are alike, so a pair of runs marks any change; the runs themselves vary.
    a, b = in_turn([{"ms": 100.0}, {"ms": 120.0}, {"ms": 110.0}], [{"ms": 121.0}, {"ms": 101.0}, {"ms": 119.0}], calls=10)
    assert not figures(a, b)["gemm", "gflops"]["significant"]
    (tmp_path / "a1.json").write_text(json.dumps(a[0]))
    (tmp_path / "b1.json").write_text(json.dumps(b[0]))
    from waggle import cpu
    from waggle.session import session_from_dict

    assert all(r["significant"] for r in cpu.cpu_diff(session_from_dict(a[0], "a"), session_from_dict(b[0], "b")))


def test_a_figure_missing_from_a_run_is_shown_but_not_marked(diff, figures):
    a, b = in_turn([{"ms": 200.0}, {"ms": 200.0, "gflop": None, "samples": 500}, {"ms": 200.0}], [{"ms": 100.0}] * 3)
    row = figures(a, b)["gemm", "gflops"]
    assert (row["a"], row["a_runs"], row["b_runs"], row["significant"]) == (5.0, 2, 3, False)
    _, out, _ = diff(a, b, "--cpu")
    # Only the time per call, which every run has, is counted among the comparisons.
    assert "1 figure(s) of zones of at least 1 ms compared; chance alone would mark up to about 0.1 of them." in out
    assert "gemm  (only in 2 of 3 runs of A)" in out


def test_a_sampled_run_without_a_sample_in_a_zone_has_a_share_of_none(figures):
    a, b = in_turn([{"samples": 0}, {"samples": 0}, {"samples": 4}], [{"samples": 90}, {"samples": 80}, {"samples": 85}], ms=100.0)
    row = figures(a, b)["gemm", "samples_pct"]
    assert (row["a"], row["a_max"], row["a_runs"], row["b"]) == (0.0, 0.4, 3, 8.5)
    assert row["significant"] and row["change_pct"] is None


def test_blocked_time_is_compared_by_the_call(figures):
    sets = in_turn([{"blocked": 200}, {"blocked": 210}, {"blocked": 205}], [{"blocked": 50}, {"blocked": 0}, {"blocked": 60}], ms=400.0, calls=10, samples=300)
    row = figures(*sets)["gemm", "blocked_ms"]
    # A run that looked and found none was blocked for none.
    assert (row["a"], row["b"], row["b_min"], row["b_runs"]) == (20.5, 5.0, 0.0, 3)
    assert row["significant"]
    # Nothing to compare where neither side waited, or where one did not look.
    assert ("gemm", "blocked_ms") not in figures(*in_turn([{"blocked": 2}] * 3, [{"blocked": 1}] * 3, ms=400.0, samples=300))
    assert ("gemm", "blocked_ms") not in figures(*in_turn([{"blocked": 200}] * 3, [{}] * 3, ms=400.0, samples=300))


def test_a_pair_marks_blocked_time_beyond_the_looks_own_noise():
    from waggle import cpu
    from waggle.session import session_from_dict

    def change(before, after):
        a, b = (session_from_dict(counted(i, 400.0, calls=10, samples=300, blocked=n), "") for i, n in enumerate((before, after)))
        return next(r for r in cpu.cpu_diff(a, b) if r["metric"] == "blocked_ms")

    assert change(200, 100)["significant"]
    assert not change(200, 230)["significant"]  # three times the square root of 430 is 62 looks


def test_a_rate_counts_the_zones_children_so_its_whole_time_is_held_to_the_floor(figures):
    # A driver that spends 0.2 ms of its own around 200 ms of work.
    found = figures(*in_turn([{"ms": 200.0}] * 3, [{"ms": 100.0}] * 3, own_ms=0.2), "--min-ms", "1")
    assert found["gemm", "gflops"]["significant"]
    found = figures(*in_turn([{"own_ms": 0.2}] * 3, [{"own_ms": 0.4}] * 3, ms=200.0), "--min-ms", "1")
    assert found["gemm", "time_ms"]["change_pct"] == pytest.approx(100.0) and not found["gemm", "time_ms"]["significant"]
    found = figures(*in_turn([{"ms": 0.2}] * 3, [{"ms": 0.1}] * 3), "--min-ms", "1")
    assert not any(r["significant"] for r in found.values())


def test_the_text_adds_the_cpu_section_after_the_times(diff):
    sets = in_turn([{"ms": 200.0}, {"ms": 250.0}, {"ms": 400.0}], [{"ms": 100.0}, {"ms": 125.0}, {"ms": 100.0}])
    _, out, err = diff(*sets)
    assert err == "" and out.index("A median ms") < out.index("CPU, zone by zone: 2 figure(s) of zones")
    [line] = [text for text in out.splitlines() if "gflops" in text]
    assert line.split() == ["+150.0%*", "4", "(2.5-5)", "10", "(8-10)", "gflops", "gemm"]
    _, alone, _ = diff(*sets, "--cpu")
    assert "A median ms" not in alone and "CPU, zone by zone" in alone and "a.json, 3 runs" in alone
    # Without CPU data there is nothing to add, nor to say.
    assert "CPU" not in diff(*interleaved([5.0, 5.1], [5.0, 5.1]))[1]


def test_runs_without_cpu_data_are_named(diff):
    a, b = in_turn([{"ms": 5.0}, {"ms": 5.0, "gflop": None}], [{"ms": 5.0}, {"ms": 5.0}])
    code, out, _ = diff(a, b, "--strict")
    assert code == 0 and "CPU data in every run: none in run 2 of A" in out and "CPU, zone by zone" not in out
    with pytest.raises(SystemExit, match="none in run 2 of A"):
        diff(a, b, "--cpu")


def test_a_single_run_marks_no_cpu_figure(diff, figures):
    sets = in_turn([{"ms": 200.0}], [{"ms": 100.0}] * 3)
    assert not any(r["significant"] for r in figures(*sets).values())
    assert "none is marked, as a single run has no measure of noise" in diff(*sets, "--cpu")[1]


def test_cpu_csv_holds_only_the_table_and_checks_still_apply(diff):
    sets = in_turn([{"ms": 100.0}] * 3, [{"ms": 200.0}] * 3)
    code, out, err = diff(*sets, "--cpu", "--format", "csv", "--fail-above", "10")
    assert {r["metric"] for r in csv.DictReader(io.StringIO(out))} == {"time_ms", "gflops"}
    assert code == 1 and "chance alone" in err and "gemm (+100.0%)" in err


def bench_run(minute, calls=100, **ns):
    """A run whose benchmarks take the given nanoseconds a call, in zones of @p calls calls."""
    session = run(minute, **{name: time * calls / 1e6 for name, time in ns.items()})
    session["extensions"]["benchmarks"] = [
        {"name": name, "ns": time, "min_ns": time, "max_ns": time, "calls": calls, "batches": 10, "warmup": 2} for name, time in ns.items()
    ]
    return session


def bench_sides(a_ns, b_ns, a_calls=100, b_calls=100):
    return ([bench_run(2 * i, a_calls, dot=ns, axpy=50) for i, ns in enumerate(a_ns)],
            [bench_run(2 * i + 1, b_calls, dot=ns, axpy=50) for i, ns in enumerate(b_ns)])  # fmt: skip


def test_benchmarks_are_compared_by_the_time_of_a_call(diff):
    code, out, err = diff(*bench_sides([100, 101, 102], [90, 91, 92]), "--format", "json")
    assert code == 0
    dot, axpy = json.loads(out)
    # However short: --min-ms is about zones.
    assert (dot["name"], dot["a_ns"], dot["b_ns"], dot["significant"]) == ("dot", 101, 91, True)
    assert not axpy["significant"]
    assert "2 benchmark(s) compared; chance alone would mark up to about 0.2 of them." in err


def test_the_benchmarks_come_before_the_zones(diff):
    _, out, _ = diff(*bench_sides([100, 101, 102], [90, 91, 92]))
    assert "-9.9%* 101.0 (100.0-102.0) 91.00 (90.00-92.00) dot" in " ".join(out.split())
    assert out.index("Time of one call") < out.index("zone(s) of at least 1 ms compared")


def test_totals_of_different_work_are_left_out(diff):
    # The faster program made more calls, and its zones took longer for it.
    sides = bench_sides([100, 101, 102], [90, 91, 92], b_calls=20000)
    code, out, _ = diff(*sides, "--fail-above", "5")
    assert code == 0
    assert "a different number of times" in out and "zone(s)" not in out
    assert "%*" in out
    for option in ("--cpu", "--functions"):
        with pytest.raises(SystemExit):
            diff(*sides, option)


def test_a_check_looks_at_the_benchmarks(diff):
    code, _, err = diff(*bench_sides([100, 101, 102], [120, 121, 122]), "--fail-above", "10")
    assert code == 1
    assert "1 benchmark(s) grew by more than 10%: dot (+19.8%)" in err


def test_a_benchmark_only_one_side_has_is_named(diff):
    a, b = bench_sides([100, 101], [100, 101])
    for i, session in enumerate(b):
        b[i] = bench_run(2 * i + 1, dot=100, new=5)
    _, out, _ = diff(a, b)
    assert "Not in every run, so not compared: axpy, new" in out
    assert "1 benchmark(s) compared" in out


def test_zones_that_changed_alike_come_in_the_order_of_their_names():
    from waggle.analysis import compare_snapshots
    from waggle.session import session_from_dict

    names = [f"zone_{c}" for c in "hgfedcba"]
    a = session_from_dict(run(0, **dict.fromkeys(names, 5.0)), "a")
    assert [r.name for r in compare_snapshots(a.snapshot, a.snapshot)] == sorted(names)


def test_two_sessions_of_different_work_are_warned_about(tmp_path, capsys):
    paths = [tmp_path / "a.json", tmp_path / "b.json"]
    for path, session in zip(paths, (bench_run(0, 100, dot=100), bench_run(1, 200, dot=100))):
        path.write_text(json.dumps(session))
    assert main(["diff", *map(str, paths), "--strict"]) == 1
    assert "--runs compares the time of one call" in capsys.readouterr().out
