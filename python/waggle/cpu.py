# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.

"""``waggle cpu``: where each zone's CPU time goes, from the ``sampling`` source.

Reads the ``cpu`` extension a session saves when it was recorded with ``WAGGLE_SOURCES=sampling``,
and gives a summary per zone for a person or an agent to read: zones ranked by their share of the
samples, beside the time and calls the profile measured, each with its hot lines and functions.
Where the run counted blocked threads too, each zone also has the time it spent blocked, what it
waited for and the line that waited, apart from its samples, which are CPU time.
``--lines`` gives every line of one zone, ``--asm`` its hottest function's machine code with the
samples on each instruction. The summary's schema is ``waggle.cpu.summary/1``; later sources add
fields to it, never change the ones here.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Any

from . import elf, machine, macho
from .findings import zone_findings
from .analysis import RunSets, RunsRow, aggregate_flat, numeric_annotation
from .session import Session
from .symbolize import KERNEL_START, Location, Result, SavedNames, module_of, own_lines, symbolize
from .waits import UNSURE, kind_of

SCHEMA = "waggle.cpu.summary/1"

#: A zone with fewer samples than this has a share a longer run could move: the summary says so.
LOW_CONFIDENCE_SAMPLES = 200

#: Hot lines and functions the summary gives each zone.
SUMMARY_TOP = 5

#: Calls inlined into a function that the text shows under it, and the least share of the zone one needs.
INLINED_TOP = 3
INLINED_PCT = 1.0

NO_ZONE = "(no zone)"

#: The kind of a wait that was over before the run could look at it, where the kernel gives no call chains.
NOT_SEEN = "not seen"

#: A diff leaves out the blocked time of a zone that spent less than this share of its time so in every run.
BLOCKED_PCT = 1.0


def add_parser(sub) -> None:
    cpu = sub.add_parser(
        "cpu",
        help="Where each zone's CPU time goes, from a session recorded with WAGGLE_SOURCES=sampling or roofline",
        description="Zones ranked by their share of the CPU samples, each with its hot lines; or one zone's lines, "
        "addresses or machine code.",
    )
    cpu.add_argument("file", help="session file recorded with WAGGLE_SOURCES=sampling, roofline, or both")
    cpu.add_argument("--session", default="-1", help="which session in a multi-session file: index or label (default: the last)")
    cpu.add_argument("--zone", metavar="NAME", help="one zone: its samples by address, or with --lines or --asm")
    view = cpu.add_mutually_exclusive_group()
    view.add_argument("--lines", action="store_true", help="with --zone: every source line with samples, and the functions")
    view.add_argument("--asm", action="store_true", help="with --zone: the hottest function's machine code, samples per instruction")
    view.add_argument("--numa", action="store_true", help="every checked block's NUMA placement over time, and the findings")
    cpu.add_argument("--line", type=int, metavar="N", help="with --asm: the function holding line N, its instructions marked")
    cpu.add_argument("--by", choices=("outer", "inner"), help="with --lines: count the functions by the one that holds the code, with "
                     "the calls inlined into it (outer, the default), or by the innermost inlined one (inner)")  # fmt: skip
    cpu.add_argument("--no-symbols", action="store_true", help="leave addresses unnamed, which is faster")
    cpu.add_argument("--machine-file", help="the machine file to read peaks from (default: WAGGLE_MACHINE_FILE, else ~/.cache/waggle/machine.json)")
    cpu.add_argument("--top", type=int, default=20, help="rows to show (default: 20; 0 for all)")
    cpu.add_argument("--format", choices=("text", "json"), default="text")
    cpu.set_defaults(action=run)


def _extension(session: Session) -> dict[str, Any]:
    ext = session.extensions.get("cpu")
    if not isinstance(ext, dict) or "sampling" not in ext:
        raise SystemExit(
            f"session {session.label!r} has no CPU samples: record it with WAGGLE_SOURCES=sampling and WAGGLE_SAVE=FILE"
        )
    return ext


def _pct(part: int, whole: int) -> float:
    return round(100.0 * part / whole, 1) if whole else 0.0


def _by_zone(ext: dict[str, Any]) -> dict[str, Counter[int]]:
    """Each zone's samples by address, summed over its threads and call paths."""
    zones: dict[str, Counter[int]] = {}
    for zone in ext.get("zones", []):
        counts = zones.setdefault(zone["path"][-1], Counter())
        for address, n in zone.get("addresses", {}).items():
            counts[int(address, 16)] += int(n)
    counts = zones.setdefault(NO_ZONE, Counter())
    for address, n in ext.get("no_zone", {}).get("addresses", {}).items():
        counts[int(address, 16)] += int(n)
    return zones


def _workers_by_zone(ext: dict[str, Any]) -> dict[str, Counter[int]]:
    """Each OpenMP region zone's samples from the other threads' shares of it, by address."""
    zones: dict[str, Counter[int]] = {}
    for zone in ext.get("zones", []):
        if workers := zone.get("workers"):
            counts = zones.setdefault(zone["path"][-1], Counter())
            for address, n in workers.get("addresses", {}).items():
                counts[int(address, 16)] += int(n)
    return zones


def _callers_by_zone(ext: dict[str, Any]) -> dict[str, Counter[tuple[int, int]]]:
    """Each zone's samples in code without line information, by (caller, callee) address."""
    zones: dict[str, Counter[tuple[int, int]]] = {}
    for zone in ext.get("zones", []):
        counts = zones.setdefault(zone["path"][-1], Counter())
        for caller, callee, n in zone.get("callers", []):
            counts[(int(caller, 16), int(callee, 16))] += int(n)
    return zones


@dataclass(frozen=True)
class Waiting:
    """Where a blocked thread was found, as addresses: where it is stopped, and the line that led
    there with the function it called, when the thread is stopped in code without lines. On Linux
    the place can be unknown, and ``call`` names the system call where no function there has a name."""

    at: int | None
    caller: int | None
    callee: int | None
    call: str = ""


def _waits(blocked: dict[str, Any] | None) -> Counter[Waiting]:
    """A ``blocked`` object's looks by place."""
    counts: Counter[Waiting] = Counter()
    for at, caller, callee, n, *call in (blocked or {}).get("waits", []):
        places = (int(a, 16) if a else None for a in (at, caller, callee))
        counts[Waiting(*places, *call)] += int(n)
    return counts


def _blocked_by_zone(ext: dict[str, Any], workers: bool = False) -> dict[str, Counter[Waiting]]:
    """The looks that found each zone's thread blocked, summed over its threads and call paths; or
    with @p workers, each OpenMP region zone's other threads'. Only zones with any."""
    zones: dict[str, Counter[Waiting]] = {}
    for zone in ext.get("zones", []):
        blocked = zone.get("blocked") or {}
        if counts := _waits(blocked.get("workers") if workers else blocked):
            zones.setdefault(zone["path"][-1], Counter()).update(counts)
    return zones


def _wait_addresses(waits: Counter[Waiting]) -> set[int]:
    return {a for w in waits for a in (w.at, w.caller, w.callee) if a is not None}


def _counts_blocked(ext: dict[str, Any] | None) -> bool:
    """Whether the run looked for blocked threads, so that none found means none."""
    return ext is not None and "blocked_samples" in ext["sampling"]


def _names_by_neighbor(result: Result, saved: SavedNames | None) -> Callable[[int | None], bool]:
    """Whether an address's name is that of a function beside it: a symbolizer gives one without line
    information the nearest symbol before it, which in a C library stripped to its exported names is
    often another function's. The session's own names, where it has any, know where functions end."""

    def by_neighbor(address: int | None) -> bool:
        location = result.locations.get(address) if address is not None else None
        return bool(saved) and location is not None and not any(f.line for f in location.frames) and not saved.at(address)

    return by_neighbor


