# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.

"""``waggle report`` and ``waggle diff``: saved sessions without the viewer.

For scripts and CI: the same hotspot table and session comparison the viewer shows, as
text, CSV or JSON. Reads every session-file shape the viewer loads (``WAGGLE_SAVE`` or a library's save option,
and the viewer's own saves, single or multi-session). Needs no Textual.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from .analysis import (
    MIN_CHANGE_PCT,
    BenchmarkRow,
    RunSets,
    RunsRow,
    aggregate_flat,
    chance_of_separation,
    compare_benchmarks,
    compare_runs,
    compare_snapshots,
    name_matches,
    same_work,
    walk,
)
from .conditions import Comparability, comparability, describe, order_of_runs
from .session import Session, read_session_file, session_from_dict

if TYPE_CHECKING:
    from .cpu import CpuRunsRow


def add_parsers(sub) -> None:
    rep = sub.add_parser("report", help="Hotspots or the call tree of a saved session")
    rep.add_argument("file", help="session file (WAGGLE_SAVE or a library's save option, or the viewer's Save)")
    rep.add_argument("--session", default="-1", help="which session in a multi-session file: index or label (default: the last)")
    rep.add_argument("--thread", help="only threads whose name matches this regex")
    rep.add_argument("--filter", default="", help="only zones whose name matches this regex")
    rep.add_argument("--tree", action="store_true", help="the call tree instead of the flat hotspot table")
    rep.add_argument("--top", type=int, default=20, help="rows of the hotspot table (default: 20; 0 for all)")
    rep.add_argument("--format", choices=("text", "csv", "json"), default="text")
    rep.set_defaults(action=report)

    diff = sub.add_parser(
        "diff",
        help="Compare two saved sessions zone by zone",
        description="Compare two sessions: A and B are files, or one file holding several sessions "
        "(then the first and last are compared unless --sessions picks two). With --runs, two files of "
        "several runs each.",
    )
    diff.add_argument("files", nargs="+", metavar="FILE", help="one or two session files")
    diff.add_argument(
        "--runs",
        action="store_true",
        help="compare all the runs in each file: medians, marking (*) a change only when every run of one side beats every run of the other",
    )
    diff.add_argument("--sessions", nargs=2, metavar=("A", "B"), help="index or label of each session to compare")
    add_comparison_arguments(diff)
    diff.set_defaults(action=diff_sessions)

    from . import bench, calibrate, cpu

    bench.add_parser(sub)
    cpu.add_parser(sub)
    calibrate.add_parser(sub)


def add_comparison_arguments(parser: argparse.ArgumentParser) -> None:
    """What ``diff`` and ``bench`` both take: which part of a comparison to print, how, and what to check."""
    parser.add_argument("--filter", default="", help="only zones whose name matches this regex")
    parser.add_argument("--top", type=int, default=0, help="only the N largest changes (default: all)")
    parser.add_argument("--format", choices=("text", "csv", "json"), default="text")
    parser.add_argument(
        "--fail-above",
        type=float,
        metavar="PCT",
        help="exit 1 if any zone's exclusive time grew by more than PCT percent (zones under --min-ms ignored), or, with several runs of each, any benchmark's time per call",
    )
    parser.add_argument("--min-ms", type=float, default=1.0, help="ignore zones below this in A for --fail-above; with several runs of each, mark none below it on both sides (default: 1)")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 if the runs may not be comparable: on battery, on a busy machine, with other settings, ...",
    )
    parser.add_argument(
        "--cpu",
        action="store_true",
        help="only the CPU section: each zone's samples, FLOP rate, bandwidth and efficiencies before and after "
        "(text output adds it after the times whenever both sessions have CPU data)",
    )
    parser.add_argument(
        "--functions",
        action="store_true",
        help="only the functions: the CPU time of each before and after, from the samples of a WAGGLE_SOURCES=sampling run",
    )
    parser.add_argument("--zone", metavar="NAME", help="with --functions: only the samples in this zone, its children's left out")


def _load(path: str) -> list[Session]:
    sessions = [session_from_dict(record, f"s{i}", path) for i, record in enumerate(read_session_file(path))]
    if not sessions:
        raise SystemExit(f"{path}: no sessions")
    return sessions


def _pick(sessions: list[Session], which: str) -> Session:
    try:
        return sessions[int(which)]
    except ValueError:
        pass
    except IndexError:
        raise SystemExit(f"no session {which}; the file holds {len(sessions)}") from None
    for session in sessions:
        if session.label == which:
            return session
    raise SystemExit(f"no session labelled {which!r}; labels: {', '.join(s.label for s in sessions)}")


def _emit(rows: list[dict], columns: list[str], fmt: str, title: str = "") -> None:
    if fmt == "json":
        print(json.dumps(rows, indent=2))
        return
    if fmt == "csv":
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=columns, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        sys.stdout.write(out.getvalue())
        return
    if title:
        print(title)
    if not rows:
        print("(no zones)")
        return
    cells = [[_cell(row[c]) for c in columns] for row in rows]
    widths = [max(len(c), *(len(r[i]) for r in cells)) for i, c in enumerate(columns)]
    numeric = [all(isinstance(row[c], (int, float)) or row[c] is None for row in rows) for c in columns]
    print("  ".join(c.rjust(w) if n else c.ljust(w) for c, w, n in zip(columns, widths, numeric)).rstrip())
    for r in cells:
        print("  ".join(v.rjust(w) if n else v.ljust(w) for v, w, n in zip(r, widths, numeric)).rstrip())


def _cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value)


def report(args: argparse.Namespace) -> int:
    session = _pick(_load(args.file), args.session)
    if session.snapshot is None:
        raise SystemExit(f"session {session.label!r} has no profile data")
    threads = [t for t in session.snapshot.threads.values() if not args.thread or name_matches(t.label, args.thread)]
    title = f"{session.label}  ({len(threads)} thread(s))\n{describe(session)}"
    if args.tree:
        rows = [
            {"thread": t.label, "depth": depth, "name": "  " * depth + node.name, "calls": node.call_count,
             "exclusive_ms": node.exclusive_ms, "inclusive_ms": node.inclusive_ms, "mean_ms": node.mean_ms}
            for t in threads
            for node, depth in walk(t.children)
            if name_matches(node.name, args.filter)
        ]  # fmt: skip
        if args.format != "text":
            for row in rows:
                row["name"] = row["name"].strip()
        _emit(rows, ["thread", "name", "calls", "exclusive_ms", "inclusive_ms", "mean_ms"], args.format, title)
        return 0
    flat = sorted(aggregate_flat([n for t in threads for n in t.children]), key=lambda n: n.exclusive_ms, reverse=True)
    total = sum(n.exclusive_ms for n in flat) or 1.0
    flat = [n for n in flat if name_matches(n.name, args.filter)]
    rows = [
        {"name": n.name, "pct": n.exclusive_ms / total * 100.0, "exclusive_ms": n.exclusive_ms,
         "calls": n.call_count, "mean_ms": n.mean_ms, "inclusive_ms": n.inclusive_ms}
        for n in (flat[: args.top] if args.top else flat)
    ]  # fmt: skip
    _emit(rows, ["pct", "exclusive_ms", "calls", "mean_ms", "name"], args.format, title)
    return 0


def _heading(a: Session, b: Session) -> list[str]:
    width = max(len(a.label), len(b.label))
    return [f"{name}: {s.label.ljust(width)}  {describe(s)}" for name, s in (("A", a), ("B", b))]


def _say(args: argparse.Namespace, heading: list[str], found: Comparability) -> None:
    """What a comparison starts with: what is compared, and what stands between the two sides."""
    if args.format == "text":
        lines = heading
        if found.notes:
            lines += ["", *found.notes]
        if found.warnings:
            lines += ["", "These runs may not be comparable:", *(f"  {w}" for w in found.warnings)]
        print("\n".join([*lines, ""]))
    else:  # for a program to read, so what a person should know goes beside it
        for line in [*found.notes, *(f"may not be comparable: {w}" for w in found.warnings)]:
            print(line, file=sys.stderr)


def _exit_code(args: argparse.Namespace, found: Comparability, grew: list[tuple[str, float]], what: str = "zone") -> int:
    """1, saying why, when a check the arguments ask for fails; @p grew has the zones, or whatever
    @p what says, that slowed down by more than ``--fail-above``, in percent."""
    sys.stdout.flush()  # so that what follows on standard error comes after it in a log
    if grew:
        names = ", ".join(f"{name} (+{pct:.1f}%)" for name, pct in grew[:10])
        print(f"{len(grew)} {what}(s) grew by more than {args.fail_above:g}%: {names}", file=sys.stderr)
    unfair = args.strict and bool(found.warnings)
    if unfair:
        print(f"--strict: {len(found.warnings)} reason(s) these runs may not be comparable", file=sys.stderr)
    return 1 if grew or unfair else 0


def check_comparison_arguments(args: argparse.Namespace) -> None:
    if args.functions and args.cpu:
        raise SystemExit("--functions and --cpu are each a comparison of their own; give one")
    if args.zone is not None and not args.functions:
        raise SystemExit("--zone goes with --functions; --filter picks zones by name")


def diff_sessions(args: argparse.Namespace) -> int:
    if len(args.files) > 2:
        raise SystemExit("diff takes one or two files")
    check_comparison_arguments(args)
    if args.runs:
        return _diff_runs(args)
    if len(args.files) == 2:
        a_all, b_all = _load(args.files[0]), _load(args.files[1])
        picks = args.sessions or ("-1", "-1")
        a, b = _pick(a_all, picks[0]), _pick(b_all, picks[1])
    else:
        sessions = _load(args.files[0])
        if len(sessions) < 2 and not args.sessions:
            raise SystemExit(f"{args.files[0]} holds one session; give a second file")
        a, b = (_pick(sessions, w) for w in (args.sessions or ("0", "-1")))
    found = comparability([a], [b])
    if a.benchmarks and b.benchmarks and not same_work([a.benchmarks, b.benchmarks]):
        found.warnings.append(f"{_OTHER_WORK}; --runs compares the time of one call")
    _say(args, _heading(a, b), found)
    if args.functions:
        _compare_functions(args, [a], [b])
    else:
        _compare(args, a, b)
    return _exit_code(args, found, _grew(args, a, b))


def _ms(value: float) -> str:
    """Milliseconds, or nanoseconds, to about four digits."""
    return f"{value:.{0 if value >= 1000 else 1 if value >= 100 else 2 if value >= 10 else 3}f}"


def _count(value: float) -> str:
    return f"{value:.0f}" if value >= 10 else f"{value:.2g}"


#: Why totals say nothing about two sides' speed.
_OTHER_WORK = "The runs called their benchmarks a different number of times, so the totals of zones and functions differ whatever the speed"


def _diff_runs(args: argparse.Namespace) -> int:
    """Compare every run in one file with every run in the other."""
    if len(args.files) != 2:
        raise SystemExit("--runs takes two files, one for the runs of each side")
    if args.sessions:
        raise SystemExit("--runs takes every session in each file; leave out --sessions")
    a, b = _load(args.files[0]), _load(args.files[1])
    for path, side in zip(args.files, (a, b)):
        for i, session in enumerate(side):
            if session.snapshot is None:
                raise SystemExit(f"{path}: session {i} has no profile data")
    return compare_run_sets(args, args.files, a, b)


def _without(what: Callable[[Session], bool], a: list[Session], b: list[Session]) -> list[str]:
    """The runs for which @p what does not hold, by name."""
    return [f"run {i} of {name}" if len(side) > 1 else name for name, side in (("A", a), ("B", b)) for i, s in enumerate(side, 1) if not what(s)]


def check_data(args: argparse.Namespace, a: list[Session], b: list[Session]) -> None:
    """Exit, saying why, when the runs lack what ``--cpu`` or ``--functions`` compares."""
    from .cpu import has_cpu_data

    if (args.cpu or args.functions) and any(s.benchmarks.keys() != a[0].benchmarks.keys() for s in (*a, *b)):
        raise SystemExit("--cpu and --functions compare totals, so every run has to have the same benchmarks; pick them with the program's --filter")
    if args.cpu and (lacking := _without(has_cpu_data, a, b)):
        raise SystemExit(f"--cpu needs CPU data in every run: record them with WAGGLE_SOURCES=sampling, roofline or numa (none in {', '.join(lacking)})")
    if args.functions and (lacking := _without(lambda s: "sampling" in (s.extensions.get("cpu") or {}), a, b)):
        raise SystemExit(f"--functions needs samples in every run: record them with WAGGLE_SOURCES=sampling (none in {', '.join(lacking)})")


def compare_run_sets(args: argparse.Namespace, names: Sequence[str], a: list[Session], b: list[Session], notes: Sequence[str] = ()) -> int:
    """Print the comparison of two sets of runs, called @p names, and give back the exit code."""
    single = [name for name, side in (("A", a), ("B", b)) if len(side) < 2]
    if single and args.fail_above is not None:
        raise SystemExit(f"--fail-above with --runs needs at least two runs on each side; only one in {' and '.join(single)}")

    from .cpu import has_cpu_data

    found = comparability(a, b)
    found.notes[:0] = notes
    check_data(args, a, b)
    lacking = _without(has_cpu_data, a, b)
    if lacking and len(lacking) < len(a) + len(b) and args.format == "text" and not args.functions:
        found.notes.append(f"There is no CPU section, as it needs CPU data in every run: none in {', '.join(lacking)}.")
    first = order_of_runs(a, b)
    if first and not single:
        second = "B" if first == "A" else "A"
        found.notes.append(
            f"Every {first} run came before every {second} run, so a machine that warmed up or slowed down in between "
            f"would look like a change. Interleave them: A, B, A, B."
        )
    of_a, of_b = [s.benchmarks for s in a], [s.benchmarks for s in b]
    benchmarks = compare_benchmarks(of_a, of_b) if all((*of_a, *of_b)) else []
    comparable = not any((*of_a, *of_b)) or same_work([*of_a, *of_b])
    if not comparable:
        if args.cpu or args.functions:
            raise SystemExit(f"{_OTHER_WORK}; 'waggle bench' makes them the same")
        found.notes.append(f"{_OTHER_WORK}, and are left out. 'waggle bench' makes them the same.")
        compared = {r.name for r in benchmarks}
        if alone := [name for name in dict.fromkeys(name for run in (*of_a, *of_b) for name in run) if name not in compared]:
            found.notes.append(f"Not in every run, so not compared: {', '.join(alone)}")
    counts = [f"{len(side)} run{'s' if len(side) > 1 else ''}" for side in (a, b)]
    interleaved = ", interleaved with A's" if first == "" and not single else ""
    _say(args, [f"A: {names[0]}, {counts[0]}", f"B: {names[1]}, {counts[1]}{interleaved}"], found)

    rows = [r for r in compare_runs([s.snapshot for s in a], [s.snapshot for s in b]) if name_matches(r.name, args.filter)]
    benchmarks = [r for r in benchmarks if name_matches(r.name, args.filter)]
    checked, what = (benchmarks, "benchmark") if any((*of_a, *of_b)) else (rows, "zone")
    if args.functions:
        _compare_functions(args, a, b)
    elif what == "benchmark" and not args.cpu:
        _compare_benchmarks(args, len(a), len(b), benchmarks)
        if comparable and args.format == "text":
            print()
            _compare_runs(args, a, b, rows)
    else:
        _compare_runs(args, a, b, rows)
    grew = [(r.name, r.delta_pct) for r in checked if r.marked(args.min_ms) and r.delta_pct is not None]
    return _exit_code(args, found, [g for g in grew if args.fail_above is not None and g[1] > args.fail_above], what)


def _by_chance(compared: str, count: int, runs_a: int, runs_b: int) -> str:
    """What was compared, and how many of the @p count marks mean nothing."""
    if min(runs_a, runs_b) < 2:
        return f"{compared} compared; none is marked, as a single run has no measure of noise."
    return f"{compared} compared; chance alone would mark up to about {_count(count * chance_of_separation(runs_a, runs_b))} of them."


def _compare_benchmarks(args: argparse.Namespace, runs_a: int, runs_b: int, rows: list[BenchmarkRow]) -> None:
    """Print the time of one call of each benchmark, over @p runs_a and @p runs_b runs."""
    summary = _by_chance(f"{len(rows)} benchmark(s)", len(rows), runs_a, runs_b)
    shown = sorted(rows, key=lambda r: -abs(r.delta_pct or 0))[: args.top] if args.top else rows
    if args.format == "text":
        print(f"Time of one call: {summary}\n\n{_text_runs(shown, args.min_ms, 'median ns', _ms, heading='benchmark')}")
        return
    print(summary, file=sys.stderr)
    _emit(
        [
            {"delta_ns": r.delta, "delta_pct": r.delta_pct, "significant": r.marked(args.min_ms),
             "a_ns": r.median_a, "a_min_ns": min(r.a), "a_max_ns": max(r.a),
             "b_ns": r.median_b, "b_min_ns": min(r.b), "b_max_ns": max(r.b), "name": r.name}
            for r in shown
        ],
        ["delta_ns", "delta_pct", "significant", "a_ns", "a_min_ns", "a_max_ns", "b_ns", "b_min_ns", "b_max_ns", "name"],
        args.format,
    )  # fmt: skip


def _compare_runs(args: argparse.Namespace, a: list[Session], b: list[Session], rows: list[RunsRow]) -> None:
    """Print the zones of two sets of runs, @p rows, and their CPU figures."""
    from .cpu import cpu_diff_runs, has_cpu_data

    def by_chance(compared: int, what: str) -> str:
        return _by_chance(f"{compared} {what} of at least {args.min_ms:g} ms", compared, len(a), len(b))

    summary = by_chance(sum(r.large_enough(args.min_ms) for r in rows), "zone(s)")
    shown = rows[: args.top] if args.top else rows
    cpu = []
    cpu_data = all(has_cpu_data(s) for s in (*a, *b))
    if cpu_data and (args.cpu or args.format == "text"):
        cpu = [r for r in cpu_diff_runs(a, b) if name_matches(r.name, args.filter)]
    cpu_summary = by_chance(sum(r.complete and r.large_enough(args.min_ms) for r in cpu), "figure(s) of zones")
    if args.format == "text":
        if not args.cpu:
            print(f"{summary}\n\n{_text_runs(shown, args.min_ms, 'median ms', _ms)}")
            if cpu:
                print()
        if cpu or args.cpu:
            print(f"CPU, zone by zone: {cpu_summary}\n")
            print(_text_runs(cpu, args.min_ms, "median", "{:.4g}".format, _metric_and_zone, f"{'metric':<16} zone"))
    elif args.cpu:
        print(cpu_summary, file=sys.stderr)
        _emit(
            [
                {"change_pct": r.delta_pct, "significant": r.marked(args.min_ms),
                 "a": r.median_a, "a_min": min(r.a), "a_max": max(r.a), "a_runs": len(r.a),
                 "b": r.median_b, "b_min": min(r.b), "b_max": max(r.b), "b_runs": len(r.b), "metric": r.metric, "name": r.name}
                for r in cpu
            ],
            ["change_pct", "significant", "a", "a_min", "a_max", "a_runs", "b", "b_min", "b_max", "b_runs", "metric", "name"],
            args.format,
        )  # fmt: skip
    else:
        print(summary, file=sys.stderr)
        _emit(
            [
                {"delta_ms": r.delta, "delta_pct": r.delta_pct, "significant": r.marked(args.min_ms),
                 "a_ms": r.median_a, "a_min_ms": min(r.a), "a_max_ms": max(r.a),
                 "b_ms": r.median_b, "b_min_ms": min(r.b), "b_max_ms": max(r.b), "name": r.name}
                for r in shown
            ],
            ["delta_ms", "delta_pct", "significant", "a_ms", "a_min_ms", "a_max_ms", "b_ms", "b_min_ms", "b_max_ms", "name"],
            args.format,
        )  # fmt: skip


def _compare_functions(args: argparse.Namespace, a: list[Session], b: list[Session]) -> None:
    """Print each function's CPU time in the runs of @p a and of @p b, one or more a side."""
    from .cpu import functions_diff

    check_data(args, a, b)
    rows, problems = functions_diff(a, b, args.zone)
    if args.zone is not None and not rows:
        raise SystemExit(f"no samples in zone {args.zone!r} on either side")
    rows = [r for r in rows if name_matches(r.name, args.filter)]
    compared = sum(r.large_enough(args.min_ms) for r in rows)
    where = f" in {args.zone}" if args.zone is not None else ""
    summary = f"CPU time by function{where}: {compared} function(s) of at least {args.min_ms:g} ms compared"
    pair = len(a) == len(b) == 1
    if pair:
        summary += "."
    elif min(len(a), len(b)) < 2:
        summary += "; none is marked, as a single run has no measure of noise."
    else:
        summary += f"; chance alone would mark up to about {_count(compared * chance_of_separation(len(a), len(b)))} of them."
    unnamed = [f"{path}: {why}" for path, why in sorted(problems.items())]
    if args.format == "text":
        # A function of a sample or two is no news unless asked for.
        shown = rows if args.top else [r for r in rows if r.large_enough(args.min_ms)]
        print(f"{summary}\n")
        if pair:
            print(_text_runs(shown[: args.top or None], args.min_ms, "ms", _ms, heading="function",
                             mark="* a change larger than three times the uncertainty of the sample counts"))  # fmt: skip
        else:
            print(_text_runs(shown[: args.top or None], args.min_ms, "median ms", _ms, heading="function"))
        if unnamed:
            print("\nFunctions without names, counted by file:\n" + "\n".join(f"  {line}" for line in unnamed))
        return
    for line in (summary, *unnamed):
        print(line, file=sys.stderr)
    _emit(
        [
            {"delta_ms": r.delta, "delta_pct": r.delta_pct, "significant": r.marked(args.min_ms),
             "a_ms": r.median_a, "a_min_ms": min(r.a), "a_max_ms": max(r.a),
             "b_ms": r.median_b, "b_min_ms": min(r.b), "b_max_ms": max(r.b), "function": r.name}
            for r in rows[: args.top or None]
        ],
        ["delta_ms", "delta_pct", "significant", "a_ms", "a_min_ms", "a_max_ms", "b_ms", "b_min_ms", "b_max_ms", "function"],
        args.format,
    )  # fmt: skip


