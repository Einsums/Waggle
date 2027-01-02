# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.

"""``waggle bench``: run two programs in turns, each time in a process of its own, and compare them.

One run of each cannot tell a change from the difference between two runs of the same program, and
all of A before all of B cannot tell it from a machine that warmed up in between. So the two take
turns, and the order swaps from round to round. The comparison is that of ``waggle diff --runs``.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import report
from .conditions import ran_on_battery
from .session import SESSION_FORMAT, SESSION_FORMAT_VERSION, Session, read_session_file, session_from_dict

#: The file in the working directory that holds how often to call each benchmark.
PLAN = "plan"

#: Lines of a failed program's output to show.
OUTPUT_LINES = 20


def add_parser(sub) -> None:
    bench = sub.add_parser(
        "bench",
        help="Run two programs in turns and compare their zones",
        description="Runs A and B in turns, each time in a new process, and compares them as 'waggle diff --runs' does. "
        "Each is a command in quotes, run without a shell; any program that uses Waggle will do. The first run of each is not counted.",
    )
    bench.add_argument("a", metavar="A", help="the first command, such as './old-build/program --size 100'")
    bench.add_argument("b", metavar="B", help="the command to compare with it")
    bench.add_argument("--rounds", type=int, default=7, metavar="N", help="runs of each that count (default: 7; at least 2)")
    bench.add_argument("--save", metavar="PREFIX", help="keep the sessions, in PREFIX-a.json and PREFIX-b.json")
    bench.add_argument("--on-battery", action="store_true", help="go on when the machine is on battery, where timings mislead")
    report.add_comparison_arguments(bench)
    bench.set_defaults(action=run)


class _Side:
    """One of the two programs, and the session of each run that counts."""

    def __init__(self, name: str, command: str) -> None:
        self.name = name
        self.command = command
        self.records: list[dict[str, Any]] = []
        # Windows programs split their own command line, by rules that are not a shell's.
        try:
            self.words: str | list[str] = command if os.name == "nt" else shlex.split(command)
        except ValueError as exc:
            raise SystemExit(f"{name}: cannot read the command {command!r}: {exc}") from None
        if not self.words:
            raise SystemExit(f"{name}: the command is empty")

    @property
    def program(self) -> tuple[str, Any]:
        """The file that runs and its arguments: the same for two commands that do the same."""
        if isinstance(self.words, str):
            return self.words, None
        return os.path.realpath(shutil.which(self.words[0]) or self.words[0]), self.words[1:]

    def sessions(self) -> list[Session]:
        return [session_from_dict(record, f"s{i}", self.command) for i, record in enumerate(self.records)]


def _tail(output: Path) -> str:
    lines = output.read_text(errors="replace").splitlines()[-OUTPUT_LINES:]
    return "\nThe end of its output:\n" + "\n".join(f"  {line}" for line in lines) if lines else "\nIt printed nothing."


def _run_once(side: _Side, args: argparse.Namespace, directory: Path) -> tuple[dict[str, Any], float]:
    """Run @p side's program; the session it saved, and the seconds it took with starting and ending."""
    saved, output = directory / "session.json", directory / "output.txt"
    saved.unlink(missing_ok=True)
    env = {**os.environ, "WAGGLE_SAVE": str(saved)}
    env.setdefault("WAGGLE_REPORT", "0")  # or each run would write profile.txt here
    if args.functions:
        env.setdefault("WAGGLE_SOURCES", "sampling")
    # A program of <Waggle/Bench.hpp> would end itself on battery. Whether to go on is decided here,
    # from the session, so that the rounds completed before the plug was pulled are still compared.
    env["WAGGLE_BENCH_ON_BATTERY"] = "1"
    if (directory / PLAN).exists():
        env["WAGGLE_BENCH_PLAN"] = str(directory / PLAN)
    start = time.monotonic()
    try:
        with output.open("wb") as out:
            code = subprocess.run(side.words, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, env=env, check=False).returncode
    except OSError as exc:
        raise SystemExit(f"{side.name}: cannot run {side.command!r}: {exc.strerror or exc}") from None
    seconds = time.monotonic() - start
    if code != 0:
        why = f"exited with {code}"
        if code < 0:
            try:
                why = f"was killed by {signal.Signals(-code).name}"
            except ValueError:
                why = f"was killed by signal {-code}"
        raise SystemExit(f"{side.name}: {side.command!r} {why}.{_tail(output)}")
    try:
        records = read_session_file(saved)
    except FileNotFoundError:
        raise SystemExit(
            f"{side.name}: {side.command!r} saved no session. It has to use Waggle, with recording on, and not set a save path "
            f"of its own, which comes before WAGGLE_SAVE.{_tail(output)}"
        ) from None
    except ValueError as exc:
        raise SystemExit(f"{side.name}: cannot read the session {side.command!r} saved: {exc}") from None
    if len(records) != 1:
        raise SystemExit(f"{side.name}: one run of {side.command!r} saved {len(records)} sessions; it seems to start other programs that use Waggle")
    if session_from_dict(records[0], "s0").snapshot is None:
        raise SystemExit(f"{side.name}: the session {side.command!r} saved has no profile data")
    return records[0], seconds