def wait_lines(waits: Counter[Waiting], ms: float, result: Result, top: int = 0, saved: SavedNames | None = None) -> list[dict[str, Any]]:
    """Blocked time by what was waited for and the line that waited, each look worth @p ms, as a
    share of @p waits' time, most first. ``function`` holds the line, and ``waits_in`` is the function
    it called, or the one the thread is stopped in. Of a line inlined from another file, as a library
    header's is, ``called_from`` is the innermost line in the file of the function that holds the code.
    @p saved are the names the session saved."""
    total = sum(waits.values())
    by_neighbor = _names_by_neighbor(result, saved)
    # A short wait is over before its system call can be read; longer ones at the same address tell it,
    # unless they differ: newer C libraries make many of their calls from one place.
    calls_at: dict[int | None, set[str]] = {}
    for wait in waits:
        if wait.call:
            calls_at.setdefault(wait.at, set()).add(wait.call)
    call_at = {at: next(iter(calls)) for at, calls in calls_at.items() if len(calls) == 1}
    lines: Counter[tuple[str, str, int, str, str, tuple[str, str, int] | None]] = Counter()
    for wait, n in waits.items():
        if wait.at is None:
            lines[(NOT_SEEN, "", 0, "", "", None)] += n
            continue
        call = wait.call or call_at.get(wait.at, "")
        stopped, called = ("" if a is None or by_neighbor(a) else result.locations.get(a, Location(a)).function for a in (wait.at, wait.callee))
        # Without a line that led there, the place itself: a thread can block in the program's own
        # code, on a page not yet in memory.
        where = wait.caller if wait.caller is not None else wait.at
        location = result.locations.get(where, Location(where))
        file, line, function = _line_key(location)
        # Not the outermost line itself: a compiler wraps an OpenMP region's body in a function whose
        # only line is the pragma's.
        own = next((f for f in location.frames if f.file == location.frames[-1].file), None)
        source = (own.function, own.file, own.line) if own is not None and own is not location.inner else None
        kind = kind_of(stopped, called, call)
        if kind in UNSURE:
            # The line's own code can be a header's, whose function was inlined there and says more.
            kind = next((k for f in location.frames[:-1] if (k := kind_of(f.function)) not in UNSURE), kind)
        if wait.caller is None and not stopped:
            function = f"{Path(location.module).name}+{location.offset:#x}" if location.module else function
        lines[(kind, file, line, function, called or stopped or call or function, source)] += n
    rows = []
    for (kind, file, line, function, within, source), n in sorted(lines.items(), key=lambda item: (-item[1], item[0][:5], item[0][5] or ("", "", 0))):
        row = {"kind": kind, "file": file or None, "line": line or None, "function": function, "waits_in": within,
               "samples": n, "ms": round(n * ms, 3), "pct": _pct(n, total)}  # fmt: skip
        if source is not None:
            row["called_from"] = {"function": source[0], "file": source[1] or None, "line": source[2] or None}
        rows.append(row)
    return rows[:top] if top else rows


def _saved_names(ext: dict[str, Any] | None) -> SavedNames | None:
    functions = (ext or {}).get("functions")
    return SavedNames(functions) if functions else None


def _caller_addresses(callers: Counter[tuple[int, int]]) -> set[int]:
    return {a for pair in callers for a in pair}


def _symbols(ext: dict[str, Any], addresses: set[int], wanted: bool) -> Result:
    if not wanted:
        return Result(locations={a: Location(a) for a in addresses})
    return symbolize(ext.get("modules", []), sorted(addresses), ext.get("functions"))


def _symbols_note(result: Result) -> dict[str, Any]:
    return {"tool": result.tool, "problems": result.problems}


def _line_key(location: Location) -> tuple[str, int, str]:
    inner = location.inner
    if inner is None or not inner.file:
        return ("", 0, location.function)
    return (inner.file, inner.line, inner.function)


def hot_lines(counts: Counter[int], result: Result, top: int = 0) -> list[dict[str, Any]]:
    """Samples by source line, as a share of @p counts' samples, most first. A line inside inlined
    code also names the function and line it was compiled into; ``moved`` counts the line's samples
    taken on instructions with no line of their own (see :mod:`waggle.symbolize`)."""
    total = sum(counts.values())
    lines: Counter[tuple[str, int, str]] = Counter()
    moved: Counter[tuple[str, int, str]] = Counter()
    into: dict[tuple[str, int, str], tuple[str, str, int]] = {}
    for address, n in counts.items():
        location = result.locations.get(address, Location(address))
        key = _line_key(location)
        lines[key] += n
        if location.line_from:
            moved[key] += n
        outer = location.outer
        if outer is not None and len(location.frames) > 1:
            into.setdefault(key, (outer.function, outer.file, outer.line))
    rows = []
    for (file, line, function), n in sorted(lines.items(), key=lambda item: (-item[1], item[0])):
        row: dict[str, Any] = {"file": file or None, "line": line or None, "function": function, "samples": n, "samples_pct": _pct(n, total)}
        if (key := (file, line, function)) in into:
            row["inlined_into"] = {"function": into[key][0], "file": into[key][1] or None, "line": into[key][2] or None}
        if moved[key]:
            # Samples on instructions with no line of their own, credited to the next one's line.
            row["moved"] = moved[key]
        rows.append(row)
    return rows[:top] if top else rows


def caller_lines(callers: Counter[tuple[int, int]], total: int, result: Result, top: int = 0) -> list[dict[str, Any]]:
    """Samples in code without line information (a library, the vDSO), by the line that called
    into it and the function it called, as a share of the zone's @p total samples, most first."""
    lines: Counter[tuple[str, int, str, str]] = Counter()
    for (caller, callee), n in callers.items():
        file, line, function = _line_key(result.locations.get(caller, Location(caller)))
        lines[(file, line, function, result.locations.get(callee, Location(callee)).function)] += n
    rows = [
        {"file": file or None, "line": line or None, "function": function, "callee": callee, "samples": n, "samples_pct": _pct(n, total)}
        for (file, line, function, callee), n in sorted(lines.items(), key=lambda item: (-item[1], item[0]))
    ]
    return rows[:top] if top else rows


def hot_functions(counts: Counter[int], result: Result, top: int = 0) -> list[dict[str, Any]]:
    """Samples by the innermost function, for a first look."""
    total = sum(counts.values())
    functions: Counter[str] = Counter()
    for address, n in counts.items():
        functions[result.locations.get(address, Location(address)).function] += n
    rows = [
        {"function": f, "samples": n, "samples_pct": _pct(n, total)}
        for f, n in sorted(functions.items(), key=lambda item: (-item[1], item[0]))
    ]
    return rows[:top] if top else rows


def outer_functions(counts: Counter[int], result: Result, top: int = 0) -> list[dict[str, Any]]:
    """Samples by the function that holds the code once inlining is undone, most first. ``inlined``
    splits a function's samples by the calls inlined straight into it, each with the file and line
    of the call, since a compiler's name for a lambda (``$_5``) says little; the function's samples
    beyond those are in its own code. Shares are of @p counts' samples throughout."""
    total = sum(counts.values())
    functions: Counter[str] = Counter()
    inlined: dict[str, Counter[tuple[str, int, str]]] = {}
    for address, n in counts.items():
        location = result.locations.get(address, Location(address))
        outer = location.outer
        name = outer.function if outer is not None and outer.function else location.function
        functions[name] += n
        if outer is not None and len(location.frames) > 1:
            inlined.setdefault(name, Counter())[(outer.file, outer.line, location.frames[-2].function)] += n
    rows = []
    for name, n in sorted(functions.items(), key=lambda item: (-item[1], item[0])):
        row: dict[str, Any] = {"function": name, "samples": n, "samples_pct": _pct(n, total)}
        if calls := inlined.get(name):
            row["inlined"] = [
                {"file": file or None, "line": line or None, "function": function, "samples": m, "samples_pct": _pct(m, total)}
                for (file, line, function), m in sorted(calls.items(), key=lambda item: (-item[1], item[0]))
            ]
        rows.append(row)
    return rows[:top] if top else rows


_ROOFLINE_COUNTERS = ("fp64_flops", "fp32_flops", "llc_miss_bytes")


