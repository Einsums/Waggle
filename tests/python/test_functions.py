# ----------------------------------------------------------------------------------------------
# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.
# ----------------------------------------------------------------------------------------------

"""``waggle diff --functions``, and the function names a session saves."""

from __future__ import annotations

import csv
import io
import json

import pytest
from waggle import cpu, symbolize
from waggle.cli import main
from waggle.session import session_from_dict

#: Where each function of the made-up program starts, in one build and in the next.
OLD = {"void ns::pack<double>(double*, int)": 0x1000, "ns::kernel(double const*)": 0x2000}
NEW = {"void ns::pack<double>(double*, int)": 0x1800, "ns::kernel(double const*)": 0x3000}


def run(minute=0, layout=OLD, *, rate=1000, names=True, zone="gemm", blas=0, **samples):
    """A session with @p samples in functions pack and kernel, spread over addresses of @p layout, in
    a zone; and @p blas in a library without names, at addresses that move with the layout."""
    addresses = {}
    for (name, start), n in zip(layout.items(), (samples.get("pack", 0), samples.get("kernel", 0))):
        for i in range(4):
            if share := n // 4 + (i < n % 4):
                addresses[hex(start + 4 * i)] = share
    if blas:
        addresses[hex(0x9000 + layout["ns::kernel(double const*)"])] = blas
    data = {
        "schema": "waggle.cpu/1",
        "sampling": {"event": "cycles", "rate_hz": rate, "threads": 1, "samples": sum(addresses.values()), "lost": 0},
        "modules": [
            {"path": "/gone/prog", "build_id": "ab", "base": "0x0", "ranges": [["0x1000", "0x4000"]]},
            {"path": "/gone/libblas.so", "build_id": "cd", "base": "0x0", "ranges": [["0x9000", "0xf000"]]},
        ],
        "zones": [{"thread": 0, "path": ["solve", zone], "samples": sum(addresses.values()), "addresses": addresses}],
        "no_zone": {"samples": 0, "addresses": {}},
    }
    if names:
        data["functions"] = [[hex(start), hex(start + 0x100), name] for name, start in layout.items()]
    node = {"name": zone, "call_count": 1, "exclusive_ms": 100.0, "inclusive_ms": 100.0, "children": []}
    return {"format": "waggle-session", "version": 1, "label": "decane", "meta": {"start_time": f"2026-12-23T10:{minute:02}:00"},
            "threads": {"0": {"name": "main", "children": [node]}}, "extensions": {"cpu": data}}  # fmt: skip


@pytest.fixture
def diff(tmp_path, capsys):
    """Run ``waggle diff --functions`` on two lists of sessions; its exit code, output and errors."""

    def call(a, b, *options):
        paths = [tmp_path / "a.json", tmp_path / "b.json"]
        for path, sessions in zip(paths, (a, b)):
            path.write_text(json.dumps({"sessions": sessions}))
        code = main(["diff", *map(str, paths), "--functions", *options])
        return code, *capsys.readouterr()

    return call


@pytest.fixture
def rows(diff):
    return lambda a, b, *options: {r["function"]: r for r in json.loads(diff(a, b, "--format", "json", *options)[1])}


def test_a_function_is_followed_from_one_build_to_the_next(rows):
    # Neither file exists any more, and every address moved.
    found = rows([run(pack=400, kernel=4000, blas=900)], [run(layout=NEW, pack=100, kernel=4010, blas=905)])
    assert set(found) == {"ns::pack<double>", "ns::kernel", "[libblas.so]"}
    pack = found["ns::pack<double>"]
    assert (pack["a_ms"], pack["b_ms"], pack["delta_pct"], pack["significant"]) == (400.0, 100.0, -75.0, True)
    # 10 samples more of 4000 are well within what the count is uncertain by.
    assert not found["ns::kernel"]["significant"]
    # Code without names is one entry a file, though its addresses moved.
    assert (found["[libblas.so]"]["a_ms"], found["[libblas.so]"]["b_ms"]) == (900.0, 905.0)


@pytest.mark.parametrize(("a", "b", "marked"), [(100, 150, True), (100, 135, False), (10, 0, True), (9, 0, False), (0, 10, True)])
def test_a_pair_marks_changes_beyond_the_uncertainty_of_the_counts(rows, a, b, marked):
    # Three times the square root of the two counts' sum: 47 at 100 and 150, 46 at 100 and 135.
    assert rows([run(pack=a, kernel=1)], [run(pack=b, kernel=1)])["ns::pack<double>"]["significant"] is marked


def test_a_sample_is_worth_the_time_between_two(rows):
    pack = rows([run(rate=1000, pack=400)], [run(rate=4000, pack=1600)])["ns::pack<double>"]
    assert (pack["a_ms"], pack["b_ms"]) == (400.0, 400.0)


