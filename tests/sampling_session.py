# ----------------------------------------------------------------------------------------------
# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.
# ----------------------------------------------------------------------------------------------

"""The sampling source end to end: run the sampling test's [.program] case with WAGGLE_SOURCES=sampling
and WAGGLE_SAVE set, and check that ``waggle cpu`` reads the saved session's samples back with the
shares the program gave its zones; then its [.hot_line] case, and check that ``waggle cpu`` names the
loop that does nine tenths of the work by its source line and disassembles its function; and its
[.waits] case, whose waits ``waggle cpu`` names by kind and line and ``waggle diff --runs`` compares.
Where Linux gives no call chains of blocked threads (kernel.perf_event_paranoid 2), the kinds are
checked, and that the report says what the lines need.

Usage: sampling_session.py <waggle_Sampling_test>. Prints "sampling: N samples as expected" on success,
which ctest requires; exits 4, which ctest counts as skipped, where perf_event cannot sample.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path


def check(condition: bool, what: str) -> None:
    if not condition:
        print(f"sampling: FAILED: {what}")
        sys.exit(1)


SOURCE = Path(__file__).resolve().parent / "unit" / "Sampling.cpp"


def marked_line(marker: str) -> int:
    """The line of tests/unit/Sampling.cpp that carries @p marker."""
    return next(n for n, text in enumerate(SOURCE.read_text().splitlines(), 1) if marker in text)


def record(program: str, case: str, saved: Path) -> dict | None:
    """Run @p case with sampling on, saving to @p saved; the cpu extension, or None if perf could not sample."""
    env = dict(os.environ, WAGGLE_SOURCES="sampling", WAGGLE_SAVE=str(saved), WAGGLE_REPORT="false")
    subprocess.run([program, case], env=env, check=True)
    check(saved.exists(), f"WAGGLE_SAVE wrote no session file at {saved}")
    return json.loads(saved.read_text()).get("extensions", {}).get("cpu")


def waggle_cpu(*args: str) -> dict:
    out = subprocess.run([sys.executable, "-m", "waggle", "cpu", *args, "--format", "json"], check=True, capture_output=True, text=True)
    return json.loads(out.stdout)


def check_hot_line(program: str, tmp: Path) -> None:
    saved = tmp / "hot.json"
    check(record(program, "[.hot_line]", saved) is not None, "the hot_line run saved no samples")
    hot, cool = marked_line("WAGGLE_TEST_HOT_LINE"), marked_line("WAGGLE_TEST_COOL_LINE")
    lines = waggle_cpu(str(saved), "--zone", "hot_line", "--lines")
    check(not lines["symbols"]["problems"], f"modules not named: {lines['symbols']['problems']}")
    top = lines["hot_lines"][0]
    where = f"{top['file']}:{top['line']}"
    check(top["file"] is not None and Path(top["file"]).resolve() == SOURCE, f"the hottest line is {where}, not in {SOURCE}")
    check(top["line"] == hot, f"the hottest line is {top['line']}, not the hot loop's {hot}")
    check(top["samples_pct"] >= 85.0, f"the hot loop's line has {top['samples_pct']}% of the samples, under 85%")
    check(lines["hot_lines"][1]["line"] == cool, f"the second line is {lines['hot_lines'][1]['line']}, not the cool loop's {cool}")
    summary = waggle_cpu(str(saved))
    zone = next(z for z in summary["zones"] if z["name"] == "hot_line")
    check(zone["hot_lines"][0]["line"] == hot, "the summary's hottest line is not the hot loop's")
    asm = waggle_cpu(str(saved), "--zone", "hot_line", "--asm")
    check(asm["function"].endswith("hot_loop"), f"--asm disassembled {asm['function']}, not hot_loop")
    check(asm["samples_pct"] >= 85.0 and any(i["samples"] for i in asm["instructions"]), "--asm put no samples on hot_loop")
    print(f"sampling: line {hot} has {top['samples_pct']}% of hot_line's samples")


def check_names_without_the_program(program: str, tmp: Path) -> None:
    """A run's functions keep their names once the program that ran is gone, as after a rebuild."""
    ran = tmp / "ran"
    shutil.copy2(program, ran)
    saved = tmp / "gone.json"
    check(record(str(ran), "[.hot_line]", saved) is not None, "the copied program saved no samples")
    ran.unlink()
    lines = waggle_cpu(str(saved), "--zone", "hot_line", "--lines")
    top = lines["outer_functions"][0]
    check(top["function"].endswith("hot_loop") and top["samples_pct"] >= 85.0, f"without the program, the top function is {top}")
    why = [text for path, text in lines["symbols"]["problems"].items() if Path(path).name == "ran"]
    check(bool(why) and "gone" in why[0] and "as the run saved them" in why[0], f"the missing program is reported as {why}")
    command = [sys.executable, "-m", "waggle", "diff", str(tmp / "hot.json"), str(saved), "--functions", "--zone", "hot_line", "--format", "json"]
    out = subprocess.run(command, check=True, capture_output=True, text=True)
    row = next(r for r in json.loads(out.stdout) if r["function"].endswith("hot_loop"))
    check(row["a_ms"] > 500 and row["b_ms"] > 500, f"the program and its copy compare as {row}")
    print(f"sampling: hot_loop took {row['a_ms']:.0f} ms and, in a program since removed, {row['b_ms']:.0f} ms")