def _metric_and_zone(row: CpuRunsRow) -> str:
    without = [f"{len(v)} of {n} runs of {side}" for side, v, n in (("A", row.a, row.runs_a), ("B", row.b, row.runs_b)) if len(v) < n]
    return f"{row.metric:<16} {row.name}" + (f"  (only in {' and '.join(without)})" if without else "")


def _text_runs(
    rows: Sequence[RunSets],
    min_ms: float,
    middle: str,
    number: Callable[[float], str],
    label: Callable[..., str] = lambda row: row.name,
    heading: str = "zone",
    mark: str = f"* every run of one side beats every run of the other, and the medians differ by {MIN_CHANGE_PCT:g}% or more",
) -> str:
    """A table of medians and ranges, or of values for one run a side; @p middle names the value,
    @p number formats one, @p label says what a row is about under @p heading, and @p mark what
    the asterisk means."""
    if not rows:
        return f"(no {heading.split()[-1]}s)"
    pair = len(rows[0].a) == len(rows[0].b) == 1
    spread = "" if pair else " (min-max)"
    cells = [("change ", f"A {middle}{spread}", f"B {middle}{spread}", heading)]
    for r in rows:
        change = "" if r.delta_pct is None else f"{r.delta_pct:+.1f}%"
        sides = (
            number(m) if pair else f"{number(m)} ({number(min(v))}-{number(max(v))})" for m, v in ((r.median_a, r.a), (r.median_b, r.b))
        )
        cells.append((change + ("*" if r.marked(min_ms) else " "), *sides, label(r)))
    widths = [max(len(row[i]) for row in cells) for i in range(3)]
    lines = ["  ".join([*(c.rjust(w) for c, w in zip(row, widths)), row[3]]) for row in cells]
    if any(r.marked(min_ms) for r in rows):
        lines += ["", mark]
    return "\n".join(lines)


