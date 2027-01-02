# ----------------------------------------------------------------------------------------------
# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.
# ----------------------------------------------------------------------------------------------

"""``waggle cpu`` against a session with the ``cpu`` extension the sampling source saves."""

from __future__ import annotations

import asyncio
import ctypes
import importlib.util
import json
import os
import shutil
import sys
from collections import Counter

import pytest

import struct

from waggle import cpu, elf, macho, symbolize
from waggle.cli import main
from waggle.model import ProfileNode
from waggle.session import session_from_dict
from waggle.symbolize import Frame, Location, Result, module_problem, next_line, parse_atos_output, parse_gnu_output, short_name
from waggle.waits import kind_of
from waggle.widgets.panels import node_details


def _zone(name: str, ms: float, calls: int, children: list | None = None) -> dict:
    return {"name": name, "call_count": calls, "exclusive_ms": ms, "inclusive_ms": ms, "children": children or []}


SESSION = {
    "format": "waggle-session",
    "version": 1,
    "label": "sampled",
    "threads": {
        "1": {"name": "main", "children": [_zone("solve", 300.0, 1, [_zone("contract", 600.0, 40)])]},
        "2": {"name": "thread-2", "children": [_zone("contract", 150.0, 10)]},
    },
    "extensions": {
        "cpu": {
            "schema": "waggle.cpu/1",
            "sampling": {"event": "cycles", "rate_hz": 997, "threads": 3, "samples": 1000, "lost": 2},
            "zones": [
                {"thread": 1, "path": ["solve"], "samples": 250, "addresses": {"0x10": 200, "0x20": 50}},
                {"thread": 1, "path": ["solve", "contract"], "samples": 500, "addresses": {"0x30": 400, "0x40": 100}},
                {"thread": 2, "path": ["contract"], "samples": 150, "addresses": {"0x30": 150}},
            ],
            "no_zone": {"samples": 100, "addresses": {"0x99": 100}},
        }
    },
}


def test_zones_are_ranked_by_their_share_of_the_samples():
    data = cpu.summary(session_from_dict(SESSION, "s0"), symbols=False)
    assert data["schema"] == "waggle.cpu.summary/1"
    assert data["sampling"]["lost"] == 2
    # A zone's samples are summed over its threads and call paths, as the flat report sums time.
    assert [(z["name"], z["samples"], z["samples_pct"]) for z in data["zones"]] == [("contract", 650, 65.0), ("solve", 250, 25.0)]
    contract = data["zones"][0]
    assert contract["calls"] == 50
    assert contract["time_ms"] == {"exclusive": 750.0, "inclusive": 750.0}
    assert not contract["low_confidence"]
    assert data["no_zone"] == {"samples": 100, "samples_pct": 10.0}


def test_a_zone_under_200_samples_is_low_confidence():
    small = json.loads(json.dumps(SESSION))
    small["extensions"]["cpu"]["zones"][0].update(samples=150, addresses={"0x10": 100, "0x20": 50})
    data = cpu.summary(session_from_dict(small, "s0"), symbols=False)
    assert next(z for z in data["zones"] if z["name"] == "solve")["low_confidence"]


def test_one_zone_by_address():
    data = cpu.zone_addresses(session_from_dict(SESSION, "s0"), "contract", symbols=False)
    assert data["samples"] == 650
    assert data["addresses"][0] == {"address": "0x30", "samples": 550, "samples_pct": 84.6}
    assert cpu.zone_addresses(session_from_dict(SESSION, "s0"), "(no zone)", symbols=False)["samples"] == 100