def check_caller_lines(program: str, tmp: Path) -> None:
    saved = tmp / "callers.json"
    check(record(program, "[.caller_lines]", saved) is not None, "the caller_lines run saved no samples")
    first, second = marked_line("WAGGLE_TEST_CALLER_A"), marked_line("WAGGLE_TEST_CALLER_B")
    calls = waggle_cpu(str(saved), "--zone", "caller_lines", "--lines")["caller_lines"]
    by_line = {c["line"]: c["samples"] for c in calls if c["file"] and Path(c["file"]).resolve() == SOURCE}
    a, b = by_line.get(first, 0), by_line.get(second, 0)
    check(a + b >= 400, f"only {a + b} of the library's samples were credited to lines {first} and {second}: {calls[:4]}")
    check(0.68 < a / (a + b) < 0.82, f"line {first} has {a / (a + b):.3f} of the library's samples, not about 0.75")
    print(f"sampling: lines {first} and {second} called the library for {a} and {b} samples")


def check_waits(program: str, tmp: Path) -> None:
    """A thread blocked on a lock, asleep or reading a pipe: how long, for what and from which line."""
    level = Path("/proc/sys/kernel/perf_event_paranoid")
    lines_known = not level.exists() or int(level.read_text()) <= 1
    saved = tmp / "waits.json"
    ext = record(program, "[.waits]", saved)
    check(ext is not None, "the waits run saved no samples")
    summary = waggle_cpu(str(saved))
    zones = {z["name"]: z for z in summary["zones"]}
    wanted = {"waits_lock": ("lock", "LOCK"), "waits_sleep": ("sleep", "SLEEP"), "waits_pipe": ("i/o", "PIPE")}
    check(wanted.keys() <= zones.keys(), f"zones {sorted(zones)}")
    text = subprocess.run([sys.executable, "-m", "waggle", "cpu", str(saved)], check=True, capture_output=True, text=True).stdout
    for name, (kind, marker) in wanted.items():
        zone, line = zones[name], marked_line(f"WAGGLE_TEST_{marker}_WAIT")
        blocked, took = zone["blocked"], zone["time_ms"]["exclusive"]
        check(0.75 * took < blocked["ms"] < 1.1 * took and blocked["pct"] > 75, f"{name} took {took} ms, blocked {blocked}")
        wait = blocked["waits"][0]
        if not lines_known:
            # A wait that is over before the consumer's next pass has no kind: 10 ms of the 20 ms sleep at most.
            check(wait["kind"] == kind and wait["pct"] >= 50.0, f"{name} waits for {blocked['waits']}, not {kind}")
            check(any(kind in row for row in text.splitlines()), f"no row for {name}'s wait in:\n{text}")
            print(f"sampling: {name} took {took:.0f} ms, {blocked['ms']:.0f} of it blocked, {wait['pct']}% seen as {kind}")
            continue
        check(wait["kind"] == kind and wait["pct"] >= 95.0, f"{name} waits for {wait}, not {kind}")
        # The C++ library's own lock is inlined from a header with GCC's.
        place = wait.get("called_from") or wait
        check(place["file"] is not None and Path(place["file"]).resolve() == SOURCE and place["line"] == line, f"{name} waits at {wait}, not line {line}")
        check(any(kind in row and f"Sampling.cpp:{line}" in row for row in text.splitlines()), f"no row for {name}'s wait in:\n{text}")
        # The samples are still CPU time alone, and every share of them too.
        check(zone["samples"] == sum(z["samples"] for z in ext["zones"] if z["path"][-1] == name), f"{name} has {zone['samples']} samples")
        print(f"sampling: {name} took {took:.0f} ms, {blocked['ms']:.0f} of it blocked, {kind}, at line {line}, in {wait['waits_in']}")
    note = "kernel.perf_event_paranoid=1"
    check((note in text) != lines_known and (note in ext["sampling"].get("blocked_note", "")) != lines_known, f"the note is wrong in:\n{text}")
    check(summary["sampling"]["samples"] == sum(z["samples"] for z in summary["zones"]) + summary["no_zone"]["samples"], "samples do not add up")
    lines = waggle_cpu(str(saved), "--zone", "waits_lock", "--lines")
    check(lines["blocked"]["waits"][0] == zones["waits_lock"]["blocked"]["waits"][0], "--lines and the summary disagree on the lock")
    command = [sys.executable, "-m", "waggle", "diff", "--runs", str(saved), str(saved), "--cpu", "--format", "json"]
    rows = {(r["name"], r["metric"]): r for r in json.loads(subprocess.run(command, check=True, capture_output=True, text=True).stdout)}
    calls = zones["waits_lock"]["calls"]
    per_call = rows["waits_lock", "blocked_ms"]["a"]
    check(abs(per_call * calls - zones["waits_lock"]["blocked"]["ms"]) < 0.1, f"diff has {per_call} ms a call of {calls}")


