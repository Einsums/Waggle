# ----------------------------------------------------------------------------------------------
# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.
# ----------------------------------------------------------------------------------------------

"""What the command line says of the conditions two runs were measured under."""

from __future__ import annotations

import json

import pytest
from waggle.cli import main

QUIET = {
    "power": {"start": "ac", "end": "ac", "changes": []},
    "low_power_mode": False,
    "thermal": {"start": "nominal", "end": "nominal", "worst": "nominal"},
    "other_cpu": 0.4,
    "duration_s": 48.2,
    "cores": {"logical": 10, "performance": 4, "efficiency": 6},
    "env": {"OMP_NUM_THREADS": "4"},
}
UNKNOWN = {
    "power": {"start": "unknown", "end": "unknown", "changes": []},
    "low_power_mode": None,
    "thermal": {"start": "unknown", "end": "unknown", "worst": "unknown"},
    "other_cpu": None,
    "duration_s": 0.3,
    "cores": {"logical": 10},
    "env": {"OMP_NUM_THREADS": "4"},
}
HEADING = "These runs may not be comparable:"


def session(conditions=QUIET, *, host="air", client=None, extensions=None):
    client = {"name": "einsums", "git_commit": "a" * 40, "git_dirty": False, "build_type": "Release"} | (client or {})
    meta = {"hostname": host, "executable": "decane", "start_time": "2026-12-22T10:02:11", "clients": [client]}
    if conditions is not None:
        meta["conditions"] = conditions
    zone = {"name": "gemm", "call_count": 2, "exclusive_ms": 5.0, "inclusive_ms": 5.0, "children": []}
    return {
        "format": "waggle-session", "version": 1, "label": "decane", "meta": meta,
        "threads": {"1": {"name": "main", "children": [zone]}}, "extensions": extensions or {},
    }  # fmt: skip


@pytest.fixture
def diff(tmp_path, capsys):
    """Run ``waggle diff`` on two sessions; its exit code, output and errors."""

    def run(a, b, *options):
        paths = [tmp_path / "a.json", tmp_path / "b.json"]
        for path, data in zip(paths, (a, b)):
            path.write_text(json.dumps(data))
        code = main(["diff", *map(str, paths), *options])
        return code, *capsys.readouterr()

    return run


def warnings(out):
    lines = out.splitlines()
    if HEADING not in lines:
        return []
    rest = lines[lines.index(HEADING) + 1 :]
    return [line.strip() for line in rest[: rest.index("")]]


def power(start, end, *changes):
    return {"power": {"start": start, "end": end, "changes": [list(c) for c in changes]}}


def heat(worst):
    return {"thermal": {"start": "nominal", "end": "nominal", "worst": worst}}


def report_line(tmp_path, capsys, data):
    path = tmp_path / "s.json"
    path.write_text(json.dumps(data))
    assert main(["report", str(path)]) == 0
    return capsys.readouterr().out.splitlines()[1]


@pytest.mark.parametrize(
    ("conditions", "line"),
    [
        (QUIET, "AC, 0.4 other cores busy, 48 s, OMP_NUM_THREADS=4"),
        (
            QUIET | power("ac", "battery", (21.0, "battery")) | heat("heavy") | {"low_power_mode": True, "duration_s": 192.0, "env": {}},
            "AC, then battery after 21 s, low power mode, heat heavy, 0.4 other cores busy, 3 min 12 s",
        ),
        (UNKNOWN, "0.3 s, OMP_NUM_THREADS=4 (unknown: power, heat, other programs' CPU use)"),
        (None, "conditions not recorded"),
    ],
)
def test_the_report_says_what_the_run_was_measured_under(tmp_path, capsys, conditions, line):
    assert report_line(tmp_path, capsys, session(conditions)) == line