def test_the_command_reads_a_saved_file(tmp_path, capsys):
    path = tmp_path / "run.json"
    path.write_text(json.dumps(SESSION))
    assert main(["cpu", str(path), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["zones"][0]["name"] == "contract"
    assert main(["cpu", str(path)]) == 0
    text = capsys.readouterr().out
    assert "cycles sampled at 997 Hz on 3 thread(s): 1000 samples, 2 lost" in text
    assert "(no zone)" in text


def test_a_session_without_samples_says_how_to_record_them(tmp_path):
    plain = {k: v for k, v in SESSION.items() if k != "extensions"}
    path = tmp_path / "plain.json"
    path.write_text(json.dumps(plain))
    with pytest.raises(SystemExit, match="WAGGLE_SOURCES=sampling"):
        main(["cpu", str(path)])


def test_a_region_zone_counts_its_workers_samples_apart_from_its_own(monkeypatch, capsys):
    region = json.loads(json.dumps(SESSION))
    ext = region["extensions"]["cpu"]
    # Its launching thread's time is in its own share; its two workers' are counted on it as well.
    ext["zones"] += [
        {"thread": 1, "path": ["solve", "omp parallel: f"], "samples": 0, "addresses": {},
         "workers": {"samples": 300, "addresses": {"0x30": 240, "0x50": 60}}},
        {"thread": 1, "path": ["solve", "omp parallel: f", "omp work: f"], "samples": 120, "addresses": {"0x30": 120}},
        {"thread": 2, "path": ["omp work: f"], "samples": 300, "addresses": {"0x30": 240, "0x50": 60}},
    ]  # fmt: skip
    work = Location(0x30, "/bin/prog", 0x30, (Frame("f", "/src/f.cpp", 12),))
    tail = Location(0x50, "/bin/prog", 0x50, (Frame("f", "/src/f.cpp", 15),))
    monkeypatch.setattr(cpu, "_symbols", lambda ext, addresses, wanted: Result(locations={0x30: work, 0x50: tail}))
    data = cpu.summary(session_from_dict(region, "s0"))
    zones = {z["name"]: z for z in data["zones"]}
    # Not in any share of the samples: they are the workers' share zones' already.
    assert zones["omp work: f"]["samples"] == 420
    assert sum(z["samples"] for z in data["zones"]) + data["no_zone"]["samples"] == 1420
    parallel = zones["omp parallel: f"]
    assert parallel["samples"] == 0 and parallel["worker_samples"] == 300
    assert [(h["line"], h["samples_pct"]) for h in parallel["worker_hot_lines"]] == [(12, 80.0), (15, 20.0)]
    assert "worker_samples" not in zones["omp work: f"]
    print(cpu._text_summary(data, 0))
    assert "300 samples in its workers' shares:" in capsys.readouterr().out
    shown = node_details(ProfileNode(name="omp parallel: f"), 1.0, cpu=parallel)
    assert "Its workers" in shown and "f.cpp:12" in shown


def _waiting() -> dict:
    """SESSION from a run that looked for blocked threads too, at 1000 samples a second."""
    session = json.loads(json.dumps(SESSION))
    ext = session["extensions"]["cpu"]
    ext["sampling"].update(rate_hz=1000, blocked_samples=8300)
    waits = {"samples": 150, "waits": [["0x70", "0x60", "0x71", 100], ["0x72", "0x61", "0x73", 50]]}
    ext["zones"][1]["blocked"] = waits
    ext["zones"][2]["blocked"] = {"samples": 200, "waits": [["0x70", "0x60", "0x71", 200]]}
    # A zone whose thread was never found running, and a region whose other threads waited.
    ext["zones"] += [
        {"thread": 1, "path": ["join"], "samples": 0, "addresses": {}, "blocked": {"samples": 40, "waits": [["0x74", None, None, 40]]}},
        {"thread": 1, "path": ["omp parallel: f"], "samples": 0, "addresses": {},
         "blocked": {"samples": 0, "waits": [], "workers": waits}},
    ]  # fmt: skip
    ext["no_zone"]["blocked"] = {"samples": 7910, "waits": [["0x72", None, None, 7910]]}
    return session


def _waiting_symbols(ext, addresses, wanted) -> Result:
    def at(address, *frames):
        return Location(address, "/bin/prog", address, frames)

    return Result(locations={
        0x60: at(0x60, Frame("registry", "/src/r.cpp", 88)),
        # wait() is a header's, inlined into the program's own code, which the outermost function wraps.
        0x61: at(0x61, Frame("wait", "/inc/cv.h", 5), Frame("body", "/src/pool.cpp", 31), Frame("run", "/src/pool.cpp", 20)),
        0x70: at(0x70, Frame("__psynch_mutexwait", "", 0)), 0x71: at(0x71, Frame("std::mutex::lock", "", 0)),
        0x72: at(0x72, Frame("__psynch_cvwait", "", 0)), 0x73: at(0x73, Frame("cv::wait", "", 0)),
        0x74: at(0x74, Frame("__ulock_wait", "", 0)),
    })  # fmt: skip


def test_blocked_time_stands_beside_the_samples_and_changes_none_of_them(monkeypatch):
    monkeypatch.setattr(cpu, "_symbols", _waiting_symbols)
    data = cpu.summary(session_from_dict(_waiting(), "s0"))
    plain = cpu.summary(session_from_dict(SESSION, "s0"))
    zones = {z["name"]: z for z in data["zones"]}
    for before in plain["zones"]:
        after = {k: v for k, v in zones[before["name"]].items() if k != "blocked"}
        assert after == before and "blocked" not in before
    assert "blocked" not in plain["no_zone"]
    contract = zones["contract"]["blocked"]
    # 350 looks at 1000 a second, against 650 samples.
    assert (contract["samples"], contract["ms"], contract["pct"]) == (350, 350.0, 35.0)
    lock, condition = contract["waits"]
    assert (lock["kind"], lock["line"], lock["function"], lock["waits_in"], lock["ms"]) == ("lock", 88, "registry", "std::mutex::lock", 300.0)
    assert (condition["kind"], condition["line"], condition["pct"]) == ("condition variable", 5, 14.3)
    assert "called_from" not in lock
    assert condition["called_from"] == {"function": "body", "file": "/src/pool.cpp", "line": 31}
    # Looked at and never found blocked is not the same as not looked at.
    assert zones["solve"]["blocked"] == {"samples": 0, "ms": 0.0, "pct": 0.0}
    assert zones["join"]["samples"] == 0 and zones["join"]["blocked"]["pct"] == 100.0
    assert zones["omp parallel: f"]["blocked"]["workers"]["ms"] == 150.0
    assert data["no_zone"]["blocked"] == {"samples": 7910, "ms": 7910.0}


def test_waits_on_linux_without_call_chains_are_named_by_the_system_call_and_say_what_is_missing(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cpu, "_symbols", lambda ext, addresses, wanted: Result(locations={a: Location(a, "/lib/libc.so.6", a) for a in addresses}))
    session = json.loads(json.dumps(SESSION))
    ext = session["extensions"]["cpu"]
    note = "the lines where threads wait need kernel.perf_event_paranoid at 1 or lower (it is 2): sysctl kernel.perf_event_paranoid=1"
    ext["sampling"].update(rate_hz=1000, blocked_samples=200, blocked_note=note)
    waits = [["0x70", None, None, 120, "futex"], ["0x71", None, None, 50, "syscall 999"], [None, None, None, 30]]
    ext["zones"][1]["blocked"] = {"samples": 200, "waits": waits}
    path = tmp_path / "waits.json"
    path.write_text(json.dumps(session))
    name = ext["zones"][1]["path"][-1]
    zone = next(z for z in cpu.summary(session_from_dict(session, "s0"))["zones"] if z["name"] == name)
    assert [(w["kind"], w["samples"], w["line"]) for w in zone["blocked"]["waits"]] == [
        ("lock or condition variable", 120, None), ("other", 50, None), ("not seen", 30, None)]  # fmt: skip
    for args in ((), ("--zone", name, "--lines")):
        assert main(["cpu", str(path), *args]) == 0
        out = capsys.readouterr().out
        assert "lock or condition variable  libc.so.6+0x70" in out
        assert "not seen  (over too soon to tell what for)" in out
        assert f"T{note[1:]}." in out


def test_the_text_ranks_the_zones_that_waited_and_sums_the_idle_threads_in_a_line(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cpu, "_symbols", _waiting_symbols)
    path = tmp_path / "waits.json"
    path.write_text(json.dumps(_waiting()))
    assert main(["cpu", str(path)]) == 0
    out = capsys.readouterr().out
    table = out[out.index("Blocked:") :]
    assert "blocked %" in out and table.index("contract") < table.index("omp parallel: f") < table.index("join")
    assert next(r for r in table.splitlines() if r.endswith("  contract")).split() == ["350.0", "65.0%", "35.0%", "contract"]
    assert "lock  /src/r.cpp:88  registry  in std::mutex::lock" in table
    assert "condition variable  /src/pool.cpp:31  body  in cv::wait" in table
    assert "150.0 ms in its workers' shares:" in table
    assert "Threads in no zone were blocked for 7910.0 ms in all" in table and table.count("7910") == 1
    assert main(["cpu", str(path), "--zone", "join", "--lines"]) == 0
    assert "Blocked for 40.0 ms, 100.0% of its time" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="only ever found blocked"):
        main(["cpu", str(path), "--zone", "join"])
    # A run that did not look says nothing of it.
    path.write_text(json.dumps(SESSION))
    main(["cpu", str(path), "--no-symbols"])
    assert "locked" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("function", "callee", "kind"),
    [
        ("__psynch_mutexwait", "std::__1::mutex::lock", "lock"),
        ("__psynch_cvwait", "", "condition variable"),
        ("__semwait_signal", "nanosleep", "sleep"),
        ("read", "read", "i/o"),
        ("__write_nocancel", "fwrite", "i/o"),
        ("__select$DARWIN_EXTSN", "", "events"),
        ("__ulock_wait", "std::__1::thread::join", "thread exit"),
        ("__ulock_wait", "std::__1::__libcpp_atomic_wait", "atomic"),
        ("__ulock_wait2", "os_unfair_lock_lock", "lock"),
        ("something_new", "", "other"),
        ("pthread_cond_wait@@GLIBC_2.3.2", "std::condition_variable::wait", "condition variable"),
        ("pthread_mutex_lock", "std::condition_variable::wait", "lock"),
        ("__GI___libc_read", "", "i/o"),
        ("std::thread::join", "", "thread exit"),
        ("", "std::condition_variable::wait", "condition variable"),
    ],
)
def test_a_wait_is_named_by_the_function_it_is_in(function, callee, kind):
    assert kind_of(function, callee) == kind