def _inclusive_totals(session: Session) -> dict[str, tuple[float, dict[str, int]]]:
    """Each zone's inclusive time and roofline counters, summed over its outermost calls on every
    thread: both are measured from a zone's open to its close, children and all, so a call inside
    another of the same name is already counted in it."""
    totals: dict[str, tuple[float, dict[str, int]]] = {}
    if session.snapshot is None:
        return totals
    for thread in session.snapshot.threads.values():
        pending = [(child, frozenset()) for child in thread.children]
        while pending:
            node, above = pending.pop()
            if node.name not in above:
                ms, counters = totals.get(node.name, (0.0, {}))
                counters = dict(counters)
                for name in _ROOFLINE_COUNTERS:
                    if isinstance(value := (node.counters or {}).get(name), dict):
                        counters[name] = counters.get(name, 0) + int(value.get("total", 0))
                # Work hints are per call: each call's, times the calls.
                for hint in ("work.flops", "work.bytes"):
                    if (per_call := numeric_annotation(node.annotations or {}, hint)) is not None:
                        counters[hint] = counters.get(hint, 0) + int(per_call * node.call_count)
                totals[node.name] = (ms + node.inclusive_ms, counters)
            pending += [(child, above | {node.name}) for child in node.children]
    return totals


def _roofline(inclusive_ms: float, counters: dict[str, int]) -> dict[str, Any]:
    """A zone's FLOPs and estimated DRAM bytes from the roofline source's counters, per second of
    its inclusive time: the counters are read as it opens and closes, so they include its children."""
    out: dict[str, Any] = {}
    seconds = inclusive_ms / 1e3
    total = lambda name: counters.get(name, 0)  # noqa: E731
    for precision in ("fp64", "fp32"):
        if f"{precision}_flops" in counters:
            flops = total(f"{precision}_flops")
            out["compute"] = {"flops": flops, "gflops": round(flops / seconds / 1e9, 3) if seconds else None, "precision": precision}
    if "llc_miss_bytes" in counters:
        nbytes = total("llc_miss_bytes")
        out["memory"] = {"bytes": nbytes, "gbs": round(nbytes / seconds / 1e9, 3) if seconds else None, "source": "llc_misses"}
    if "compute" in out and "memory" in out and out["memory"]["bytes"]:
        out["intensity"] = round(out["compute"]["flops"] / out["memory"]["bytes"], 3)
    return out


def _efficiency(zone: dict[str, Any], inclusive_ms: float, counters: dict[str, int], peak: dict[str, Any]) -> None:
    """Add to @p zone what its counts and work hints mean against the machine's @p peak. A zone's
    counters are its own thread's, so its FLOP rate is per second of thread time, against one core's
    peak; its work hints are the whole operation's, against the whole machine's."""
    compute, memory = zone.get("compute"), zone.get("memory")
    precision = compute["precision"] if compute else "fp64"
    if compute and compute.get("gflops") is not None and peak.get(f"{precision}_gflops_per_core"):
        compute["peak_pct"] = round(100.0 * compute["gflops"] / peak[f"{precision}_gflops_per_core"], 1)
    work_flops, work_bytes = counters.get("work.flops"), counters.get("work.bytes")
    if work_flops and compute:
        compute["redundant_flops"] = round(compute["flops"] / work_flops, 3)
    if work_bytes and memory and memory["bytes"]:
        memory["byte_efficiency"] = round(work_bytes / memory["bytes"], 3)
    flop_s = (work_flops or 0) / (peak.get(f"{precision}_gflops", 0) * 1e9) if peak.get(f"{precision}_gflops") else 0.0
    byte_s = (work_bytes or 0) / (peak.get("dram_gbs", 0) * 1e9) if peak.get("dram_gbs") else 0.0
    # The gap and which roof the work meets first need the machine's peaks. Without hints a zone's
    # own counts cannot say which: one that does little of either sits under both roofs.
    if (work_flops or work_bytes) and max(flop_s, byte_s) > 0:
        zone["gap_to_ideal"] = round(inclusive_ms / 1e3 / max(flop_s, byte_s), 2)
        zone["bound"] = "compute" if flop_s >= byte_s else "memory"