def _changes(args: argparse.Namespace, a: Session, b: Session) -> list[dict]:
    return [
        {"name": r.name, "a_ms": r.exclusive_a, "b_ms": r.exclusive_b, "delta_ms": r.delta_ms,
         "delta_pct": r.delta_pct if r.exclusive_a > 0 else None, "a_calls": r.calls_a, "b_calls": r.calls_b}
        for r in compare_snapshots(a.snapshot, b.snapshot)
        if name_matches(r.name, args.filter)
    ]  # fmt: skip


def _grew(args: argparse.Namespace, a: Session, b: Session) -> list[tuple[str, float]]:
    """The zones that grew by more than ``--fail-above``, if given, and by how many percent."""
    if args.fail_above is None:
        return []
    return [
        (r["name"], r["delta_pct"])
        for r in _changes(args, a, b)
        if r["a_ms"] >= args.min_ms and r["delta_pct"] is not None and r["delta_pct"] > args.fail_above
    ]


def _compare(args: argparse.Namespace, a: Session, b: Session) -> None:
    """Print the comparison."""
    from .cpu import _text_diff, cpu_diff

    def cpu_rows() -> list[dict] | None:
        try:
            return [r for r in cpu_diff(a, b) if name_matches(r["name"], args.filter)]
        except SystemExit:  # a session without CPU data
            return None

    if args.cpu:
        found = cpu_rows()
        if found is None:
            raise SystemExit("--cpu needs CPU data in both sessions: record them with WAGGLE_SOURCES=sampling, roofline or numa")
        if args.format == "text":
            print(_text_diff(found))
        else:
            _emit(found, ["change_pct", "noise_pct", "significant", "a", "b", "metric", "name"], args.format)
        return
    rows = _changes(args, a, b)
    shown = rows[: args.top] if args.top else rows
    _emit(shown, ["delta_ms", "delta_pct", "a_ms", "b_ms", "a_calls", "b_calls", "name"], args.format)
    if args.format == "text" and (found := cpu_rows()):
        print()
        print(_text_diff(found))