def test_a_name_the_symbolizer_took_from_the_function_before_says_nothing_of_a_wait():
    """A C library stripped to its exported names blocks in functions that have none."""
    lock, nap = 0x70, 0x80
    locations = {
        lock: Location(lock, "/lib/libc.so.6", lock, (Frame("usleep", "", 0),)),
        nap: Location(nap, "/lib/libc.so.6", nap, (Frame("clock_nanosleep", "", 0),)),
        0x60: Location(0x60, "/bin/prog", 0x60, (Frame("take", "/src/r.cpp", 88),)),
        0x61: Location(0x61, "/bin/prog", 0x61, (Frame("__gthread_mutex_lock", "/inc/gthr.h", 7), Frame("take", "/src/r.cpp", 90))),
    }
    saved = symbolize.SavedNames([["0x60", "0x6f", "nothing"], ["0x80", "0x90", "clock_nanosleep"]])
    # The second look at the lock was over too soon for its system call; the third's line is a header's.
    waits = Counter({cpu.Waiting(lock, 0x60, lock, "futex lock"): 5, cpu.Waiting(lock, 0x60, lock): 3, cpu.Waiting(0x71, 0x61, 0x71): 2, cpu.Waiting(nap, None, None): 1})
    rows = cpu.wait_lines(waits, 1.0, Result(locations=locations), saved=saved)
    assert [(r["kind"], r["samples"], r["line"], r["waits_in"]) for r in rows[:1]] == [("lock", 8, 88, "futex lock")]
    assert [(r["kind"], r["samples"]) for r in rows[1:]] == [("lock", 2), ("sleep", 1)]
    # One address that makes two calls says nothing of a third wait there.
    shared = Counter({cpu.Waiting(lock, None, None, "read"): 5, cpu.Waiting(lock, None, None, "nanosleep"): 4, cpu.Waiting(lock, None, None): 3})
    assert [r["kind"] for r in cpu.wait_lines(shared, 1.0, Result(locations=locations), saved=saved)] == ["i/o", "sleep", "other"]
    # A session without names of its own has the symbolizer's alone.
    assert cpu.wait_lines(waits, 1.0, Result(locations=locations))[0]["kind"] == "sleep"


@pytest.mark.parametrize(
    ("demangled", "short"),
    [
        ("(anonymous namespace)::hot_loop(unsigned long) [clone .constprop.0]", "(anonymous namespace)::hot_loop"),
        ("void ns::f<int, long>(int) const", "ns::f<int, long>"),
        ("std::__new_allocator<unsigned long>::allocate(unsigned long, void const*)", "std::__new_allocator<unsigned long>::allocate"),
        ("Foo::operator()(int) const [clone .cold]", "Foo::operator()"),
        ("operator()", "operator()"),
        ("(anonymous namespace)::region(int, int) (.omp_outlined)", "(anonymous namespace)::region"),
        ("void ns::f<int>(int) (.omp_outlined) (.cold)", "ns::f<int>"),
        ("main", "main"),
    ],
)
def test_function_names_lose_their_return_type_arguments_and_clone_suffixes(demangled, short):
    assert short_name(demangled) == short


ADDR2LINE_OUTPUT = """\
0x0000000000004f18
std::__new_allocator<unsigned long>::allocate(unsigned long, void const*)
/include/c++/bits/new_allocator.h:151
CATCH2_INTERNAL_TEST_0()
/src/tests/unit/Sampling.cpp:100 (discriminator 2)
0x0000000000004f20
??
??:0
0x0000000000004f28
library_kernel
SamplingLibrary.cpp:?
"""


def test_addr2line_output_gives_each_address_its_frames_innermost_first():
    frames = parse_gnu_output(ADDR2LINE_OUTPUT)
    assert frames[0x4F18] == (
        Frame("std::__new_allocator<unsigned long>::allocate", "/include/c++/bits/new_allocator.h", 151),
        Frame("CATCH2_INTERNAL_TEST_0", "/src/tests/unit/Sampling.cpp", 100),
    )
    assert frames[0x4F20] == (Frame("", "", 0),)
    assert frames[0x4F28] == (Frame("library_kernel", "", 0),)


def test_hot_lines_name_the_innermost_line_and_what_it_was_inlined_into():
    inlined = Location(0x10, "/bin/prog", 0x10, (Frame("std::alloc", "/inc/a.h", 151), Frame("pack_b", "/src/c.cpp", 212)))
    plain = Location(0x20, "/bin/prog", 0x20, (Frame("pack_b", "/src/c.cpp", 214),))
    unnamed = Location(0x30, "/bin/prog", 0x30, ())
    result = Result(locations={0x10: inlined, 0x20: plain, 0x30: unnamed})
    lines = cpu.hot_lines(Counter({0x10: 60, 0x20: 30, 0x30: 10}), result)
    assert lines[0] == {
        "file": "/inc/a.h", "line": 151, "function": "std::alloc", "samples": 60, "samples_pct": 60.0,
        "inlined_into": {"function": "pack_b", "file": "/src/c.cpp", "line": 212},
    }  # fmt: skip
    assert lines[1]["line"] == 214 and "inlined_into" not in lines[1]
    assert lines[2] == {"file": None, "line": None, "function": "prog+0x30", "samples": 10, "samples_pct": 10.0}
    assert [f["function"] for f in cpu.hot_functions(Counter({0x10: 60, 0x20: 30, 0x30: 10}), result)] == [
        "std::alloc",
        "pack_b",
        "prog+0x30",
    ]


def outer_case() -> tuple[Counter[int], Result]:
    """A planner whose time is in helpers inlined into it, a lambda's among them, and in its own code."""
    plan = "/src/plan.cpp"
    frames = {
        # A heap helper two deep in a lambda inlined at line 696, and the lambda's own code there.
        0x10: (Frame("std::sift", "/inc/heap.h", 9), Frame("plan::$_5", plan, 540), Frame("plan", plan, 696)),
        0x20: (Frame("plan::$_5", plan, 566), Frame("plan", plan, 696)),
        0x30: (Frame("std::max", "/inc/max.h", 30), Frame("plan", plan, 700)),
        0x40: (Frame("plan", plan, 710),),
        0x50: (Frame("std::sift", "/inc/heap.h", 9), Frame("simulate", plan, 207)),
        0x60: (Frame("", "", 0),),
    }
    counts = Counter({0x10: 300, 0x20: 100, 0x30: 5, 0x40: 95, 0x50: 490, 0x60: 10})
    return counts, Result(locations={a: Location(a, "/bin/prog", a, f) for a, f in frames.items()})


def test_outer_functions_hold_what_was_inlined_into_them_split_by_the_call():
    counts, result = outer_case()
    plan, simulate, unnamed = cpu.outer_functions(counts, result)
    assert (plan["function"], plan["samples"], plan["samples_pct"]) == ("plan", 500, 50.0)
    # Split by the call straight into it, not the innermost helper; its own 95 samples are the rest.
    assert plan["inlined"] == [
        {"file": "/src/plan.cpp", "line": 696, "function": "plan::$_5", "samples": 400, "samples_pct": 40.0},
        {"file": "/src/plan.cpp", "line": 700, "function": "std::max", "samples": 5, "samples_pct": 0.5},
    ]
    assert (simulate["function"], simulate["samples"]) == ("simulate", 490)
    assert unnamed == {"function": "prog+0x60", "samples": 10, "samples_pct": 1.0}
    assert len(cpu.outer_functions(counts, result, 1)) == 1