def _machine(session: Session, ext: dict[str, Any] | None, path: str | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The summary's machine block, and the peaks to measure against, when it was calibrated."""
    recorded = (ext or {}).get("machine")
    if not isinstance(recorded, dict) or not recorded:
        return None, None
    block = dict(recorded)
    entry = machine.find(recorded, path)
    if entry is None:
        block["peak"] = None
        block["note"] = "not calibrated: run waggle calibrate on this machine, or one like it, with the machine to itself"
        return block, None
    block["peak"] = entry.get("peak")
    block["calibrated"] = entry.get("calibrated")
    if entry.get("host") != recorded.get("host"):
        block["calibrated_on"] = entry.get("host")
    if not entry.get("complete", True):
        block["note"] = f"calibrated with {entry.get('threads')} of {entry.get('cpus')} CPUs: the totals are low"
    return block, entry.get("peak")


# ---- NUMA placement ------------------------------------------------------------------------------

#: A block this much on one node is placed there; the first-touch finding wants it at least.
FIRST_TOUCH_NODE_PCT = 90.0
#: ...while at least this share of the threads' CPU time ran on other nodes.
FIRST_TOUCH_OFF_NODE_PCT = 25.0
#: A block with more than this share of its pages untouched at the end.
UNTOUCHED_PCT = 50.0
#: A block this large wants huge pages...
HUGE_BLOCK_BYTES = 1 << 30
#: ...and has fewer than this share of them.
HUGE_PCT = 10.0


def _gb(nbytes: int) -> str:
    return f"{nbytes / 2**30:.1f} GB" if nbytes >= 2**30 else f"{nbytes / 2**20:.0f} MB"


def numa_report(ext: dict[str, Any] | None) -> dict[str, Any] | None:
    """Each checked block as the numa source last saw it, and the findings: first touch, untouched
    pages, thread migration and missing huge pages, each naming the zone that allocated the block
    and the numbers behind it. None when the source did not run."""
    numa = (ext or {}).get("numa")
    if not isinstance(numa, dict):
        return None
    blocks, findings = [], []
    for block in numa.get("blocks", []):
        placements = block.get("placements") or []
        if not placements:
            continue
        last = placements[-1]
        placed = sum(last["pages"])
        nodes_pct = {str(n): round(100.0 * count / placed, 1) for n, count in enumerate(last["pages"]) if count} if placed else {}
        busy = block.get("busy_s_by_node") or []
        main = max(range(len(last["pages"])), key=lambda n: last["pages"][n]) if placed else None
        off_node = sum(b for n, b in enumerate(busy) if n != main) if main is not None else 0.0
        off_pct = round(100.0 * off_node / sum(busy), 1) if sum(busy) > 0 else None
        untouched_pct = round(100.0 * last["untouched"] / last["sampled"], 1) if last["sampled"] else 0.0
        zone = block.get("zone") or "(no zone)"
        row = {"zone": zone, "thread": block.get("thread"), "address": block.get("address"), "bytes": block["bytes"],
               "freed": block.get("freed", False), "nodes_pct": nodes_pct, "untouched_pct": untouched_pct,
               "threads_off_node_pct": off_pct, "huge_pct": last.get("huge_pct", 0.0),
               "history": [{"t_ms": p["t_ms"], "pages": p["pages"], "untouched": p["untouched"]} for p in placements]}  # fmt: skip
        blocks.append(row)
        what = f"{zone} allocated {_gb(block['bytes'])}"
        if main is not None and nodes_pct.get(str(main), 0) >= FIRST_TOUCH_NODE_PCT and off_pct is not None and off_pct >= FIRST_TOUCH_OFF_NODE_PCT:
            findings.append({"kind": "first_touch", "zone": zone, "address": block.get("address"),
                             "text": f"{what}, {nodes_pct[str(main)]:.0f}% on node {main}, while {off_pct:.0f}% of the threads' CPU time "
                                     f"ran on other nodes: initialize it in parallel with the compute's schedule, or interleave it "
                                     f"(numactl --interleave)"})  # fmt: skip
        if untouched_pct > UNTOUCHED_PCT:
            findings.append({"kind": "untouched", "zone": zone, "address": block.get("address"),
                             "text": f"{what}, {untouched_pct:.0f}% of it never touched: it is larger than it needs to be, or used "
                                     f"later than it is allocated"})  # fmt: skip
        if block["bytes"] >= HUGE_BLOCK_BYTES and last.get("huge_pct", 0.0) < HUGE_PCT:
            findings.append({"kind": "no_huge_pages", "zone": zone, "address": block.get("address"),
                             "text": f"{what}, {last.get('huge_pct', 0.0):.0f}% in huge pages: enable transparent huge pages for it "
                                     f"(madvise MADV_HUGEPAGE), to cut TLB misses"})  # fmt: skip
    for move in numa.get("migrations", []):
        findings.append({"kind": "thread_migration", "zone": move["zone"], "thread": move["thread"],
                         "text": f"{move['zone']}: its thread ran on another node with the zone open ({move['count']} time(s)): bind "
                                 f"threads, for example OMP_PROC_BIND=close with OMP_PLACES=cores"})  # fmt: skip
    return {"nodes": numa.get("nodes"), "node_cpus": numa.get("node_cpus"), "passes": numa.get("passes"),
            "blocks": sorted(blocks, key=lambda b: -b["bytes"]), "findings": findings}  # fmt: skip


def summary(session: Session, *, symbols: bool = True, machine_file: str | None = None) -> dict[str, Any]:
    """The summary of @p session's CPU sources: every zone with samples, most first, with its hot
    lines, then any other zone the roofline source counted; each with its FLOPs and bytes."""
    recorded = session.extensions.get("cpu") if isinstance(session.extensions.get("cpu"), dict) else None
    ext = recorded if recorded is not None and "sampling" in recorded else None
    machine_block, peak = _machine(session, recorded, machine_file)
    profile = {}
    if session.snapshot is not None:
        profile = {n.name: n for n in aggregate_flat([c for t in session.snapshot.threads.values() for c in t.children])}
    inclusive = _inclusive_totals(session)
    counted = {name: _roofline(ms, counters) for name, (ms, counters) in inclusive.items() if _roofline(ms, counters)}
    numa = numa_report(recorded)
    if ext is None and not counted and numa is None:
        raise SystemExit(
            f"session {session.label!r} has no CPU data: record it with WAGGLE_SOURCES=sampling (or roofline, or numa) and "
            "WAGGLE_SAVE=FILE"
        )

    zones = _by_zone(ext) if ext else {NO_ZONE: Counter()}
    callers = _callers_by_zone(ext) if ext else {}
    workers = _workers_by_zone(ext) if ext else {}
    no_zone = zones.pop(NO_ZONE)
    total = sum(sum(c.values()) for c in zones.values()) + sum(no_zone.values())
    addresses = {a for c in zones.values() for a in c} | {a for c in callers.values() for a in _caller_addresses(c)}
    addresses |= {a for c in workers.values() for a in c}
    blocked = _blocked_by_zone(ext) if ext else {}
    workers_blocked = _blocked_by_zone(ext, workers=True) if ext else {}
    look_ms = 1000.0 / ext["sampling"]["rate_hz"] if _counts_blocked(ext) else 0.0
    saved = _saved_names(ext)
    addresses |= {a for side in (blocked, workers_blocked) for waits in side.values() for a in _wait_addresses(waits)}
    result = _symbols(ext, addresses, symbols and ext is not None) if ext else Result()

    sampled = [name for name, counts in sorted(zones.items(), key=lambda item: (-sum(item[1].values()), item[0])) if counts]
    # A region zone whose launching thread spent its time in its own share has only its workers'.
    sampled += sorted((n for n in workers if n not in sampled), key=lambda n: -sum(workers[n].values()))
    others = sorted((n for n in counted if n not in zones or not zones[n]), key=lambda n: -inclusive[n][0])
    # Zones whose threads were only ever found blocked.
    others += sorted((n for n in blocked.keys() | workers_blocked.keys() if n not in sampled and n not in others),
                     key=lambda n: (-sum(blocked.get(n, Counter()).values()), n))  # fmt: skip
    # Zones that allocated a checked block, after the rest.
    allocating = list(dict.fromkeys(b["zone"] for b in (numa or {}).get("blocks", [])))
    others += [n for n in allocating if n not in sampled and n not in others]
    rows = []
    for name in sampled + others:
        counts = zones.get(name, Counter())
        samples = sum(counts.values())
        zone: dict[str, Any] = {"name": name}
        if (node := profile.get(name)) is not None:
            zone["calls"] = node.call_count
            zone["time_ms"] = {"exclusive": round(node.exclusive_ms, 3), "inclusive": round(inclusive[name][0], 3)}
            zone.update(counted.get(name, {}))
            # Counted against the work's needs, with or without a calibration; against peaks with one.
            if name in inclusive:
                _efficiency(zone, *inclusive[name], peak or {})
        if ext is not None:
            zone["samples"] = samples
            zone["samples_pct"] = _pct(samples, total)
            zone["low_confidence"] = samples < LOW_CONFIDENCE_SAMPLES
        if symbols and ext is not None and samples:
            zone["hot_lines"] = hot_lines(counts, result, SUMMARY_TOP)
            if callers.get(name):
                zone["caller_lines"] = caller_lines(callers[name], samples, result, SUMMARY_TOP)
            zone["hot_functions"] = hot_functions(counts, result, SUMMARY_TOP)
            zone["outer_functions"] = outer_functions(counts, result, SUMMARY_TOP)
        if ext is not None and (theirs := workers.get(name)):
            # Counted apart: they are the workers' share zones' samples too, so in no total above.
            zone["worker_samples"] = sum(theirs.values())
            if symbols:
                zone["worker_hot_lines"] = hot_lines(theirs, result, SUMMARY_TOP)
        if _counts_blocked(ext):
            # Counted apart: the samples, and every share of them, stay CPU time.
            waits = blocked.get(name, Counter())
            looks = sum(waits.values())
            zone["blocked"] = {"samples": looks, "ms": round(looks * look_ms, 3), "pct": _pct(looks, looks + samples)}
            if symbols and looks:
                zone["blocked"]["waits"] = wait_lines(waits, look_ms, result, SUMMARY_TOP, saved)
            if theirs := workers_blocked.get(name):
                looks = sum(theirs.values())
                zone["blocked"]["workers"] = {"samples": looks, "ms": round(looks * look_ms, 3)}
                if symbols:
                    zone["blocked"]["workers"]["waits"] = wait_lines(theirs, look_ms, result, SUMMARY_TOP, saved)
        if numa is not None:
            mine = [b for b in numa["blocks"] if b["zone"] == name]
            if mine:
                zone["numa"] = [{"block_gb": round(b["bytes"] / 2**30, 3), "nodes_pct": b["nodes_pct"],
                                 "threads_off_node_pct": b["threads_off_node_pct"], "huge_pct": b["huge_pct"]} for b in mine]  # fmt: skip
        # The zone's own findings, then its blocks' placement ones.
        placement = [f["text"] for f in (numa or {}).get("findings", []) if f["zone"] == name]
        if found := zone_findings(zone) + placement:
            zone["findings"] = found
        rows.append(zone)
    data: dict[str, Any] = {"schema": SCHEMA, "machine": machine_block, "sampling": ext["sampling"] if ext else None, "zones": rows}
    if ext is not None:
        data["no_zone"] = {"samples": sum(no_zone.values()), "samples_pct": _pct(sum(no_zone.values()), total)}
        if _counts_blocked(ext):
            looks = int((ext.get("no_zone", {}).get("blocked") or {}).get("samples", 0))
            data["no_zone"]["blocked"] = {"samples": looks, "ms": round(looks * look_ms, 3)}
    if symbols and ext is not None:
        data["symbols"] = _symbols_note(result)
    if numa is not None:
        data["numa"] = {"nodes": numa["nodes"], "findings": [f["text"] for f in numa["findings"]]}
    return data


# ---- Before and after ----------------------------------------------------------------------------


def _noise_pct(node_a: Any, node_b: Any) -> float | None:
    """Three times the combined standard deviation of two zones' per-call times, as a percentage of
    the first's mean: the rule the GPU diff uses, on means, as Waggle keeps no median. This is the
    spread between the calls inside each run, not between runs, which one run a side cannot show.
    None when either ran fewer than two calls, which have no spread."""
    if node_a is None or node_b is None or min(node_a.call_count, node_b.call_count) < 2 or node_a.exclusive_ms <= 0:
        return None
    mean_a = node_a.exclusive_ms / node_a.call_count
    return round(300.0 * (node_a.stddev_ms**2 + node_b.stddev_ms**2) ** 0.5 / mean_a, 1)


#: What the CPU section compares: each figure's name, and where a zone of the summary has it.
_FIGURES = (("samples_pct", lambda z: z.get("samples_pct")),
            ("gflops", lambda z: (z.get("compute") or {}).get("gflops")),
            ("peak_pct", lambda z: (z.get("compute") or {}).get("peak_pct")),
            ("gbs", lambda z: (z.get("memory") or {}).get("gbs")),
            ("byte_efficiency", lambda z: (z.get("memory") or {}).get("byte_efficiency")),
            ("redundant_flops", lambda z: (z.get("compute") or {}).get("redundant_flops")),
            ("gap_to_ideal", lambda z: z.get("gap_to_ideal")))  # fmt: skip


def _figures(zone: dict[str, Any], node: Any) -> dict[str, float]:
    """The figures @p zone of a summary has, after its mean time per call from its profile @p node,
    as a change reads "time 0.53 to 0.20 ms"."""
    figures = {"time_ms": round(node.exclusive_ms / node.call_count, 6)} if node is not None and node.call_count else {}
    if figures and "blocked" in zone:
        figures["blocked_ms"] = round(zone["blocked"]["ms"] / node.call_count, 6)
    return figures | {name: value for name, get in _FIGURES if (value := get(zone)) is not None}


def _blocks(zones: Sequence[dict[str, Any]]) -> bool:
    """Whether a zone of several summaries was blocked enough in any of them to compare."""
    return any(z.get("blocked", {}).get("pct", 0.0) >= BLOCKED_PCT for z in zones)


def _flat(session: Session) -> dict[str, Any]:
    """The session's zones by name, over every thread."""
    return {n.name: n for n in aggregate_flat(session.snapshot.all_roots())} if session.snapshot else {}


def cpu_diff(a: Session, b: Session, machine_file: str | None = None) -> list[dict[str, Any]]:
    """Each zone's CPU numbers in session @p a and in @p b, matched by name, with how much each
    changed and whether by more than the spread between the zone's own calls."""
    sa, sb = summary(a, symbols=False, machine_file=machine_file), summary(b, symbols=False, machine_file=machine_file)
    flat_a, flat_b = _flat(a), _flat(b)
    zones_a, zones_b = {z["name"]: z for z in sa["zones"]}, {z["name"]: z for z in sb["zones"]}
    rows = []
    for name in [n for n in zones_a if n in zones_b]:
        za, zb = zones_a[name], zones_b[name]
        figures_b = _figures(zb, flat_b.get(name))
        noise = _noise_pct(flat_a.get(name), flat_b.get(name))
        for metric, va in _figures(za, flat_a.get(name)).items():
            if (vb := figures_b.get(metric)) is None or (metric == "blocked_ms" and not _blocks([za, zb])):
                continue
            change = round(100.0 * (vb - va) / va, 1) if va else None
            row = {"name": name, "metric": metric, "a": va, "b": vb, "change_pct": change}
            if metric == "samples_pct":
                # A share of samples is binomial: its noise is the samples', not the calls'.
                spread = sum((v / 100) * (1 - v / 100) / max(n, 1) for v, n in ((va, za["samples"]), (vb, zb["samples"])))
                row["noise_pct"] = round(300.0 * spread**0.5 / (va / 100), 1) if va else None
            elif metric == "blocked_ms" and noise is not None and va:
                # Counted in looks, a count of n of which varies by about its square root.
                la, lb = za["blocked"]["samples"], zb["blocked"]["samples"]
                row["noise_pct"] = max(noise, round(300.0 * (la + lb) ** 0.5 / la, 1))
            else:
                row["noise_pct"] = noise
            row["significant"] = change is not None and row["noise_pct"] is not None and abs(change) > row["noise_pct"]
            rows.append(row)
    return rows


def has_cpu_data(session: Session) -> bool:
    """Whether summary() has something to say about @p session."""
    try:
        summary(session, symbols=False)
    except SystemExit:
        return False
    return True


@dataclass
class CpuRunsRow(RunSets):
    """One CPU figure of a zone, in each run that has it."""

    metric: str
    zone_ms: float  # the time the figure is measured over: the larger of the two sides' medians
    runs_a: int  # how many runs there are, with the figure or without
    runs_b: int

    @property
    def complete(self) -> bool:
        return len(self.a) == self.runs_a and len(self.b) == self.runs_b

    def large_enough(self, min_ms: float) -> bool:
        return self.zone_ms >= min_ms

    def marked(self, min_ms: float) -> bool:
        """As for times, but never where a run lacks the figure: what it would have been is not
        known, so neither is whether the runs separate."""
        return self.complete and super().marked(min_ms)


def cpu_diff_runs(a: Sequence[Session], b: Sequence[Session], machine_file: str | None = None) -> list[CpuRunsRow]:
    """Each zone's CPU figures over two sets of runs, for the zones with CPU data on both sides, in
    the order the summaries rank them."""

    def read(session: Session) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any] | None]:
        data = summary(session, symbols=False, machine_file=machine_file)
        return {z["name"]: z for z in data["zones"]}, _flat(session), _inclusive_totals(session), data["sampling"]

    sides = [[read(s) for s in side] for side in (a, b)]
    names_a, names_b = (dict.fromkeys(name for zones, *_ in side for name in zones) for side in sides)
    rows = []
    for name in [n for n in names_a if n in names_b]:
        figures: list[list[dict[str, float]]] = []
        own_ms, whole_ms = 0.0, 0.0
        for side in sides:
            # A sampled run without a sample in the zone did measure its share: none. So did one that
            # looked for blocked threads and found none there.
            figures.append([({"samples_pct": 0.0} if sampling else {}) | ({"blocked_ms": 0.0} if "blocked_samples" in (sampling or {}) else {})
                            | _figures(zones.get(name, {}), flat.get(name)) for zones, flat, _, sampling in side])  # fmt: skip
            own_ms = max(own_ms, median(flat[name].exclusive_ms if name in flat else 0.0 for _, flat, *_ in side))
            whole_ms = max(whole_ms, median(inclusive[name][0] if name in inclusive else 0.0 for _, _, inclusive, _ in side))
        blocks = _blocks([zones.get(name, {}) for side in sides for zones, *_ in side])
        for metric in ("time_ms", *(("blocked_ms",) if blocks else ()), *(m for m, _ in _FIGURES)):
            va, vb = ([run[metric] for run in side if metric in run] for side in figures)
            if va and vb:
                # The counters behind every rate include the zone's children, so its whole time counts.
                zone_ms = own_ms if metric in ("time_ms", "blocked_ms", "samples_pct") else whole_ms
                rows.append(CpuRunsRow(name, va, vb, metric, zone_ms, len(a), len(b)))
    return rows