def test_sets_of_runs_follow_the_rule_for_times(diff, rows):
    a = [run(2 * i, pack=n, kernel=1000) for i, n in enumerate((400, 410, 700))]
    b = [run(2 * i + 1, NEW, pack=n, kernel=k) for i, (n, k) in enumerate(((300, 990), (310, 1020), (305, 1000)))]
    found = rows(a, b, "--runs")
    pack = found["ns::pack<double>"]
    assert (pack["a_ms"], pack["a_max_ms"], pack["b_ms"], pack["significant"]) == (410.0, 700.0, 305.0, True)
    assert not found["ns::kernel"]["significant"]
    _, out, err = diff(a, b, "--runs")
    assert err == "" and "CPU time by function: 2 function(s) of at least 1 ms compared; chance alone would mark up to about 0.2" in out
    assert "-25.6%* 410.0 (400.0-700.0) 305.0 (300.0-310.0) ns::pack<double>" in [" ".join(line.split()) for line in out.splitlines()]
    assert "beats every run" in out and "A median ms (min-max)  B" in out and "gemm" not in out


def test_one_zone_can_be_asked_for(diff, rows):
    a, b = [run(pack=400)], [run(pack=100)]
    assert rows(a, b, "--zone", "gemm")["ns::pack<double>"]["a_ms"] == 400.0
    with pytest.raises(SystemExit, match="no samples in zone 'sort'"):
        diff(a, b, "--zone", "sort")


def test_the_text_for_a_pair(diff):
    _, out, _ = diff([run(pack=400, kernel=4000)], [run(pack=100, kernel=4010)], "--zone", "gemm")
    assert "CPU time by function in gemm: 2 function(s) of at least 1 ms compared." in out
    lines = [line.split() for line in out.splitlines()]
    assert ["change", "A", "ms", "B", "ms", "function"] in lines and ["-75.0%*", "400.0", "100.0", "ns::pack<double>"] in lines
    assert "three times the uncertainty of the sample counts" in out


def test_csv_holds_only_the_table_and_checks_still_apply(diff):
    slow = run(pack=400)
    slow["threads"]["0"]["children"][0]["exclusive_ms"] = 200.0
    code, out, err = diff([run(pack=400)], [slow], "--format", "csv", "--fail-above", "10")
    assert [r["function"] for r in csv.DictReader(io.StringIO(out))] == ["ns::pack<double>"]
    assert code == 1 and "gemm (+100.0%)" in err


def test_a_session_from_before_names_were_saved_says_what_it_lacks(diff):
    old = run(pack=400, names=False)
    _, out, _ = diff([old], [run(pack=400)])
    # Its program is gone, so it has no names; the other side names what it can.
    assert "[prog]" in out and "/gone/prog: the file is gone" in out and "as the run saved them" not in out


def test_functions_need_samples_in_every_run(diff):
    bare = run(pack=1)
    del bare["extensions"]["cpu"]
    with pytest.raises(SystemExit, match="none in B"):
        diff([run(pack=4)], [bare])
    with pytest.raises(SystemExit, match="none in run 2 of A"):
        diff([run(0, pack=4), bare], [run(1, pack=4), run(3, pack=4)], "--runs")


@pytest.mark.parametrize("options", [("--cpu",), ("--runs", "--cpu")])
def test_one_comparison_at_a_time(diff, options):
    with pytest.raises(SystemExit, match="give one"):
        diff([run(pack=4)], [run(pack=4)], *options)


def test_zone_is_for_functions(tmp_path):
    with pytest.raises(SystemExit, match="--zone goes with --functions"):
        main(["diff", "a.json", "b.json", "--zone", "gemm"])


def test_saved_names_stand_in_for_a_file_that_is_gone():
    session = session_from_dict(run(pack=400, kernel=100, blas=50), "s")
    data = cpu.zone_lines(session, "gemm")
    assert [(f["function"], f["samples"]) for f in data["outer_functions"]][:2] == [("ns::pack<double>", 400), ("ns::kernel", 100)]
    assert data["symbols"]["problems"]["/gone/prog"].endswith("its functions are named as the run saved them, without lines")
    assert data["symbols"]["problems"]["/gone/libblas.so"] == "the file is gone"  # it has none saved


def test_an_address_is_in_a_saved_function_up_to_its_end():
    names = symbolize.SavedNames([["0x200", "0x280", "g()"], ["0x100", "0x180", "int f(int)"]])
    assert [names.at(a) for a in (0xFF, 0x100, 0x17F, 0x180, 0x200, 0x280)] == ["", "f", "f", "", "g", ""]
