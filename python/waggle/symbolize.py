# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.

"""Instruction addresses from the ``sampling`` source, named by function, file and line.

The collector saves raw addresses and a module map: each loaded file's path, load base, executable
ranges, and its GNU build id, or where it has none (conda-forge links none) its size and time.
Here an address finds its module, the module's file is checked to be the one that ran, and its
addresses go to a symbolizer in one batch per module. A rebuilt or missing file is reported, not
read: its lines would be wrong. Its functions still have names, those the program saved with the
samples (``functions``), without files or lines.

On Linux the symbolizer is ``llvm-symbolizer`` when it is on the path, else ``addr2line``.
On macOS the build id is the image's Mach-O UUID, and the map also gives where each image's header
was mapped (``image``) and whether it came from the dyld shared cache. Line information there is in a
dSYM or, as a build leaves it, in the object files the image's debug map names. ``llvm-symbolizer``
reads a dSYM but not a debug map, and nothing but ``atos`` reads the shared cache, so a module with a
dSYM goes to ``llvm-symbolizer`` when it is on the path and every other module to ``atos``.

An instruction the compiler gave no line of its own (line 0: a register copy, a spill) takes the line
of the next instruction that has one, within the same function, and says so (``Location.line_from``).
A sample names the instruction about to run when the thread was stopped, which in a tight loop is
the loop's first instruction every time, and compilers often make that one a line-0 copy; credited
as it stands, the loop's time would have no line.

An address inside inlined code has a chain of frames, innermost first: the innermost is where the
time went (``new_allocator.h:151``), the outermost the function the code was compiled into and the
line in it (``Contract.cpp:212`` in ``pack_b``). Both are kept.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import elf, macho


def short_name(name: str) -> str:
    """A demangled function name without its return type, argument list or the compiler's clone
    suffixes, as Waggle names functions elsewhere: ``void ns::f<int>(int) const [clone .cold]``
    is ``ns::f<int>``."""
    name = name.strip()
    while name.endswith("]") and " [clone " in name:
        name = name[: name.rindex(" [clone ")].rstrip()
    # LLVM's demangler writes the same suffixes, and an OpenMP region's body, as "f(int) (.omp_outlined)".
    while name.endswith(")") and " (." in name:
        name = name[: name.rindex(" (.")].rstrip()
    for qualifier in (" const", " volatile", " &&", " &"):
        if name.endswith(qualifier):
            name = name[: -len(qualifier)].rstrip()
    if name.endswith(")"):
        depth = 0
        for i in range(len(name) - 1, -1, -1):
            depth += {")": 1, "(": -1}.get(name[i], 0)
            if depth == 0:
                # "operator()" alone, as addr2line names an inlined lambda body: the parentheses
                # are the name, not an argument list.
                if not name[:i].endswith("operator"):
                    name = name[:i]
                break
    # The return type is whatever comes before the last space outside brackets.
    depth = 0
    for i in range(len(name) - 1, -1, -1):
        c = name[i]
        depth += {">": 1, ")": 1, "<": -1, "(": -1}.get(c, 0)
        if c == " " and depth == 0:
            return name[i + 1 :]
    return name


#: The lowest address the kernel uses on x86-64 and aarch64: a sample there skidded past the edge
#: of user space as the thread entered the kernel.
KERNEL_START = 0xFFFF_8000_0000_0000


def has_file(module: str) -> bool:
    """Whether @p module, as the collector names it, is a file: its path has a directory in it.
    Code the kernel or a loader made (the vDSO's "linux-vdso.so.1") has a name and no directory.
    Not Path.is_absolute, which on Windows wants a drive letter the session's Linux paths lack."""
    return "/" in module or "\\" in module


@dataclass(frozen=True)
class Frame:
    function: str
    file: str  # empty when the file has no line information for it
    line: int  # 0 likewise


@dataclass(frozen=True)
class Location:
    """What one address is: its module, its address in the module's file, and its frames."""

    address: int
    module: str = ""  # the module's path; empty when no module covers the address
    offset: int = 0  # the address in the module's file, as addr2line and objdump take it
    frames: tuple[Frame, ...] = ()  # innermost first; empty when it could not be resolved
    #: The address whose line @ref frames gives, when the instruction has no line of its own; 0 when
    #: the frames are the instruction's own.
    line_from: int = 0

    @property
    def inner(self) -> Frame | None:
        return self.frames[0] if self.frames else None

    @property
    def outer(self) -> Frame | None:
        return self.frames[-1] if self.frames else None

    @property
    def function(self) -> str:
        """The innermost function, or the module and offset when none is known."""
        if self.inner is not None and self.inner.function:
            return self.inner.function
        if self.module:
            # Code with no file (the vDSO) cannot be named closer than its module, so its samples
            # are counted together; a file's unnamed code keeps its offset, to look up by hand.
            if not has_file(self.module):
                return f"[{self.module}]"
            return f"{Path(self.module).name}+{self.offset:#x}"
        if self.address >= KERNEL_START:
            return "[kernel]"
        return f"{self.address:#x}"


@dataclass
class Result:
    locations: dict[int, Location] = field(default_factory=dict)
    tool: str = ""
    #: Modules whose addresses were left unnamed, and why: missing, rebuilt, or no tool.
    problems: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Tool:
    """A symbolizer: the command before the module's addresses, and which output it prints."""

    program: str
    args: tuple[str, ...]
    style: str  # "gnu" (addr2line, llvm-symbolizer) or "atos"

    @property
    def name(self) -> str:
        return Path(self.program).name


def _gnu_tool() -> Tool | None:
    """llvm-symbolizer, else addr2line, with their arguments before the file."""
    if path := shutil.which("llvm-symbolizer"):
        return Tool(path, ("--output-style=GNU", "--addresses", "--functions=linkage", "--demangle", "--inlines", "--obj"), "gnu")
    for name in (os.environ.get("ADDR2LINE", ""), "addr2line"):
        if name and (path := shutil.which(name)):
            return Tool(path, ("-a", "-f", "-C", "-i", "-e"), "gnu")
    return None


def _is_mach(module: dict[str, Any]) -> bool:
    """Whether the macOS collector recorded @p module, which then has an ``image`` address."""
    return "image" in module


def _arch(module: dict[str, Any]) -> str:
    """The slice of a macOS @p module that ran, empty if not known. A session from before it was
    recorded still says which libraries came from the shared cache, and Apple silicon runs that
    one's arm64e slice, where atos would read the arm64 one and name other functions."""
    if arch := module.get("arch", ""):
        return arch
    return "arm64e" if module.get("shared_cache") and platform.machine() == "arm64" else ""


def tool_for(module: dict[str, Any]) -> Tool | None:
    """The symbolizer that can read @p module's lines, as the module docstring says; None if none is on the path."""
    if not _is_mach(module):
        return _gnu_tool()
    llvm = shutil.which("llvm-symbolizer")
    if llvm and not module.get("shared_cache") and Path(f"{module['path']}.dSYM").is_dir():
        return Tool(llvm, ("--output-style=GNU", "--addresses", "--functions=linkage", "--demangle", "--inlines", "--obj"), "gnu")
    if atos := shutil.which("atos"):
        # Addresses are the image's own; -l gives where the image starts in them, the header's
        # address less the slide, which also finds an image in the shared cache.
        load = int(module.get("image", "0x0"), 16) - int(module.get("base", "0x0"), 16)
        slice_ran = ("-arch", arch) if (arch := _arch(module)) else ()
        return Tool(atos, (*slice_ran, "-fullPath", "-i", "-l", f"{load:#x}", "-o"), "atos")
    if llvm and not module.get("shared_cache"):
        return Tool(llvm, ("--output-style=GNU", "--addresses", "--functions=linkage", "--demangle", "--inlines", "--obj"), "gnu")
    return None


def _no_tool(module: dict[str, Any]) -> str:
    if not _is_mach(module):
        return "neither llvm-symbolizer nor addr2line is on the path"
    if module.get("shared_cache"):
        return "in the dyld shared cache, which only atos reads, and atos is not on the path"
    return "neither atos nor llvm-symbolizer is on the path"


def module_problem(module: dict[str, Any]) -> str:
    """Why @p module's file cannot be read for the run that recorded it; empty if it can."""
    path = Path(module.get("path", ""))
    if not has_file(str(module.get("path", ""))):
        return "no file (code the kernel or a loader made)"
    if module.get("shared_cache"):
        # atos reads the machine's shared cache, not a file; the file on disk, if any, is a stub.
        return ""
    if not path.is_file():
        return "the file is gone"
    recorded = module.get("build_id", "")
    if recorded and _is_mach(module):
        return "" if recorded in macho.uuids(path) else "rebuilt since the run (its UUID differs)"
    if recorded:
        found = elf.build_id(path)
        return "" if found == recorded else "rebuilt since the run (its build id differs)"
    size, mtime = module.get("size", 0), module.get("mtime_ns", 0)
    if size or mtime:
        st = path.stat()
        if st.st_size != size or st.st_mtime_ns != mtime:
            return "changed since the run (its size or time differs)"
    return ""


def module_of(modules: list[dict[str, Any]], address: int) -> dict[str, Any] | None:
    for module in modules:
        for start, end in module.get("ranges", []):
            if int(start, 16) <= address < int(end, 16):
                return module
    return None


def parse_gnu_output(text: str) -> dict[int, tuple[Frame, ...]]:
    """addr2line ``-a -f -i`` output, or llvm-symbolizer's in GNU style: each address on a line of
    its own, then a function line and a ``file:line`` line per frame, innermost first."""
    out: dict[int, tuple[Frame, ...]] = {}
    current: int | None = None
    frames: list[Frame] = []
    lines = [line for line in text.splitlines() if line.strip()]
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("0x") and all(c in "0123456789abcdefABCDEF" for c in line[2:]):
            if current is not None:
                out[current] = tuple(frames)
            current, frames = int(line, 16), []
            i += 1
            continue
        if i + 1 >= len(lines):
            break
        function, where = line, lines[i + 1].strip()
        where = where.split(" (discriminator", 1)[0]
        file, _, number = where.rpartition(":")
        name = "" if function == "??" else short_name(function)
        # A file with no line ("lib.cpp:?", from a library built without line information) is no
        # line information either.
        line_number = int(number) if number.isdigit() else 0
        frames.append(Frame(name, file if line_number and file not in ("", "??") else "", line_number))
        i += 2
    if current is not None:
        out[current] = tuple(frames)
    return out


_HEX = re.compile(r"^0x[0-9a-fA-F]+$")
_ATOS_FRAME = re.compile(r"^(?P<function>.+?) \(in (?P<image>[^)]*)\)(?: \((?P<file>.+):(?P<line>\d+)\)| \+ \d+)?$")


def parse_atos_output(text: str, addresses: list[int]) -> dict[int, tuple[Frame, ...]]:
    """``atos -i`` output for @p addresses, in their order: for each, a line per frame, innermost
    first, ``function (in image) (file:line)``, or ``function (in image) + offset`` where it knows no
    line, then a blank line. An address it cannot name prints as itself: no frames; one in an image
    whose symbols it lacks prints as an address ``(in image) + offset``: a frame with no name."""
    groups = [g.splitlines() for g in re.split(r"\n\s*\n", text.strip("\n")) if g.strip()]
    out: dict[int, tuple[Frame, ...]] = {}
    if len(groups) != len(addresses):
        return out  # misaligned: better unnamed than named wrongly
    for address, lines in zip(addresses, groups):
        frames = []
        for line in lines:
            m = _ATOS_FRAME.match(line.strip())
            if m is None:
                continue
            number = int(m["line"]) if m["line"] else 0
            # Code whose symbols the shared cache does not keep (a framework's private functions)
            # is named by atos with its own reckoning of the address: no name.
            name = "" if _HEX.match(m["function"]) else short_name(m["function"])
            frames.append(Frame(name, m["file"] if number else "", number))
        out[address] = tuple(frames)
    return out


_cache: dict[tuple[str, str, int, int, str], dict[int, tuple[Frame, ...]]] = {}


def _resolve(tool: Tool, module: dict[str, Any], offsets: list[int]) -> dict[int, tuple[Frame, ...]]:
    key = (module["path"], module.get("build_id", ""), module.get("size", 0), module.get("mtime_ns", 0), tool.name)
    known = _cache.setdefault(key, {})
    wanted = sorted(set(offsets) - known.keys())
    if wanted:
        proc = subprocess.run(
            [tool.program, *tool.args, module["path"]],
            input="\n".join(f"{o:#x}" for o in wanted) + "\n",
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        known.update(parse_atos_output(proc.stdout, wanted) if tool.style == "atos" else parse_gnu_output(proc.stdout))
    return {o: known.get(o, ()) for o in offsets}


#: How far past a line-0 instruction to look for the next line, in bytes: eight arm64 instructions,
#: about as many x86-64 ones.
LINE_LOOKAHEAD = 32


def _lineless(frames: tuple[Frame, ...]) -> bool:
    """Whether @p frames name a function but no line: an instruction the compiler gave line 0."""
    return bool(frames) and frames[0].line == 0 and bool(frames[-1].function)


def next_line(offset: int, frames: dict[int, tuple[Frame, ...]]) -> int | None:
    """The first offset after @p offset, within @ref LINE_LOOKAHEAD bytes, whose frames have a line
    in the same function as @p offset's; None if there is none. @p frames holds every offset looked at."""
    own = frames.get(offset, ())
    for after in range(offset + 1, offset + LINE_LOOKAHEAD + 1):
        found = frames.get(after, ())
        if not found or found[-1].function != own[-1].function:
            return None  # past the function's end
        if found[0].line:
            return after
    return None


def _with_lines(tool: Tool, module: dict[str, Any], offsets: list[int]) -> dict[int, tuple[tuple[Frame, ...], int]]:
    """Each of @p offsets' frames, and the offset whose line they give (0 for its own)."""
    frames = _resolve(tool, module, offsets)
    lineless = [o for o in offsets if _lineless(frames[o])]
    if lineless:
        ahead = sorted({o + k for o in lineless for k in range(1, LINE_LOOKAHEAD + 1)} - frames.keys())
        frames.update(_resolve(tool, module, ahead))
    out: dict[int, tuple[tuple[Frame, ...], int]] = {}
    for o in offsets:
        if o in lineless and (after := next_line(o, frames)) is not None:
            out[o] = (frames[after], after)
        else:
            out[o] = (frames[o], 0)
    return out


def own_lines(module: dict[str, Any], offsets: list[int]) -> dict[int, int]:
    """The line of each of @p offsets in @p module's file, its own and innermost, 0 where it has none:
    for a listing of machine code, where an instruction's line is not moved."""
    tool = tool_for(module)
    if tool is None or module_problem(module):
        return {}
    return {o: f[0].line if f else 0 for o, f in _resolve(tool, module, offsets).items()}


class SavedNames:
    """The functions a session names itself: its ``functions``, each a start, an end and a name."""

    def __init__(self, functions: list[list[str]]) -> None:
        self._functions = sorted((int(start, 16), int(end, 16), short_name(name)) for start, end, name in functions)
        self._starts = [start for start, _, _ in self._functions]

    def at(self, address: int) -> str:
        """The function holding @p address; empty if the session names none."""
        i = bisect_right(self._starts, address) - 1
        return self._functions[i][2] if i >= 0 and address < self._functions[i][1] else ""


def symbolize(modules: list[dict[str, Any]], addresses: list[int], functions: list[list[str]] | None = None) -> Result:
    """Name each of @p addresses through @p modules, the ``cpu`` extension's module map, or where
    that gives no name through @p functions, the names saved with the samples."""
    result = Result()
    saved = SavedNames(functions or [])
    used: set[str] = set()
    by_module: dict[str, tuple[dict[str, Any], list[int]]] = {}
    for address in set(addresses):
        module = module_of(modules, address)
        if module is None:
            result.locations[address] = Location(address)
            continue
        by_module.setdefault(module["path"], (module, []))[1].append(address)
    for path, (module, members) in by_module.items():
        base = int(module.get("base", "0x0"), 16)
        tool = tool_for(module)
        problem = module_problem(module) or ("" if tool else _no_tool(module))
        frames = {} if problem or tool is None else _with_lines(tool, module, [a - base for a in members])
        if problem:
            named = any(saved.at(a) for a in members)
            result.problems[path] = problem + ("; its functions are named as the run saved them, without lines" if named else "")
        elif tool is not None:
            used.add(tool.name)
        for address in members:
            found, line_from = frames.get(address - base, ((), 0))
            if not (found and found[-1].function) and (name := saved.at(address)):
                found = (Frame(name, "", 0),)
            result.locations[address] = Location(address, path, address - base, found, line_from + base if line_from else 0)
    result.tool = ", ".join(sorted(used)) if used else (tool.name if (tool := _gnu_tool()) else "")
    return result