def test_report_and_diff_keep_their_output_readable_by_a_program(tmp_path, capsys, diff):
    path = tmp_path / "s.json"
    path.write_text(json.dumps(session()))
    assert main(["report", str(path), "--format", "json"]) == 0
    assert [r["name"] for r in json.loads(capsys.readouterr().out)] == ["gemm"]
    code, out, err = diff(session(), session(QUIET | power("battery", "battery")), "--format", "json")
    assert code == 0 and [r["name"] for r in json.loads(out)] == ["gemm"]
    assert "may not be comparable: B ran on battery" in err


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        (power("battery", "battery"), "B ran on battery"),
        (power("ac", "battery", (21.0, "battery")), "B went to battery power during the run, after 21 s"),
        (power("battery", "ac", (5.0, "ac")), "B went to AC power during the run, after 5.0 s"),
        (power("ac", "ac", (5.0, "battery"), (20.0, "ac")), "B changed between AC and battery power 2 times during the run"),
        ({"low_power_mode": True}, "B ran in low power mode"),
        (heat("moderate"), "B reached heat level moderate, and A stayed nominal"),
        ({"other_cpu": 3.1}, "B shared the machine: other programs kept 3.1 cores busy (A: 0.4)"),
        ({"cores": {"logical": 12, "performance": 4, "efficiency": 6}}, "The number of logical cores differs: 10 and 12"),
        ({"env": {"OMP_NUM_THREADS": "8"}}, 'Thread settings differ: OMP_NUM_THREADS "4" and "8"'),
        ({"env": {}}, 'Thread settings differ: OMP_NUM_THREADS "4" and not set'),
    ],
)
def test_diff_warns_of_each_condition_that_spoils_a_comparison(diff, changed, expected):
    code, out, _ = diff(session(), session(QUIET | changed))
    assert code == 0 and warnings(out) == [expected]
    assert "gemm" in out  # still compared
    code, out, err = diff(session(), session(QUIET | changed), "--strict")
    assert code == 1 and "gemm" in out and "--strict" in err


def test_diff_warns_of_another_machine_build_or_library_settings(diff):
    here = session(extensions={"einsums.settings": {"simd_rung": "sme", "threads": 4, "same": 1}, "einsums.compute_graphs": [1]})
    there = session(
        host="mini",
        client={"build_type": "Debug"},
        extensions={"einsums.settings": {"simd_rung": "neon", "same": 1, "profile": True}, "einsums.compute_graphs": [2]},
    )
    code, out, _ = diff(here, there, "--strict")
    assert code == 1
    assert warnings(out) == [
        "The machines differ: air and mini",
        "The build type of einsums differs: Release and Debug",
        'einsums.settings differs: simd_rung "sme" and "neon"; threads 4 and not set; profile not set and true',
    ]


def test_diff_finds_nothing_wrong_with_runs_measured_alike(diff):
    code, out, err = diff(session(), session(), "--strict")
    assert code == 0 and err == "" and HEADING not in out
    # Both hot, or a core just about kept busy, says nothing against the comparison.
    hot = QUIET | heat("moderate") | {"other_cpu": 1.0}
    code, out, _ = diff(session(hot), session(hot), "--strict")
    assert code == 0 and HEADING not in out


def test_diff_takes_the_unknown_for_no_information(diff):
    for a, b in ((UNKNOWN, QUIET), (QUIET, UNKNOWN), (UNKNOWN, QUIET | heat("heavy")), (UNKNOWN, UNKNOWN)):
        code, out, _ = diff(session(a), session(b), "--strict")
        assert code == 0 and HEADING not in out


def test_diff_says_what_it_could_not_check_without_warning(diff):
    code, out, _ = diff(session(None), session(extensions={"einsums.settings": {"threads": 4}}), "--strict")
    assert code == 0 and HEADING not in out
    assert "Conditions not recorded, by a Waggle from before it saved them: A." in out
    assert "einsums.settings was recorded in B only" in out


def test_diff_shows_differing_commits_without_warning(diff):
    code, out, _ = diff(session(), session(client={"git_commit": "b" * 40, "git_dirty": True}), "--strict")
    assert code == 0 and HEADING not in out
    assert "Commits of einsums: aaaaaaaaa and bbbbbbbbb with local changes" in out


def test_strict_applies_to_the_cpu_section_too(diff):
    cpu = {"cpu": {"schema": "waggle.cpu/1", "sampling": {"samples": 0}, "zones": []}}
    battery = QUIET | power("battery", "battery")
    code, out, _ = diff(session(extensions=cpu), session(battery, extensions=cpu), "--cpu", "--strict")
    assert code == 1 and warnings(out) == ["B ran on battery"]


def test_fail_above_checks_the_times_when_only_the_cpu_section_is_shown(diff):
    cpu = {"cpu": {"schema": "waggle.cpu/1", "sampling": {"samples": 0}, "zones": []}}
    slower = session(extensions=cpu)
    slower["threads"]["1"]["children"][0]["exclusive_ms"] = 10.0
    assert diff(session(extensions=cpu), slower, "--cpu", "--fail-above", "200")[0] == 0
    code, _, err = diff(session(extensions=cpu), slower, "--cpu", "--fail-above", "50")
    assert code == 1 and "gemm (+100.0%)" in err


def test_a_growth_and_a_warning_are_both_reported(diff):
    slower = session(QUIET | power("battery", "battery"))
    slower["threads"]["1"]["children"][0]["exclusive_ms"] = 10.0
    code, _, err = diff(session(), slower, "--strict", "--fail-above", "50")
    assert code == 1 and "gemm (+100.0%)" in err and "--strict" in err