def _tell(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _write_plan(path: Path, warm: list[dict[str, Any]]) -> None:
    """Fix how often every later run calls each ``<Waggle/Bench.hpp>`` benchmark at what the first
    program chose for itself in its warm-up run, @p warm, and the second where only it has one. Left
    to themselves two runs do different amounts of work, and their totals say nothing."""
    found = {}
    for record in reversed(warm):
        found |= session_from_dict(record, "s0").benchmarks
    if found:
        lines = [f"{b['warmup']} {b['calls']} {b['batches']} {name}\n" for name, b in found.items()]
        path.write_text("".join(lines), encoding="utf-8")


def _take_turns(sides: tuple[_Side, _Side], args: argparse.Namespace, directory: Path) -> int:
    """Run the rounds, keeping those complete; 0, or the exit code for having stopped early."""
    on_battery = "is on battery, where timings mislead; plug it in, or give --on-battery"
    try:
        warm, each = [], 0.0
        for side in sides:
            _tell(f"warm-up: {side.name}")
            record, seconds = _run_once(side, args, directory)
            warm.append(record)
            each += seconds
            if not args.on_battery and ran_on_battery(session_from_dict(record, "s0")):
                raise SystemExit(f"The machine {on_battery}.")
        report.check_data(args, *([session_from_dict(record, "s0")] for record in warm))
        _write_plan(directory / PLAN, warm)
        _tell(f"{args.rounds} rounds, about {max(1, round(each * args.rounds))} s")
        for i in range(args.rounds):
            done, took = {}, {}
            for side in sides if i % 2 == 0 else sides[::-1]:
                record, took[side.name] = _run_once(side, args, directory)
                done[side.name] = record
                if not args.on_battery and ran_on_battery(session_from_dict(record, "s0")):
                    _tell(f"Stopped in round {i + 1}: the machine {on_battery}.")
                    return 1
            for side in sides:
                side.records.append(done[side.name])
            _tell(f"round {i + 1} of {args.rounds}: " + ", ".join(f"{side.name} {took[side.name]:.2f} s" for side in sides))
    except KeyboardInterrupt:
        _tell("Interrupted.")
        return 130
    return 0


def _save(path: Path, records: list[dict[str, Any]]) -> None:
    with path.open("w") as f:
        json.dump({"format": SESSION_FORMAT, "version": SESSION_FORMAT_VERSION, "sessions": records}, f)


def run(args: argparse.Namespace) -> int:
    report.check_comparison_arguments(args)
    if args.rounds < 2:
        raise SystemExit("--rounds has to be at least 2, as a single run has no measure of noise")
    a, b = _Side("A", args.a), _Side("B", args.b)
    kept = [Path(f"{args.save}-{side.name.lower()}.json") for side in (a, b)] if args.save else []
    for path in kept:
        if path.exists():
            raise SystemExit(f"{path} exists; name another --save")
        if not path.parent.is_dir():
            raise SystemExit(f"{path.parent} is not a directory")

    with tempfile.TemporaryDirectory(prefix="waggle-bench-", ignore_cleanup_errors=True) as directory:
        stopped = _take_turns((a, b), args, Path(directory))
    rounds = len(a.records)
    if not rounds:
        return stopped
    for path, side in zip(kept, (a, b)):
        _save(path, side.records)
        _tell(f"kept {path}")
    if stopped:
        _tell(f"Comparing the {rounds} complete round{'s' if rounds > 1 else ''}.")
    _tell("")
    notes = []
    if a.program == b.program:
        notes.append("A and B are the same command, so what is marked below is noise.")
    return report.compare_run_sets(args, (a.command, b.command), a.sessions(), b.sessions(), notes) or stopped
