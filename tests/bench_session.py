# ----------------------------------------------------------------------------------------------
# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.
# ----------------------------------------------------------------------------------------------

"""A benchmark program end to end: run tests/unit/BenchProgram.cpp and check its options, the
``benchmarks`` section of the session it saves, and that the zones hold the calls the section says;
then compare it with a slower version of itself under ``waggle bench``.

Usage: bench_session.py <waggle_BenchProgram_test>. Prints "bench: the session is as expected" on
success, which ctest requires.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# The checks are of what the program does, not of how fast, and hold on battery power too.
os.environ["WAGGLE_BENCH_ON_BATTERY"] = "1"

NAMES = ['dot "N"=64', 'dot "N"=1024', "zones inside"]


def check(condition: bool, what: str) -> None:
    if not condition:
        print(f"bench: FAILED: {what}")
        sys.exit(1)


def run(program: str, *args: str, code: int = 0, **env: str) -> subprocess.CompletedProcess:
    out = subprocess.run([program, *args], env={**os.environ, "WAGGLE_REPORT": "0", **env}, capture_output=True, text=True, check=False)
    check(out.returncode == code, f"{args} exited with {out.returncode}: {out.stdout}{out.stderr}")
    return out


def battery(program: str, directory: Path) -> None:
    """A machine on battery is refused, whenever it is unplugged, unless the user says to go on."""
    quick, refusing = ("--min-time", "0.001"), {"WAGGLE_BENCH_ON_BATTERY": "0"}
    out = run(program, *quick, "--unplug", "0", code=1, **refusing)
    check(out.stdout == "" and "on battery" in out.stderr and "--on-battery" in out.stderr, f"refusing: {out.stdout}{out.stderr}")
    # Asked before and after each: the first is done, and the plug is pulled during the second.
    saved = directory / "unplugged.json"
    out = run(program, *quick, "--unplug", "3", code=1, WAGGLE_SAVE=str(saved), **refusing)
    check(NAMES[0] in out.stdout and NAMES[1] not in out.stdout, f"unplugged during the second: {out.stdout}")
    check(f'the time of "{NAMES[1]}" is dropped' in out.stderr, f"unplugged during the second: {out.stderr}")
    kept = [b["name"] for b in json.loads(saved.read_text())["extensions"]["benchmarks"]]
    check(kept == NAMES[:1], f"the session of an unplugged run holds {kept}")
    check(len(run(program, *quick, "--unplug", "5", code=1, **refusing).stdout.splitlines()) == 2, "unplugged during the last one was missed")
    for args, env in ((["--unplug", "0", "--on-battery"], refusing), (["--unplug", "0"], {}), (["--unknown-power"], refusing)):
        check(len(run(program, *quick, *args, **env).stdout.splitlines()) == 3, f"{args} {env} did not go on")
    check(run(program, "--list", "--unplug", "0", **refusing).stdout.splitlines() == NAMES, "--list asks for mains power")


def compare(program: str, directory: Path) -> None:
    """One benchmark of three does four times the work; every run makes the same calls."""
    quick = f'"{program}" --min-time 0.02 --unplug 0'  # which is the launcher's to judge, from the session
    out = run(sys.executable, "-m", "waggle", "bench", quick, f"{quick} --slow", "--rounds", "3", "--on-battery", "--format", "json", "--save", str(directory / "kept"), WAGGLE_BENCH_ON_BATTERY="0")
    rows = {row["name"]: row for row in json.loads(out.stdout)}
    check(list(rows) == NAMES, f"waggle bench compared {list(rows)}")
    slow = rows.pop(NAMES[1])
    check(slow["significant"] and 100 < slow["delta_pct"], f"four times the work was not found: {slow}")
    runs = [s for side in "ab" for s in json.loads((directory / f"kept-{side}.json").read_text())["sessions"]]
    work = [[(b["name"], b["warmup"], b["calls"], b["batches"]) for b in s["extensions"]["benchmarks"]] for s in runs]
    check(len(work) == 6 and all(w == work[0] for w in work), f"the runs did different work: {work}")


def main() -> None:
    program = sys.argv[1]
    check(run(program, "--list").stdout.splitlines() == NAMES, "--list does not list the benchmarks")
    some = run(program, "--list", "mine", "--filter=^dot", "--other").stdout.splitlines()
    check(some == ["left for the program: mine", "left for the program: --other", *NAMES[:2]], f"--filter or the program's own arguments: {some}")
    check("no benchmark matches" in run(program, "--filter", "nothing").stderr, "a filter that matches nothing says nothing")
    for bad in (["--filter", "("], ["--min-time", "soon"], ["--min-time"]):
        check("options:" in run(program, *bad, code=2).stderr, f"{bad} is not explained")

    with tempfile.TemporaryDirectory() as directory:
        saved, plan = Path(directory) / "run.json", Path(directory) / "plan"
        # Fixed work for two of them; the third decides for itself.
        plan.write_text(f"2 5 4 {NAMES[0]}\n3 7 6 {NAMES[2]}\n")
        out = run(program, "--min-time", "0.001", WAGGLE_SAVE=str(saved), WAGGLE_BENCH_PLAN=str(plan)).stdout
        session = json.loads(saved.read_text())
        found = {b["name"]: b for b in session["extensions"]["benchmarks"]}
        check(list(found) == NAMES, f"the section holds {list(found)}")
        for b in found.values():
            check(0 < b["min_ns"] <= b["ns"] <= b["max_ns"], f"the times are out of order: {b}")
            check(b["name"] in out, f"{b['name']} was not printed")
        counts = {name: (b["warmup"], b["calls"], b["batches"]) for name, b in found.items()}
        check(counts[NAMES[0]] == (2, 5, 4) and counts[NAMES[2]] == (3, 7, 6), f"the plan was not followed: {counts}")
        check(counts[NAMES[1]][1] > 1, f"a short benchmark is timed one call at a time: {counts}")
        check(found[NAMES[0]]["flops"] == 128 and found[NAMES[0]]["bytes"] == 1024 and "flops" not in found[NAMES[2]], f"the work per call: {found}")

        roots = [node for thread in session["threads"].values() for node in thread["children"]]
        zones = {node["name"]: node for node in roots}
        for name in NAMES:
            check(zones[name]["call_count"] == counts[name][2], f"{name} has {zones[name]['call_count']} zones for {counts[name][2]} batches")
        inner = [child["call_count"] for zone in (NAMES[2], "warm-up") for child in zones[zone]["children"] if child["name"] == "inner"]
        check(inner == [7 * 6, 3 * 7], f"the body ran {inner} times, timed and warming up")

        run_twice = subprocess.run([program], env={**os.environ, "WAGGLE_BENCH_PLAN": str(Path(directory) / "gone")}, capture_output=True, check=False)
        check(run_twice.returncode != 0, "a plan that cannot be read is ignored")
        battery(program, Path(directory))
        compare(program, Path(directory))
    print("bench: the session is as expected")


main()