def test_the_function_table_is_by_outer_function_unless_asked_for_inner():
    counts, result = outer_case()
    data = {"name": "z", "samples": 1000, "hot_lines": [], "hot_functions": cpu.hot_functions(counts, result),
            "outer_functions": cpu.outer_functions(counts, result)}  # fmt: skip
    outer = cpu._text_lines(data, 0).splitlines()
    at = next(i for i, line in enumerate(outer) if line.split() == ["50.0", "500", "plan"])
    assert outer[at + 1].split() == ["40.0%", "/src/plan.cpp:696", "plan::$_5"]
    # A call under 1% of the zone is left to the JSON.
    assert outer[at + 2].split() == ["49.0", "490", "simulate"]
    inner = cpu._text_lines(data, 0, "inner")
    assert "79.0       790  std::sift" in inner and "plan.cpp:696" not in inner


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="ELF files")
def test_a_file_changed_since_the_run_is_not_read(tmp_path):
    copy = tmp_path / "prog"
    shutil.copy(sys.executable, copy)
    st = copy.stat()
    found = elf.build_id(copy)
    if found:
        assert module_problem({"path": str(copy), "build_id": found}) == ""
        assert "rebuilt" in module_problem({"path": str(copy), "build_id": "00" * 20})
    assert module_problem({"path": str(copy), "size": st.st_size, "mtime_ns": st.st_mtime_ns}) == ""
    os.utime(copy, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert "changed" in module_problem({"path": str(copy), "size": st.st_size, "mtime_ns": st.st_mtime_ns})
    assert "gone" in module_problem({"path": str(tmp_path / "missing")})
    assert "no file" in module_problem({"path": "linux-vdso.so.1"})


def _macho(uuid: bytes, symbols: list[tuple[str, int, int]], text: tuple[int, int] = (0x1_0000_0400, 0x100)) -> bytes:
    """A 64-bit Mach-O image with @p uuid, one __TEXT,__text section at @p text (address, size), and
    @p symbols as (name, type, value) nlist entries."""
    strings = b"\x00"
    entries = b""
    for name, kind, value in symbols:
        entries += struct.pack("<IBBHQ", len(strings), kind, 1 if kind == 0x0F else 0, 0, value)
        strings += name.encode() + b"\x00"
    uuid_cmd = struct.pack("<II", 0x1B, 24) + uuid
    section = struct.pack("<16s16sQQIIIIIIII", b"__text", b"__TEXT", text[0], text[1], 0, 0, 0, 0, 0x8000_0400, 0, 0, 0)
    segment = struct.pack("<II16sQQQQiiII", 0x19, 72 + 80, b"__TEXT", text[0] & ~0xFFF, 0x1000, 0, 0x1000, 5, 5, 1, 0) + section
    commands_size = len(uuid_cmd) + len(segment) + 24
    symoff = 32 + commands_size
    symtab = struct.pack("<IIIIII", 0x2, 24, symoff, len(symbols), symoff + len(entries), len(strings))
    header = struct.pack("<IiiIIIII", 0xFEEDFACF, 0x0100_000C, 0, 2, 3, commands_size, 0, 0)
    return header + uuid_cmd + segment + symtab + entries + strings


def _fat(*images: tuple[int, bytes]) -> bytes:
    """A universal file of @p images, each (cputype, bytes), at 4 KB boundaries."""
    head = struct.pack(">II", 0xCAFEBABE, len(images))
    body = b""
    offset = 0x1000
    for cputype, image in images:
        head += struct.pack(">IIIII", cputype, 0, offset + len(body), len(image), 12)
        body += image + b"\x00" * (-len(image) % 0x1000)
    return head + b"\x00" * (offset - len(head)) + body


def test_a_mach_o_file_gives_its_uuid_and_function_extents(tmp_path):
    uuid = bytes(range(16))
    symbols = [("_f", 0x0F, 0x1_0000_0400), ("_g", 0x0F, 0x1_0000_0440), ("/tmp/f.o", 0x66, 0), ("_printf", 0x01, 0)]
    path = tmp_path / "prog"
    path.write_bytes(_macho(uuid, symbols))
    assert macho.is_macho(path) and macho.uuids(path) == {uuid.hex()}
    # No sizes in Mach-O: each function runs to the next symbol, the last to the section's end;
    # debug-map and undefined entries are not functions.
    assert macho.functions(path) == (elf.Function(0x1_0000_0400, 0x40, "f"), elf.Function(0x1_0000_0440, 0xC0, "g"))
    assert macho.function_at(path, 0x1_0000_0450).name == "g"
    assert macho.function_at(path, 0x1_0000_0500) is None
    assert not macho.is_macho(tmp_path / "missing") and macho.uuids(tmp_path / "missing") == set()


def test_a_universal_file_gives_every_uuid_and_the_named_images_functions(tmp_path):
    arm, intel = bytes([1] * 16), bytes([2] * 16)
    path = tmp_path / "universal"
    path.write_bytes(_fat((0x0100_0007, _macho(intel, [("_x86", 0x0F, 0x1_0000_0400)])),
                          (0x0100_000C, _macho(arm, [("_arm", 0x0F, 0x1_0000_0400)]))))  # fmt: skip
    assert macho.uuids(path) == {arm.hex(), intel.hex()}
    assert [f.name for f in macho.functions(path, intel.hex())] == ["x86"]
    assert [f.name for f in macho.functions(path, arm.hex())] == ["arm"]


def test_a_mach_o_module_is_checked_by_its_uuid_and_a_shared_cache_one_not_at_all(tmp_path):
    path = tmp_path / "prog"
    path.write_bytes(_macho(bytes(range(16)), []))
    module = {"path": str(path), "build_id": bytes(range(16)).hex(), "base": "0x0", "image": "0x100000000"}
    assert module_problem(module) == ""
    assert "rebuilt" in module_problem(dict(module, build_id="00" * 16))
    assert module_problem({"path": "/usr/lib/system/libsystem_c.dylib", "build_id": "00" * 16, "image": "0x1", "shared_cache": True}) == ""


def test_a_mach_o_module_goes_to_the_symbolizer_that_can_read_its_lines(tmp_path, monkeypatch):
    path = tmp_path / "prog"
    path.write_bytes(b"")
    module = {"path": str(path), "base": "0x4000", "image": "0x100004000"}
    tools = {"atos": "/usr/bin/atos", "llvm-symbolizer": "/opt/bin/llvm-symbolizer"}
    monkeypatch.setattr(symbolize.shutil, "which", lambda name: tools.get(name))
    # No dSYM: only atos reads the debug map; -l is the header's address less the slide.
    atos = symbolize.tool_for(module)
    assert atos is not None and atos.style == "atos" and atos.args[atos.args.index("-l") + 1] == "0x100000000"
    (tmp_path / "prog.dSYM").mkdir()
    assert symbolize.tool_for(module).name == "llvm-symbolizer"
    # The shared cache is read by atos alone.
    assert symbolize.tool_for(dict(module, shared_cache=True)).name == "atos"
    tools.clear()
    assert symbolize.tool_for(dict(module, shared_cache=True)) is None
    assert "only atos" in symbolize._no_tool(dict(module, shared_cache=True))


def test_atos_is_asked_for_the_slice_that_ran(monkeypatch):
    monkeypatch.setattr(symbolize.shutil, "which", lambda name: "/usr/bin/atos" if name == "atos" else None)
    monkeypatch.setattr(symbolize.platform, "machine", lambda: "arm64")
    module = {"path": "/p/prog", "base": "0x0", "image": "0x100000000"}

    def arch(**fields):
        args = symbolize.tool_for(module | fields).args
        return args[args.index("-arch") + 1] if "-arch" in args else None

    assert arch(arch="x86_64") == "x86_64" and arch(arch="arm64e", shared_cache=True) == "arm64e"
    # A session from before the slice was recorded: Apple silicon runs the shared cache's arm64e one.
    assert arch(shared_cache=True) == "arm64e" and arch() is None


@pytest.mark.skipif(sys.platform != "darwin", reason="reads the macOS shared cache")
@pytest.mark.parametrize("function", ["mach_absolute_time", "madvise", "getpid"])
def test_a_system_function_gets_its_own_name(function):
    # Its library is in the shared cache once per architecture, laid out differently, and atos reads
    # the wrong one unless told.
    libc = ctypes.CDLL(None)
    libc._dyld_get_image_name.restype = ctypes.c_char_p
    libc._dyld_get_image_header.restype = ctypes.c_void_p
    libc._dyld_get_image_vmaddr_slide.restype = ctypes.c_ssize_t
    path = "/usr/lib/system/libsystem_kernel.dylib"
    index = next(i for i in range(libc._dyld_image_count()) if libc._dyld_get_image_name(i).decode() == path)
    address = ctypes.cast(getattr(libc, function), ctypes.c_void_p).value + 4
    module = {"path": path, "build_id": "", "base": hex(libc._dyld_get_image_vmaddr_slide(index)), "shared_cache": True,
              "image": hex(libc._dyld_get_image_header(index)), "ranges": [[hex(address), hex(address + 4)]]}  # fmt: skip
    assert symbolize.symbolize([module], [address]).locations[address].function.lstrip("_") == function


ATOS_OUTPUT = """std::__1::vector<int>::begin() const (in prog) (/inc/c++/v1/vector.h:354)
int ns::hot<int>(std::__1::vector<int> const&) (in prog) (/src/i.cpp:4)

int ns::hot<int>(std::__1::vector<int> const&) (in prog) (/src/i.cpp:0)

0x10

os_unfair_lock_lock (in libsystem_platform.dylib) + 20

0x00000001a3ff0ea0 (in libBLAS.dylib) + 172

"""


def test_atos_output_gives_each_address_its_frames_innermost_first():
    frames = parse_atos_output(ATOS_OUTPUT, [0x100, 0x104, 0x10, 0x200, 0x300])
    assert frames[0x100] == (Frame("std::__1::vector<int>::begin", "/inc/c++/v1/vector.h", 354), Frame("ns::hot<int>", "/src/i.cpp", 4))
    assert frames[0x104] == (Frame("ns::hot<int>", "", 0),)
    assert frames[0x10] == ()
    assert frames[0x200] == (Frame("os_unfair_lock_lock", "", 0),)
    # A shared-cache function atos has no symbol for: named by its address, which is no name.
    assert frames[0x300] == (Frame("", "", 0),)
    assert Location(0x300, "/usr/lib/libBLAS.dylib", 0x1A3FF0EA0, frames[0x300]).function == "libBLAS.dylib+0x1a3ff0ea0"
    # One group per address, or none named: a misaligned answer would name addresses wrongly.
    assert parse_atos_output(ATOS_OUTPUT, [0x100, 0x104]) == {}


def test_an_instruction_without_a_line_takes_the_next_line_in_its_function():
    loop = (Frame("hot_loop", "/src/s.cpp", 357),)
    frames = {0x5C: (Frame("hot_loop", "", 0),), 0x5D: (Frame("hot_loop", "", 0),), 0x60: loop}
    frames.update({0x5E: frames[0x5D], 0x5F: frames[0x5D]})
    assert next_line(0x5C, frames) == 0x60
    # Not past the function's end, and not into another function.
    assert next_line(0x5C, {0x5C: frames[0x5C], 0x5D: (Frame("other", "/src/s.cpp", 9),)}) is None
    assert next_line(0x5C, {0x5C: frames[0x5C]}) is None


def test_hot_lines_count_the_samples_given_the_next_line():
    loop = (Frame("hot_loop", "/src/s.cpp", 357),)
    result = Result(locations={0x5C: Location(0x5C, "/bin/prog", 0x5C, loop, line_from=0x60), 0x60: Location(0x60, "/bin/prog", 0x60, loop)})
    [row] = cpu.hot_lines(Counter({0x5C: 90, 0x60: 10}), result)
    assert row["line"] == 357 and row["samples"] == 100 and row["moved"] == 90
    text = cpu._text_lines({"name": "z", "samples": 100, "hot_lines": [row], "hot_functions": [], "outer_functions": []}, 0)
    assert "90 of them on instructions with no line of their own" in text


def test_the_machine_code_listing_shows_where_instructions_have_no_line():
    data = {"function": "hot_loop", "module": "/bin/prog", "samples_pct": 90.0, "name": "z", "line": None, "instructions": [
        {"address": "0x40", "text": "cbz x0", "line": 357, "samples": 0, "samples_pct": 0.0},
        {"address": "0x5c", "text": "mov x11, x10", "line": None, "samples": 90, "samples_pct": 90.0},
        {"address": "0x60", "text": "madd", "line": 357, "samples": 0, "samples_pct": 0.0},
    ]}  # fmt: skip
    text = cpu._text_asm(data)
    assert text.index("line 357") < text.index("no line of its own") < text.index("mov x11") < text.rindex("line 357")


def test_the_detail_panel_shows_a_zones_hot_lines():
    node = ProfileNode(name="contract", call_count=1, exclusive_ms=5.0, inclusive_ms=5.0)
    hot = [{"file": "/src/Contract.cpp", "line": 212, "function": "pack_b", "samples": 41, "samples_pct": 41.0}]
    text = node_details(node, 10.0, hot_lines=hot)
    assert "Hot lines" in text and "41.0%  Contract.cpp:212  pack_b" in text
    assert "Hot lines" not in node_details(node, 10.0)


@pytest.mark.skipif(importlib.util.find_spec("textual") is None, reason="the app needs Textual")
def test_the_viewer_names_a_loaded_sessions_hot_lines(tmp_path):
    from waggle.app import ProfilerApp
    from waggle.testing import wait_for

    path = tmp_path / "run.json"
    path.write_text(json.dumps(SESSION))

    async def main():
        app = ProfilerApp(load=[str(path)], mdns=False)
        async with app.run_test(size=(140, 50)) as pilot:
            await wait_for(pilot, lambda: app.active_view is not None and app.selected_node is not None)
            detail = app.query_one("#detail")
            # Symbolized in the background, then shown: the fixture's modules are not on disk, so
            # its addresses stay unnamed, but each zone still lists them as its hot lines.
            await wait_for(pilot, lambda: "Hot lines" in detail._text)
            await pilot.press("q")

    asyncio.run(main())


def test_caller_lines_credit_a_librarys_samples_to_the_lines_that_called_it():
    called_a = Location(0x100, "/bin/prog", 0x100, (Frame("solve", "/src/s.cpp", 40),))
    called_b = Location(0x200, "/bin/prog", 0x200, (Frame("solve", "/src/s.cpp", 41),))
    kernel = Location(0x900, "/lib/libblas.so", 0x900, (Frame("dgemm_kernel", "", 0),))
    result = Result(locations={0x100: called_a, 0x200: called_b, 0x900: kernel})
    rows = cpu.caller_lines(Counter({(0x100, 0x900): 75, (0x200, 0x900): 25}), 200, result)
    assert [(r["line"], r["callee"], r["samples"], r["samples_pct"]) for r in rows] == [
        (40, "dgemm_kernel", 75, 37.5),
        (41, "dgemm_kernel", 25, 12.5),
    ]


def _counted(name: str, ms: float, flops: int, nbytes: int) -> dict:
    zone = _zone(name, ms, 1)
    zone["counters"] = {"fp64_flops": {"total": flops}, "llc_miss_bytes": {"total": nbytes}, "cycles": {"total": 1}}
    return zone


def test_the_roofline_counters_give_each_zone_its_rates_without_samples():
    session = {
        "format": "waggle-session",
        "version": 1,
        "label": "counted",
        "threads": {
            "1": {"name": "main", "children": [_counted("contract", 500.0, 2_000_000_000, 100_000_000)]},
            "2": {"name": "worker", "children": [_counted("contract", 500.0, 2_000_000_000, 100_000_000), _zone("idle", 900.0, 1)]},
        },
    }
    data = cpu.summary(session_from_dict(session, "s0"))
    assert data["sampling"] is None and "no_zone" not in data
    assert [z["name"] for z in data["zones"]] == ["contract"]  # "idle" has no counters
    zone = data["zones"][0]
    # Both threads' counts, over both threads' time: 4 GFLOP in 1 s, 200 MB in 1 s.
    assert zone["compute"] == {"flops": 4_000_000_000, "gflops": 4.0, "precision": "fp64"}
    assert zone["memory"] == {"bytes": 200_000_000, "gbs": 0.2, "source": "llc_misses"}
    assert zone["intensity"] == 20.0


def test_flat_zones_sum_their_counters_over_threads():
    from waggle.analysis import aggregate_flat
    from waggle.model import parse_node

    a = parse_node({"name": "z", "call_count": 1, "counters": {"cycles": {"total": 10, "min": 4, "max": 6}}})
    b = parse_node({"name": "z", "call_count": 1, "counters": {"cycles": {"total": 30, "min": 2, "max": 9}}})
    merged = aggregate_flat([a, b])[0]
    assert merged.counters["cycles"] == {"total": 40, "min": 2, "max": 9}


PEAK = {"fp64_gflops": 1000.0, "fp32_gflops": 2000.0, "fp64_gflops_per_core": 50.0, "fp32_gflops_per_core": 100.0,
        "dram_gbs": 200.0, "dram_gbs_per_socket": [100.0, 100.0]}  # fmt: skip


def _machine_file(tmp_path, **entry):
    from waggle import machine

    base = {"host": "node-1", "cpu": "Test CPU", "sockets": 2, "cpus": 20, "threads": 20, "complete": True,
            "calibrated": "2026-10-16T00:00:00+00:00", "peak": PEAK}  # fmt: skip
    return str(machine.save({**base, **entry}, tmp_path / "machine.json"))


def test_a_calibrated_machine_gives_each_zone_its_efficiencies(tmp_path):
    zone = _counted("contract", 1000.0, 20_000_000_000, 1_000_000_000)
    # The work needs 10 GFLOP and 500 MB: 10 ms at the 1000 GFLOP/s peak, 2.5 ms at 200 GB/s.
    zone["annotations"] = {"work.flops": {"avg": 1e10, "min": 1e10, "max": 1e10}, "work.bytes": {"avg": 5e8, "min": 5e8, "max": 5e8}}
    session = {"format": "waggle-session", "version": 1, "label": "eff", "threads": {"1": {"name": "main", "children": [zone]}},
               "extensions": {"cpu": {"schema": "waggle.cpu/1", "machine": {"host": "node-1", "cpu": "Test CPU", "sockets": 2, "cpus": 20}}}}  # fmt: skip
    data = cpu.summary(session_from_dict(session, "s0"), machine_file=_machine_file(tmp_path))
    assert data["machine"]["peak"] == PEAK and "note" not in data["machine"]
    z = data["zones"][0]
    assert z["compute"]["peak_pct"] == 40.0  # 20 GFLOP/s against 50 per core
    assert z["compute"]["redundant_flops"] == 2.0  # counted twice what the work needs
    assert z["memory"]["byte_efficiency"] == 0.5  # moved twice the bytes it needs
    assert z["bound"] == "compute" and z["gap_to_ideal"] == 100.0  # 1 s against 10 ms


def test_a_zone_without_work_hints_is_not_said_to_be_bound(tmp_path):
    session = {"format": "waggle-session", "version": 1, "label": "plain",
               "threads": {"1": {"name": "main", "children": [_counted("loop", 1000.0, 1_000, 1_000)]}},
               "extensions": {"cpu": {"schema": "waggle.cpu/1", "machine": {"host": "node-1", "cpu": "Test CPU", "sockets": 2, "cpus": 20}}}}  # fmt: skip
    z = cpu.summary(session_from_dict(session, "s0"), machine_file=_machine_file(tmp_path))["zones"][0]
    assert "peak_pct" in z["compute"] and "bound" not in z and "gap_to_ideal" not in z


def test_a_machine_is_found_by_host_else_by_a_node_like_it(tmp_path):
    from waggle import machine

    path = _machine_file(tmp_path, host="node-7")
    found = machine.find({"host": "node-9", "cpu": "Test CPU", "sockets": 2}, path)
    assert found is not None and found["host"] == "node-7"
    assert machine.find({"host": "node-9", "cpu": "Other CPU", "sockets": 2}, path) is None
    machine.save({"host": "node-9", "cpu": "Test CPU", "sockets": 2, "peak": {}}, path)
    assert machine.find({"host": "node-9", "cpu": "Test CPU", "sockets": 2}, path)["host"] == "node-9"
    assert len(machine.load(path)) == 2  # one entry per host and CPU


def test_an_uncalibrated_machine_says_how_to_calibrate_it(tmp_path):
    session = {"format": "waggle-session", "version": 1, "label": "plain",
               "threads": {"1": {"name": "main", "children": [_counted("loop", 1000.0, 1_000, 1_000)]}},
               "extensions": {"cpu": {"schema": "waggle.cpu/1", "machine": {"host": "x", "cpu": "Unseen CPU", "sockets": 1, "cpus": 4}}}}  # fmt: skip
    data = cpu.summary(session_from_dict(session, "s0"), machine_file=str(tmp_path / "none.json"))
    assert data["machine"]["peak"] is None and "waggle calibrate" in data["machine"]["note"]
    assert "peak_pct" not in data["zones"][0]["compute"]


def test_calibrate_measures_this_machine_on_a_few_cores(tmp_path):
    from waggle import calibrate, machine

    if calibrate.find_program() is None:
        pytest.skip("waggle-calibrate is not built here")
    path = tmp_path / "machine.json"
    assert main(["calibrate", "--threads", "2", "--seconds", "0.2", "--stream-mb", "32", "--file", str(path)]) == 0
    (entry,) = machine.load(path)
    peak = entry["peak"]
    assert entry["threads"] == min(2, entry["cpus"]) and entry["complete"] == (entry["cpus"] <= 2)
    assert peak["fp64_gflops_per_core"] > 0.5 and peak["fp32_gflops_per_core"] > 0.5
    # FP32 against FP64 is not checked: the two run one after the other, and on a shared machine
    # the load between them moved the ratio from 1.1 to 2.7 where it should be 2, so it could not
    # tell a wrong vector width (1 or 4) from a busy neighbor.
    assert peak["dram_gbs"] > 0.1 and len(peak["dram_gbs_per_socket"]) >= 1
    # Two threads are one per socket on a two-socket machine: each reads memory its own socket
    # holds, so the two agree. Arrays zeroed on the main thread once put it all on one socket,
    # and the other read across the link at half the rate.
    per_socket = peak["dram_gbs_per_socket"]
    if len(per_socket) > 1:
        assert max(per_socket) / min(per_socket) < 1.5, per_socket


def _numa_block(zone: str, nbytes: int, pages: list[int], untouched: int = 0, busy: list[float] | None = None, huge: float = 100.0):
    return {"zone": zone, "thread": 1, "address": "0x1000", "bytes": nbytes, "t_ms": 0.0, "freed": False,
            "busy_s_by_node": busy or [0.0, 0.0],
            "placements": [{"t_ms": 1.0, "pages": pages, "untouched": untouched, "sampled": sum(pages) + untouched, "huge_pct": huge}]}  # fmt: skip


def test_numa_findings_fire_at_their_thresholds():
    ext = {"numa": {"nodes": 2, "node_cpus": ["0-3", "4-7"], "passes": 4, "busy_s_by_node": [1.0, 3.0], "blocks": [
        # 100% on node 0 while 75% of the time ran on node 1: first touch.
        _numa_block("serial", 64 << 20, [256, 0], busy=[1.0, 3.0]),
        # 89% on node 0: under the threshold, however the time ran.
        _numa_block("mostly", 64 << 20, [228, 28], busy=[0.0, 4.0]),
        # On node 0 where the time ran: placed right.
        _numa_block("local", 64 << 20, [256, 0], busy=[4.0, 0.0]),
        # 60% untouched; and 2 GB with 5% huge pages.
        _numa_block("oversized", 2 << 30, [100, 0], untouched=156, busy=[4.0, 0.0], huge=5.0),
    ], "migrations": [{"zone": "solve", "thread": 2, "count": 3}]}}  # fmt: skip
    report = cpu.numa_report(ext)
    kinds = sorted((f["kind"], f["zone"]) for f in report["findings"])
    assert kinds == [("first_touch", "serial"), ("no_huge_pages", "oversized"), ("thread_migration", "solve"), ("untouched", "oversized")]
    serial = next(b for b in report["blocks"] if b["zone"] == "serial")
    assert serial["nodes_pct"] == {"0": 100.0} and serial["threads_off_node_pct"] == 75.0
    assert "allocated 64 MB, 100% on node 0" in next(f["text"] for f in report["findings"] if f["kind"] == "first_touch")
    assert cpu.numa_report({}) is None


def test_findings_fire_at_their_thresholds_and_name_their_numbers():
    from waggle.findings import zone_findings

    zone = {
        "low_confidence": False,
        "hot_lines": [{"file": "/src/Contract.cpp", "line": 212, "function": "pack_b", "samples": 410, "samples_pct": 41.0}],
        "caller_lines": [{"file": "/src/Contract.cpp", "line": 240, "function": "solve", "callee": "dgemm", "samples_pct": 52.0}],
        "compute": {"peak_pct": 12.0, "redundant_flops": 1.5},
        "memory": {"byte_efficiency": 0.16},
        "bound": "compute",
        "gap_to_ideal": 4.5,
    }
    found = zone_findings(zone)
    assert found[0] == "41% of samples in pack_b at Contract.cpp:212: the line to look at first."
    assert "52% of samples in dgemm, called from Contract.cpp:240" in found[1]
    assert any("Compute bound yet at 12% of a core's peak" in f for f in found)
    assert any("6.2x the compulsory DRAM bytes" in f for f in found)
    assert any("Does 1.50x the FLOPs" in f for f in found)
    assert any("Takes 4.5x its ideal time (compute bound)" in f for f in found)

    calm = {"low_confidence": False, "hot_lines": [{"file": "/a.cpp", "line": 1, "function": "f", "samples_pct": 29.0}],
            "compute": {"peak_pct": 60.0, "redundant_flops": 1.1}, "memory": {"byte_efficiency": 0.9}, "bound": "compute",
            "gap_to_ideal": 1.5}  # fmt: skip
    assert zone_findings(calm) == []
    # Too few samples to say which line is hot.
    assert zone_findings({**zone, "low_confidence": True})[0].startswith("Compute bound")


def _timed(name: str, calls: int, mean_ms: float, stddev_ms: float, flops: int) -> dict:
    zone = _counted(name, calls * mean_ms, flops, flops // 10)
    zone.update(call_count=calls, stddev_ms=stddev_ms)
    return zone


def _counted_session(label: str, children: list) -> dict:
    return {"format": "waggle-session", "version": 1, "label": label, "threads": {"1": {"name": "main", "children": children}},
            "extensions": {"cpu": {"schema": "waggle.cpu/1", "machine": {"host": "x", "cpu": "Unseen CPU", "sockets": 1, "cpus": 4}}}}  # fmt: skip


def test_the_cpu_diff_marks_changes_beyond_each_zones_noise(tmp_path, monkeypatch):
    # "steady" ran 100 calls of 10 ms, 0.1 ms apart, and went 20% faster: far past its noise.
    # "noisy" ran 4 calls of 10 ms, 3 ms apart, and went 2% faster: inside its noise.
    a = _counted_session("before", [_timed("steady", 100, 10.0, 0.1, 10**10), _timed("noisy", 4, 10.0, 3.0, 10**9)])
    b = _counted_session("after", [_timed("steady", 100, 10.0 / 1.2, 0.1, 10**10), _timed("noisy", 4, 10.0 / 1.02, 3.0, 10**9)])
    rows = cpu.cpu_diff(session_from_dict(a, "a"), session_from_dict(b, "b"), machine_file=str(tmp_path / "none.json"))
    gflops = {r["name"]: r for r in rows if r["metric"] == "gflops"}
    assert gflops["steady"]["change_pct"] == 20.0 and gflops["steady"]["significant"]
    assert gflops["noisy"]["change_pct"] == 2.0 and not gflops["noisy"]["significant"]
    # Time per call beside the rates, under the same rule: 3x the combined spread of per-call times.
    times = {r["name"]: r for r in rows if r["metric"] == "time_ms"}
    assert times["steady"]["a"] == 10.0 and times["steady"]["change_pct"] == -16.7 and times["steady"]["significant"]
    assert times["steady"]["noise_pct"] == 4.2  # 3 x sqrt(0.1^2 + 0.1^2) / 10

    for name, data in (("a.json", a), ("b.json", b)):
        (tmp_path / name).write_text(json.dumps(data))
    files = [str(tmp_path / "a.json"), str(tmp_path / "b.json")]
    monkeypatch.setenv("WAGGLE_MACHINE_FILE", str(tmp_path / "none.json"))
    assert main(["diff", *files, "--cpu", "--format", "json"]) == 0


def test_the_cpu_diff_marks_no_zone_without_a_spread_of_calls(tmp_path, capsys):
    # One call has no spread, whatever it is compared with, so no change in its time can be told
    # from noise.
    for before, after in ((1, 1), (1, 100), (100, 1)):
        a = _counted_session("before", [_timed("setup", before, 10.0, 0.0, 10**10)])
        b = _counted_session("after", [_timed("setup", after, 10.1, 0.0, 10**10)])
        for name, data in (("a.json", a), ("b.json", b)):
            (tmp_path / name).write_text(json.dumps(data))
        files = [str(tmp_path / "a.json"), str(tmp_path / "b.json")]
        assert main(["diff", *files, "--cpu", "--format", "json"]) == 0
        rows = json.loads(capsys.readouterr().out)
        assert {"time_ms", "gflops"} <= {r["metric"] for r in rows}
        assert all(r["noise_pct"] is None and r["significant"] is False for r in rows), rows
        assert main(["diff", *files, "--cpu"]) == 0
        # Past the caption, which explains the mark.
        table = capsys.readouterr().out.partition("CPU, zone by zone")[2].splitlines()[1:]
        assert any("+1.0%" in line for line in table) and not any("*" in line or "±" in line for line in table)


def test_the_cpu_diff_takes_the_spread_over_every_thread_a_zone_ran_on(tmp_path):
    # Called once on each of two threads, for 8 and 12 ms: no thread has a spread, the calls do.
    def session(label, *means):
        data = _counted_session(label, [])
        data["threads"] = {str(i): {"name": f"t{i}", "children": [_timed("share", 1, m, 0.0, 10**9)]} for i, m in enumerate(means)}
        return session_from_dict(data, label)

    rows = cpu.cpu_diff(session("before", 8.0, 12.0), session("after", 8.5, 12.5), machine_file=str(tmp_path / "none.json"))
    time = next(r for r in rows if r["metric"] == "time_ms")
    assert time["change_pct"] == 5.0
    assert time["noise_pct"] == 120.0  # 3 x sqrt(8 + 8) / 10, each run's variance being 8
    assert not time["significant"]


def test_flat_zones_pool_the_spread_of_their_calls():
    from waggle.analysis import aggregate_flat

    # The calls 1, 3 and 5, 7, 9 in two places, and a place never called: as 1, 3, 5, 7, 9.
    parts = [ProfileNode(name="z", call_count=2, exclusive_ms=4.0, stddev_ms=2.0**0.5), ProfileNode(name="z"),
             ProfileNode(name="z", call_count=3, exclusive_ms=21.0, stddev_ms=2.0)]  # fmt: skip
    for order in (parts, parts[::-1], [parts[1], parts[0], parts[2]]):
        assert aggregate_flat(order)[0].stddev_ms == pytest.approx(10.0**0.5)


def test_diff_text_adds_the_cpu_section_after_the_times(tmp_path, capsys):
    a = _counted_session("before", [_timed("steady", 100, 10.0, 0.1, 10**10)])
    b = _counted_session("after", [_timed("steady", 100, 10.0 / 1.2, 0.1, 10**10)])
    for name, data in (("a.json", a), ("b.json", b)):
        (tmp_path / name).write_text(json.dumps(data))
    assert main(["diff", str(tmp_path / "a.json"), str(tmp_path / "b.json")]) == 0
    text = capsys.readouterr().out
    assert text.index("delta_ms") < text.index("CPU, zone by zone")
    assert "+20.0%*" in text


def test_the_detail_panel_shows_a_zones_cpu_numbers_and_findings():
    node = ProfileNode(name="contract", call_count=1, exclusive_ms=5.0, inclusive_ms=5.0)
    zone = {"compute": {"flops": 10**10, "gflops": 20.0, "precision": "fp64", "peak_pct": 40.0, "redundant_flops": 2.0},
            "memory": {"bytes": 10**9, "gbs": 2.0, "source": "llc_misses", "byte_efficiency": 0.5},
            "intensity": 10.0, "gap_to_ideal": 100.0, "bound": "compute",
            "findings": ["Does 2.00x the FLOPs its work needs: padding, recomputation or masked vector lanes."]}  # fmt: skip
    text = node_details(node, 10.0, cpu=zone)
    assert "20.0 GFLOP/s fp64 (40.0% of a core's peak)    2.0 GB/s (from cache misses)    10.0 FLOP/byte" in text
    assert "2.0x the FLOPs its work needs, byte efficiency 0.5, 100.0x its ideal time (compute bound)" in text
    assert "Findings:" in text and "• Does 2.00x the FLOPs" in text
    assert "CPU:" not in node_details(node, 10.0)


@pytest.mark.skipif(importlib.util.find_spec("textual") is None, reason="the widgets need Textual")
def test_the_allocation_track_lists_each_blocks_nodes():
    from waggle.model import LiveAllocation, MemoryTrack
    from waggle.widgets.graphs import AllocationTrack

    memory = MemoryTrack(live_bytes=3 << 26, samples=[(10.0, 3 << 26)],
                         live=[LiveAllocation(address="0x1000", bytes=2 << 26, t_ms=1.0, thread_id="1", zone="serial init"),
                               LiveAllocation(address="0x9000", bytes=1 << 26, t_ms=2.0, thread_id="1", zone="other")])  # fmt: skip
    track = AllocationTrack()
    track.set_track(memory, None, {"0x1000": "0:100%"})
    listing = "\n".join(line.plain for line in track._listing(memory))
    assert "nodes" in listing.splitlines()[0]
    assert "0x1000              0:100%" in listing
    track.set_track(memory, None)
    assert "nodes" not in "\n".join(line.plain for line in track._listing(memory)).splitlines()[0]


@pytest.mark.skipif(importlib.util.find_spec("textual") is None, reason="the app needs Textual")
def test_the_viewer_fetches_a_live_programs_cpu_data():
    from waggle.app import ProfilerApp
    from waggle.testing import META, fake_server, snapshot_msg, wait_for

    # A program offering the collector's "cpu" handler, whose zone "outer" has samples.
    meta = {**META, "handlers": ["cpu"]}
    cpu_data = {"schema": "waggle.cpu/1", "machine": {}, "sampling": SESSION["extensions"]["cpu"]["sampling"], "modules": [],
                "zones": [{"thread": 7, "path": ["outer"], "samples": 400, "addresses": {"0x10": 300, "0x20": 100}}],
                "no_zone": {"samples": 0, "addresses": {}}}  # fmt: skip
    asked = []

    def answer(method):
        asked.append(method)
        return cpu_data if method == "cpu" else {}

    async def main():
        server, port = await fake_server([(json.dumps(m) + "\n").encode() for m in (meta, snapshot_msg(1))], on_request=answer)
        app = ProfilerApp([("127.0.0.1", port)], mdns=False)
        async with app.run_test(size=(140, 50)) as pilot:
            await wait_for(pilot, lambda: app.active_view is not None and app.selected_node is not None)
            detail = app.query_one("#detail")
            await wait_for(pilot, lambda: "Hot lines" in detail._text)
            assert "cpu" in asked
            await pilot.press("q")
        server.close()

    asyncio.run(main())


def test_work_hints_give_efficiencies_without_a_calibration(tmp_path):
    zone = _counted("contract", 1000.0, 20_000_000_000, 1_000_000_000)
    zone["annotations"] = {"work.flops": {"avg": 1e10, "min": 1e10, "max": 1e10}, "work.bytes": {"avg": 5e8, "min": 5e8, "max": 5e8}}
    session = {"format": "waggle-session", "version": 1, "label": "eff", "threads": {"1": {"name": "main", "children": [zone]}},
               "extensions": {"cpu": {"schema": "waggle.cpu/1", "machine": {"host": "x", "cpu": "Unseen CPU", "sockets": 1, "cpus": 4}}}}  # fmt: skip
    z = cpu.summary(session_from_dict(session, "s0"), machine_file=str(tmp_path / "none.json"))["zones"][0]
    assert z["compute"]["redundant_flops"] == 2.0 and z["memory"]["byte_efficiency"] == 0.5
    # Against peaks only with a calibration.
    assert "peak_pct" not in z["compute"] and "gap_to_ideal" not in z and "bound" not in z