# ---- Functions before and after ------------------------------------------------------------------


def function_times(session: Session, zone: str | None = None, *, saved: bool = True) -> tuple[Counter[str], dict[str, str]]:
    """The samples of each function in @p session, or in its zone @p zone, by the function that holds
    the code once inlining is undone; and why any module's functions have no names. Code without a
    name is counted by its module, as its addresses mean nothing in another build. The names are
    those the program saved, which no rebuild can lose, unless @p saved is False or it saved none."""
    ext = _extension(session)
    zones, why = _by_zone(ext), {}
    counts = zones.get(zone, Counter()) if zone is not None else sum(zones.values(), Counter())
    modules, problems = ext.get("modules", []), {}
    if saved and "functions" in ext:
        names = SavedNames(ext["functions"])
        name_of = {a: names.at(a) for a in counts}
    else:
        result = _symbols(ext, set(counts), True)
        why = result.problems
        name_of = {a: outer.function if (outer := location.outer) is not None else "" for a, location in result.locations.items()}
    functions: Counter[str] = Counter()
    for address, n in counts.items():
        name = name_of.get(address, "")
        if not name:
            module = module_of(modules, address)
            path = module["path"] if module else ""
            if path in why:
                problems[path] = why[path]
            name = f"[{os.path.basename(path)}]" if path else "[kernel]" if address >= KERNEL_START else "[unknown]"
        functions[name] += n
    return functions, problems