def check_live(program: str) -> None:
    """A viewer of the running program gets its samples from the collector's "cpu" handler."""
    from waggle.client import ProfileClient

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = dict(os.environ, WAGGLE_SOURCES="sampling", WAGGLE_SERVER="1", WAGGLE_PORT=str(port), WAGGLE_REPORT="false")
    running = subprocess.Popen([program, "[.hot_line]"], env=env, stdout=subprocess.DEVNULL)

    async def ask() -> dict:
        client = ProfileClient("127.0.0.1", port)
        for _ in range(100):  # the server starts with the program
            if await client.connect():
                break
            await asyncio.sleep(0.02)
        reader = asyncio.create_task(_drain(client))
        await asyncio.sleep(1.0)  # a second of the hot loop
        reply = await client.request("cpu")
        reader.cancel()
        await client.close()
        return reply

    try:
        reply = asyncio.run(ask())
    finally:
        running.wait(timeout=60)
    zones = {z["path"][-1]: z["samples"] for z in reply.get("zones", [])}
    check(zones.get("hot_line", 0) > 100, f"the live cpu reply has {zones} for its zones")
    print(f"sampling: a viewer of the live program got {zones['hot_line']} samples of hot_line")


async def _drain(client) -> None:
    async for _ in client.messages():
        pass


def main() -> None:
    program = sys.argv[1]
    with tempfile.TemporaryDirectory() as tmp:
        saved = Path(tmp) / "run.json"
        if record(program, "[.program]", saved) is None:
            print("sampling: no cpu extension: perf_event could not sample here, so the source recorded nothing")
            # On Linux, where CI lowers kernel.perf_event_paranoid or the machine is meant to count,
            # that is a failure, not a skip.
            required = os.environ.get("WAGGLE_REQUIRE_COUNTERS") or os.environ.get("WAGGLE_REQUIRE_PMU")
            sys.exit(1 if required and sys.platform.startswith("linux") else 4)
        summary = waggle_cpu(str(saved), "--no-symbols")
        check(summary["schema"] == "waggle.cpu.summary/1", f"schema {summary['schema']}")
        zones = {z["name"]: z for z in summary["zones"]}
        check({"saved_a", "saved_b"} <= zones.keys(), f"zones {sorted(zones)}")
        a, b = zones["saved_a"]["samples"], zones["saved_b"]["samples"]
        # Cycles are sampled only while the thread runs, which a loaded machine cuts short: the share
        # is the check, and a few hundred samples bound it well enough.
        check(a + b >= 400, f"only {a + b} samples in 2 s at 997 Hz")
        check(0.68 < a / (a + b) < 0.82, f"saved_a has {a / (a + b):.3f} of the samples, not about 0.75")
        check(zones["saved_a"]["calls"] > 0, "the summary joins the profile's calls")
        if sys.platform == "darwin":
            modules = json.loads(saved.read_text())["extensions"]["cpu"]["modules"]
            unknown = [m["path"] for m in modules if not m.get("arch")]
            check(bool(modules) and not unknown, f"no architecture for {unknown[:3]}")
        check_hot_line(program, Path(tmp))
        check_names_without_the_program(program, Path(tmp))
        check_caller_lines(program, Path(tmp))
        check_waits(program, Path(tmp))
        check_live(program)
    print(f"sampling: {summary['sampling']['samples']} samples as expected")

if __name__ == "__main__":
    main()