def functions_diff(a: Sequence[Session], b: Sequence[Session], zone: str | None = None) -> tuple[list[FunctionRow], dict[str, str]]:
    """Each function's CPU time in every run of two sets, largest change between medians first, and
    why any module's functions have no names. The names all come from the same place, as a debugger
    and a symbol table can disagree about one: the programs, when every run saved them."""
    saved = all("functions" in _extension(s) for s in (*a, *b))
    problems: dict[str, str] = {}
    sides = []
    for side in (a, b):
        runs = []
        for session in side:
            counts, why = function_times(session, zone, saved=saved)
            problems |= why
            runs.append((counts, 1000.0 / session.extensions["cpu"]["sampling"]["rate_hz"]))
        sides.append(runs)
    names = {name for runs in sides for counts, _ in runs for name in counts}
    rows = [FunctionRow(name, *([counts[name] * ms for counts, ms in runs] for runs in sides), ms_a=sides[0][0][1], ms_b=sides[1][0][1]) for name in names]
    rows.sort(key=lambda r: (-abs(r.delta), r.name))
    return rows, problems


@dataclass
class FunctionRow(RunsRow):
    """A function's CPU time in each run: its samples, each worth the time between two."""

    ms_a: float  # the time a sample stands for
    ms_b: float

    @property
    def noise_ms(self) -> float:
        """For one run a side: three times what the sample counts themselves are uncertain by. A
        count of n varies by about its square root."""
        return 3.0 * (self.a[0] * self.ms_a + self.b[0] * self.ms_b) ** 0.5

    def marked(self, min_ms: float) -> bool:
        if len(self.a) == len(self.b) == 1:
            return self.large_enough(min_ms) and abs(self.delta) > self.noise_ms
        return super().marked(min_ms)


def _text_diff(rows: list[dict[str, Any]]) -> str:
    lines = ["CPU, zone by zone (* a change larger than the spread between the zone's calls):", "",
             f"{'change':>8}  {'spread':>7}  {'A':>10}  {'B':>10}  {'metric':<16} zone"]  # fmt: skip
    for r in rows:
        change = "" if r["change_pct"] is None else f"{r['change_pct']:+.1f}%"
        noise = "" if r["noise_pct"] is None else f"±{r['noise_pct']:.1f}%"
        lines.append(f"{change:>8}{'*' if r['significant'] else ' '} {noise:>7}  {r['a']:>10.4g}  {r['b']:>10.4g}  {r['metric']:<16} {r['name']}")
    return "\n".join(lines)


def _zone_counts(session: Session, name: str) -> tuple[dict[str, Any], Counter[int]]:
    ext = _extension(session)
    zones = _by_zone(ext)
    if not zones.get(name):
        if name in _blocked_by_zone(ext):
            raise SystemExit(f"no samples in zone {name!r}, whose thread was only ever found blocked: --lines shows where it waited")
        known = sorted(n for n, c in zones.items() if c and n != NO_ZONE)
        raise SystemExit(f"no samples in zone {name!r}; zones with samples: {', '.join(known) or 'none'}")
    return ext, zones[name]


def zone_addresses(session: Session, name: str, *, symbols: bool = True) -> dict[str, Any]:
    """Zone @p name's samples by instruction address, summed over its threads and call paths."""
    ext, counts = _zone_counts(session, name)
    result = _symbols(ext, set(counts), symbols)
    samples = sum(counts.values())
    rows = []
    for address, n in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        row: dict[str, Any] = {"address": f"{address:#x}", "samples": n, "samples_pct": _pct(n, samples)}
        if symbols:
            location = result.locations[address]
            row["function"] = location.function
            if location.inner is not None and location.inner.file:
                row["file"], row["line"] = location.inner.file, location.inner.line
        rows.append(row)
    data: dict[str, Any] = {
        "schema": SCHEMA,
        "name": name,
        "samples": samples,
        "low_confidence": samples < LOW_CONFIDENCE_SAMPLES,
        "addresses": rows,
    }
    if symbols:
        data["symbols"] = _symbols_note(result)
    return data


def zone_lines(session: Session, name: str) -> dict[str, Any]:
    """Every source line and function with samples in zone @p name, and every line it waited at."""
    waits = (_waits(_extension(session).get("no_zone", {}).get("blocked")) if name == NO_ZONE
             else _blocked_by_zone(_extension(session)).get(name, Counter()))  # fmt: skip
    # A zone that only ever waited has no samples, and its waits to show all the same.
    ext, counts = _zone_counts(session, name) if not waits else (_extension(session), _by_zone(_extension(session)).get(name, Counter()))
    callers = _callers_by_zone(ext).get(name, Counter())
    result = _symbols(ext, set(counts) | _caller_addresses(callers) | _wait_addresses(waits), True)
    samples = sum(counts.values())
    look_ms = 1000.0 / ext["sampling"]["rate_hz"]
    looks = sum(waits.values())
    blocked = {"blocked": {"samples": looks, "ms": round(looks * look_ms, 3), "pct": _pct(looks, looks + samples),
                           "waits": wait_lines(waits, look_ms, result, saved=_saved_names(ext))}} if _counts_blocked(ext) else {}  # fmt: skip
    if blocked and (note := ext["sampling"].get("blocked_note")):
        blocked["blocked"]["blocked_note"] = note
    return {
        "schema": SCHEMA,
        "name": name,
        "samples": samples,
        "low_confidence": samples < LOW_CONFIDENCE_SAMPLES,
        "hot_lines": hot_lines(counts, result),
        "caller_lines": caller_lines(callers, samples, result),
        "hot_functions": hot_functions(counts, result),
        "outer_functions": outer_functions(counts, result),
        **blocked,
        "symbols": _symbols_note(result),
    }


_INSTRUCTION = re.compile(r"^\s*([0-9a-f]+):\s*(.*)$")
_LINE_MARK = re.compile(r"^(/.*|[A-Za-z]:\\.*|\S+\.\w+):(\d+)(?: \(discriminator \d+\))?$")


def zone_asm(session: Session, name: str, line: int | None = None) -> dict[str, Any]:
    """The machine code of zone @p name's hottest function, or of the function holding its hottest
    address on source line @p line, with each instruction's samples."""
    ext, counts = _zone_counts(session, name)
    result = _symbols(ext, set(counts), True)
    candidates = counts
    if line is not None:
        on_line = Counter({a: n for a, n in counts.items() if (i := result.locations[a].inner) is not None and i.line == line})
        if not on_line:
            raise SystemExit(f"zone {name!r} has no samples on line {line}")
        candidates = on_line
    hottest = result.locations[max(candidates.items(), key=lambda item: (item[1], -item[0]))[0]]
    if not hottest.module:
        raise SystemExit(f"{hottest.address:#x} is in no module the session recorded")
    if problem := result.problems.get(hottest.module):
        raise SystemExit(f"{hottest.module}: {problem}")
    if macho.is_macho(hottest.module):
        uuid = next((m.get("build_id", "") for m in ext.get("modules", []) if m.get("path") == hottest.module), "")
        function = macho.function_at(hottest.module, hottest.offset, uuid)
    else:
        function = elf.function_at(hottest.module, hottest.offset)
    if function is None:
        raise SystemExit(f"{hottest.module} has no function symbol covering {hottest.offset:#x}")
    objdump = shutil.which("objdump") or shutil.which("llvm-objdump")
    if objdump is None:
        raise SystemExit("the machine code needs objdump (or llvm-objdump) on the path")
    listing = subprocess.run(
        [objdump, "-d", "-l", "-C", "--no-show-raw-insn", f"--start-address={function.start:#x}",
         f"--stop-address={function.start + function.size:#x}", hottest.module],
        capture_output=True, text=True, timeout=300, check=False,
    ).stdout  # fmt: skip

    base = hottest.address - hottest.offset
    in_function = {a - base: n for a, n in counts.items() if function.start <= a - base < function.start + function.size}
    total = sum(counts.values())
    instructions = []
    source_line = None
    for text in listing.splitlines():
        if mark := _LINE_MARK.match(text.strip()):
            source_line = int(mark.group(2))
            continue
        if not (m := _INSTRUCTION.match(text)) or not m.group(2):
            continue
        offset = int(m.group(1), 16)
        n = in_function.get(offset, 0)
        instructions.append(
            {"address": f"{offset:#x}", "text": m.group(2).strip(), "line": source_line, "samples": n, "samples_pct": _pct(n, total)}
        )
    # objdump reads lines from DWARF in the file, which a macOS build leaves in its object files: the
    # symbolizer, which reads them there, gives each instruction its line instead.
    if instructions and all(i["line"] is None for i in instructions):
        module = next((m for m in ext.get("modules", []) if m.get("path") == hottest.module), None)
        if module is not None:
            found = own_lines(module, [int(i["address"], 16) for i in instructions])
            for i in instructions:
                i["line"] = found.get(int(i["address"], 16)) or None
    return {
        "schema": SCHEMA,
        "name": name,
        "module": hottest.module,
        # The function the code was compiled into: the outermost frame, which inlining leaves whole.
        "function": hottest.outer.function if hottest.outer is not None else hottest.function,
        "samples": sum(in_function.values()),
        "samples_pct": _pct(sum(in_function.values()), total),
        "line": line,
        "instructions": instructions,
    }


def _shown(path: str) -> str:
    """@p path relative to the current directory when it is under it, for text a person reads."""
    try:
        relative = os.path.relpath(path)
    except ValueError:  # another drive, on Windows
        return path
    return path if relative.startswith("..") else relative


def _location(row: dict[str, Any]) -> str:
    return f"{_shown(row['file'])}:{row['line']}" if row.get("file") else "(no line information)"


def _symbols_footer(note: dict[str, Any] | None) -> list[str]:
    if not note:
        return []
    lines = []
    if not note.get("tool"):
        lines.append("Addresses are unnamed: no symbolizer (llvm-symbolizer, addr2line, or atos on macOS) is on the path.")
    for path, problem in sorted(note.get("problems", {}).items()):
        lines.append(f"Not named: {path}: {problem}")
    return [""] + lines if lines else []


def _wait_text(wait: dict[str, Any]) -> str:
    if wait["kind"] == NOT_SEEN:
        return f"{NOT_SEEN}  (over too soon to tell what for)"
    # Of a line in inlined code, as a library's header is, the line in the program it came from.
    place = source if (source := wait.get("called_from")) and source.get("file") else wait
    where = f"{_location(place)}  {place['function']}" if place.get("file") else place["function"]
    return f"{wait['kind']}  {where}" + (f"  in {wait['waits_in']}" if wait["waits_in"] != wait["function"] else "")


def _blocked_note(source: dict[str, Any] | None) -> list[str]:
    """What the run could not tell of its waits, and what would give it, from the ``blocked_note`` of @p source."""
    note = (source or {}).get("blocked_note")
    return ["", f"{note[0].upper()}{note[1:]}."] if note else []


def _text_blocked(zones: list[dict[str, Any]], no_zone: dict[str, Any] | None, top: int, sampling: dict[str, Any] | None) -> list[str]:
    """The zones that waited, longest first, each with what it waited for and the line that did;
    and the threads in no zone, a pool's idle ones mostly, in one line."""
    lines: list[str] = []
    waited = sorted((z for z in zones if z.get("blocked", {}).get("samples") or "workers" in z.get("blocked", {})),
                    key=lambda z: -(z["blocked"]["ms"] + z["blocked"].get("workers", {}).get("ms", 0.0)))  # fmt: skip
    if waited:
        lines += ["", "Blocked: waiting for a lock, for I/O, or asleep, apart from the samples above", "",
                  f"{'ms':>10}  {'working':>7}  {'blocked':>7}  zone"]  # fmt: skip
    for z in waited[:top] if top else waited:
        blocked = z["blocked"]
        # A zone with no time of its own, as an OpenMP region's is, has nothing to split.
        split = f"{100 - blocked['pct']:>6.1f}%  {blocked['pct']:>6.1f}%" if blocked["samples"] or z["samples"] else f"{'':>16}"
        lines.append(f"{blocked['ms']:>10.1f}  {split}  {z['name']}")
        lines += [f"{'':>30}{w['pct']:>5.1f}%  {_wait_text(w)}" for w in blocked.get("waits", [])[:3]]
        if workers := blocked.get("workers"):
            lines.append(f"{'':>30}{workers['ms']:.1f} ms in its workers' shares:")
            lines += [f"{'':>30}{w['pct']:>5.1f}%  {_wait_text(w)}" for w in workers.get("waits", [])[:3]]
    if no_zone and no_zone["samples"]:
        lines += ["", f"Threads in no zone were blocked for {no_zone['ms']:.1f} ms in all, which is where a pool's idle threads wait."]
    return lines + (_blocked_note(sampling) if waited else [])


def _text_summary(data: dict[str, Any], top: int) -> str:
    s = data["sampling"]
    zones = data["zones"][:top] if top else data["zones"]
    # A run that looked for blocked threads has a column for them; the notes under a zone line up with its name.
    blocked = (data.get("no_zone") or {}).get("blocked")
    column = lambda text: f"  {text:>9}" if blocked is not None else ""  # noqa: E731
    busy = lambda z: f"{z['blocked']['pct']:.1f}" if "blocked" in z else ""  # noqa: E731
    pad = " " * (44 + len(column("")))
    lines = []
    if (m := data.get("machine")) is not None:
        if m.get("peak"):
            p = m["peak"]
            where = f", calibrated on {m['calibrated_on']}" if m.get("calibrated_on") else ""
            lines.append(f"{m['cpu']}: peaks {p['fp64_gflops']:.0f} GFLOP/s FP64, {p['dram_gbs']:.0f} GB/s DRAM{where}")
        if m.get("note"):
            lines.append(f"  {m['note']}")
        lines.append("")
    if s:
        how = "running threads suspended and sampled" if s["event"] == "suspend" else f"{s['event']} sampled"
        lines += [f"{how} at {s['rate_hz']} Hz on {s['threads']} thread(s): {s['samples']} samples, {s['lost']} lost", ""]
    lines.append(f"{'samples %':>9}  {'samples':>8}{column('blocked %')}  {'excl ms':>10}  {'calls':>8}  zone")
    for z in zones:
        excl = z.get("time_ms", {}).get("exclusive")
        share = f"{z['samples_pct']:>9.1f}  {z['samples']:>8}" if "samples" in z else f"{'':>9}  {'':>8}"
        lines.append(
            f"{share}{column(busy(z))}  {'' if excl is None else f'{excl:.1f}':>10}  "
            f"{z.get('calls', ''):>8}  {z['name']}{'  *' if z.get('low_confidence') else ''}"
        )
        if (compute := z.get("compute")) is not None:
            memory = z.get("memory") or {}
            text = f"{compute['gflops']} GFLOP/s {compute['precision']}"
            if memory:
                text += f"    {memory['gbs']} GB/s (estimated from last-level cache misses)"
            if "intensity" in z:
                text += f"    {z['intensity']} FLOP/byte"
            lines.append(f"{pad}{text}")
            notes = []
            if "peak_pct" in compute:
                notes.append(f"{compute['peak_pct']}% of a core's peak")
            if "redundant_flops" in compute:
                notes.append(f"{compute['redundant_flops']}x the FLOPs its work needs")
            if "byte_efficiency" in memory:
                notes.append(f"byte efficiency {memory['byte_efficiency']}")
            if "gap_to_ideal" in z:
                notes.append(f"{z['gap_to_ideal']}x its ideal time ({z['bound']} bound)")
            if notes:
                lines.append(f"{pad}{', '.join(notes)}")
        for hot in z.get("hot_lines", [])[:3]:
            lines.append(f"{pad}{hot['samples_pct']:>5.1f}%  {_location(hot)}  {hot['function']}")
        if z.get("worker_samples"):
            lines.append(f"{pad}{z['worker_samples']} samples in its workers' shares:")
            for hot in z.get("worker_hot_lines", [])[:3]:
                lines.append(f"{pad}{hot['samples_pct']:>5.1f}%  {_location(hot)}  {hot['function']}")
        for finding in z.get("findings", []):
            lines.append(f"{pad}! {finding}")
        for call in z.get("caller_lines", [])[:2]:
            lines.append(f"{pad}{call['samples_pct']:>5.1f}%  {_location(call)}  calls {call['callee']}")
    if nz := data.get("no_zone"):
        lines.append(f"{nz['samples_pct']:>9.1f}  {nz['samples']:>8}{column('')}  {'':>10}  {'':>8}  {NO_ZONE}")
    if any(z.get("low_confidence") for z in zones):
        lines += ["", f"* under {LOW_CONFIDENCE_SAMPLES} samples: a longer run gives a surer share"]
    lines += _text_blocked(data["zones"], blocked, top, s)
    return "\n".join(lines + _symbols_footer(data.get("symbols")))


def _text_addresses(data: dict[str, Any], top: int) -> str:
    rows = data["addresses"][:top] if top else data["addresses"]
    lines = [f"{data['name']}: {data['samples']} samples", "", f"{'samples %':>9}  {'samples':>8}  {'address':<18}  function"]
    lines += [f"{r['samples_pct']:>9.1f}  {r['samples']:>8}  {r['address']:<18}  {r.get('function', '')}" for r in rows]
    return "\n".join(lines + _symbols_footer(data.get("symbols")))


def _text_lines(data: dict[str, Any], top: int, by: str = "outer") -> str:
    rows = data["hot_lines"][:top] if top else data["hot_lines"]
    lines = [f"{data['name']}: {data['samples']} samples", "", f"{'samples %':>9}  {'samples':>8}  line"]
    for r in rows:
        lines.append(f"{r['samples_pct']:>9.1f}  {r['samples']:>8}  {_location(r)}  {r['function']}")
        if into := r.get("inlined_into"):
            lines.append(f"{'':>21}inlined into {into['function']}" + (f" at {_shown(into['file'])}:{into['line']}" if into.get("file") else ""))
        if r.get("moved"):
            lines.append(f"{'':>21}{r['moved']} of them on instructions with no line of their own, given the next line")
    calls = data.get("caller_lines", [])
    if calls:
        lines += ["", "Time in code without line information, by the line that called it:", "",
                  f"{'samples %':>9}  {'samples':>8}  line"]  # fmt: skip
        for r in calls[:top] if top else calls:
            lines.append(f"{r['samples_pct']:>9.1f}  {r['samples']:>8}  {_location(r)}  {r['function']}  calls {r['callee']}")
    if waits := data.get("blocked", {}).get("waits"):
        lines += ["", f"Blocked for {data['blocked']['ms']:.1f} ms, {data['blocked']['pct']:.1f}% of its time:", "", f"{'% of it':>9}  {'ms':>8}  wait"]
        lines += [f"{w['pct']:>9.1f}  {w['ms']:>8.1f}  {_wait_text(w)}" for w in (waits[:top] if top else waits)]
        lines += _blocked_note(data["blocked"])
    functions = data["hot_functions"] if by == "inner" else data["outer_functions"]
    heading = "function, innermost inlined" if by == "inner" else "function, with the calls inlined into it"
    lines += ["", f"{'samples %':>9}  {'samples':>8}  {heading}"]
    for r in functions[:top] if top else functions:
        lines.append(f"{r['samples_pct']:>9.1f}  {r['samples']:>8}  {r['function']}")
        for call in [c for c in r.get("inlined", []) if c["samples_pct"] >= INLINED_PCT][:INLINED_TOP]:
            lines.append(f"{'':>21}{call['samples_pct']:>5.1f}%  {_location(call)}  {call['function']}")
    return "\n".join(lines + _symbols_footer(data.get("symbols")))


def _text_asm(data: dict[str, Any]) -> str:
    lines = [f"{data['function']}  ({_shown(data['module'])})", f"{data['samples_pct']:.1f}% of {data['name']}'s samples", ""]
    previous = None
    for i in data["instructions"]:
        if i["line"] != previous:
            # Before the listing's first line there is nothing to tell apart; after it, an
            # instruction without a line is shown as such, not under the line before it.
            if i["line"] is not None or previous is not None:
                lines.append(f"{'':>16}" + (f"line {i['line']}" if i["line"] is not None else "no line of its own"))
            previous = i["line"]
        mark = ">" if data["line"] is not None and i["line"] == data["line"] else " "
        share = f"{i['samples_pct']:5.1f}%" if i["samples"] else ""
        lines.append(f"{mark}{share:>7} {i['samples'] or '':>6}  {i['address'][2:]:>8}:  {i['text']}")
    return "\n".join(lines)


def _text_numa(data: dict[str, Any]) -> str:
    lines = [f"{data['nodes']} NUMA nodes, {data['passes']} passes", "", f"{'size':>9}  {'off-node CPU':>12}  {'huge':>5}  nodes  zone"]
    for b in data["blocks"]:
        nodes = ", ".join(f"{n}: {pct:.0f}%" for n, pct in b["nodes_pct"].items()) or "untouched"
        off = "" if b["threads_off_node_pct"] is None else f"{b['threads_off_node_pct']:.0f}%"
        lines.append(f"{_gb(b['bytes']):>9}  {off:>12}  {b['huge_pct']:>4.0f}%  {nodes}  {b['zone']}{'  (freed)' if b['freed'] else ''}")
    if data["findings"]:
        lines += ["", "Findings:"] + [f"  {f['text']}" for f in data["findings"]]
    return "\n".join(lines)


def run(args: argparse.Namespace) -> int:
    from .report import _load, _pick

    if (args.lines or args.asm) and not args.zone:
        raise SystemExit("--lines and --asm take a zone: --zone NAME")
    if args.line is not None and not args.asm:
        raise SystemExit("--line goes with --asm")
    if args.by is not None and not args.lines:
        raise SystemExit("--by goes with --lines")
    session = _pick(_load(args.file), args.session)
    if args.numa:
        data = numa_report(session.extensions.get("cpu") if isinstance(session.extensions.get("cpu"), dict) else None)
        if data is None:
            raise SystemExit(f"session {session.label!r} has no NUMA placement: record it with WAGGLE_SOURCES=numa and WAGGLE_SAVE=FILE")
        print(json.dumps(data, indent=2) if args.format == "json" else _text_numa(data))
        return 0
    if args.asm:
        data = zone_asm(session, args.zone, args.line)
        text = _text_asm(data)
    elif args.lines:
        data = zone_lines(session, args.zone)
        text = _text_lines(data, args.top, args.by or "outer")
    elif args.zone:
        data = zone_addresses(session, args.zone, symbols=not args.no_symbols)
        text = _text_addresses(data, args.top)
    else:
        data = summary(session, symbols=not args.no_symbols, machine_file=args.machine_file)
        text = _text_summary(data, args.top)
    print(json.dumps(data, indent=2) if args.format == "json" else text)
    return 0
