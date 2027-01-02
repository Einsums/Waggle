# Waggle

A low-overhead tracing profiler for C and C++ libraries.
Every library in a process records into one shared collector, so their zones form a single tree, and a terminal viewer shows it live.

**Documentation: https://einsums.github.io/Waggle** (built from `docs/`; this page is a summary).

Waggle came out of [Einsums](https://github.com/Einsums/Einsums), whose profiler it was, so that Einsums, Nectar and other libraries can profile one program together.

## Instrumenting a library

```cpp
#include <Waggle/Waggle.hpp>

namespace mylib {
WAGGLE_DEFINE_DOMAIN("mylib")

void solve(int n) {
    WAGGLE_ZONE("solve n={}", n);
    WAGGLE_ANNOTATE("method", "cg");
    // ...
}
} // namespace mylib
```

- `WAGGLE_ZONE` times the rest of its scope.
  A formatted name is cached per call site and value, so a repeated name costs no formatting.
- `WAGGLE_DEFINE_DOMAIN` names the library a zone belongs to.
  It works by name lookup from where the zone is written, so a zone in a header belongs to its library wherever it is compiled.
- `WAGGLE_ANNOTATE` attaches a value to the open zone, and `WAGGLE_MEM_ALLOC` and `WAGGLE_MEM_FREE` record memory against it.
- `WAGGLE_DISABLE`, defined before the header, compiles a library's zones out without changing anything else.

Link `Waggle::waggle` from CMake:

```cmake
find_package(Waggle REQUIRED)
target_link_libraries(mylib PRIVATE Waggle::waggle)
```

### From C

The collector's interface is plain C (`<Waggle/Waggle.h>`), which the C++ layer above wraps.
C code registers a call site once and pairs each begin with an end:

```c
#include <Waggle/Waggle.h>

static uint32_t site;

void solve(int n) {
    if (waggle_zone_begin(site, 0)) {
        waggle_annotate_i64(waggle_intern("n", 1), n);
        /* ... */
        waggle_zone_end();
    }
}

void mylib_init(void) {
    site = waggle_register_site("solve", 5, __FILE__, __LINE__, __func__, waggle_register_domain("mylib", 5));
}
```

Close a zone only when `waggle_zone_begin` returned 1: recording may be switched on or off while a zone is open.
Any language that can call C functions can use the same interface.

### From Python

```python
import waggle

SOLVE = waggle.Zone("solve")      # the site is registered once

def solve(n):
    with SOLVE:
        waggle.annotate("n", n)
        ...

@waggle.profile
def build_fock(density):
    ...

print(waggle.snapshot().find("solve").call_count)
```

`waggle._core`, a compiled module over the C interface, does the recording; build it with `-DWAGGLE_BUILD_PYTHON=ON`, which needs [apiary](https://github.com/Einsums/Apiary) and nanobind or pybind11 (`-DAPIARY_BACKEND=pybind11`), 3.0 or newer either way.
Apiary 2.0 or newer is needed; its conda-forge package brings the clang builtin headers it parses with.
Python zones belong to the domain `python` unless given another.

## One collector per process

The collector is a shared library behind a C interface (`<Waggle/Waggle.h>`), so libraries built against different minor versions share it.
A second copy loaded into the same process, as a Python extension bundling its own would be, finds the first, switches itself off and says so.
The active collector then records which libraries' zones are missing.

## Settings

Libraries configure the collector, and the first explicit setting wins.
The environment fills in what no library set.
The report and the session file are written when the last library calls `waggle_finalize`, or at exit for a program that never does.
At exit, a program that never opened a zone writes no report.

| Variable | Meaning |
| --- | --- |
| `WAGGLE_DISABLE` | record nothing at run time (the macro of the same name compiles zones out) |
| `WAGGLE_REPORT`, `WAGGLE_REPORT_FILE` | write a text report at the end |
| `WAGGLE_REPORT_APPEND`, `WAGGLE_REPORT_DETAILED` | append to the report file; add min, max and mean |
| `WAGGLE_SERVER`, `WAGGLE_PORT` | serve live data to the viewer (default port 19216) |
| `WAGGLE_SAVE` | save the session as JSON |
| `WAGGLE_WAIT_FOR_VIEWER` | hold the program until a viewer connects |
| `WAGGLE_MAX_DISTINCT_CHILDREN` | names a zone keeps before the rest fold into "(other)" |
| `WAGGLE_DISABLE_DOMAINS` | libraries whose zones are not recorded, comma-separated |
| `WAGGLE_SOURCES` | optional instruments to turn on, comma-separated (see below) |
| `WAGGLE_TRACE` | write every zone to a Perfetto trace for [ui.perfetto.dev](https://ui.perfetto.dev) (`{pid}` becomes the process id) |

## Sources

Sources are instruments that record zones nobody wrote, each off unless `WAGGLE_SOURCES` names it.
Each records into a domain of its own, so switching that domain off mutes it while the program runs.
The viewer and the report say why a source that was asked for records nothing.

| Source | What it records |
| --- | --- |
| `counters` | each zone's hardware counters: cycles, instructions, cache and branch misses through Linux perf; cycles and instructions, and the efficiency cores' share, through XNU on macOS |
| `energy` | each zone's energy, and the efficiency cores' share of it, sampled from macOS's per-thread estimate at no cost to the zone |
| `numa` | which NUMA node each large block's pages are on, against the nodes the threads that use it run on (Linux) |
| `openmp` | each parallel region, each thread's share of it, and the barrier waits inside, through OMPT |
| `roofline` | each zone's floating-point operations and an estimate of the bytes it moved to and from DRAM, from hardware counters (Linux) |
| `sampling` | where each zone's CPU time goes, by instruction address: about a thousand samples a second per thread, each credited to the zone open on its thread (Linux and macOS); on macOS, also how long each zone was blocked, on what and at which line |
| `signposts` | every zone also as an `os_signpost` interval, so Instruments shows it beside its own CPU, GPU and memory tracks (macOS) |

`docs/guides/sources.rst` describes each in full, with what it costs and what each platform allows.
`counters` costs a system call as each zone opens and as it closes, a few hundred nanoseconds against a few for a zone without counters, so time coarse zones with it.
A thread counts if the source was asked for when it first recorded.
On Linux, `kernel.perf_event_paranoid` must be 2 or less, and a virtual machine often has no hardware counters; on macOS the reading needs no root, but only cycles and instructions are open to it.

`signposts` puts zones under the subsystem `waggle`, one category per library, so Instruments' os_signpost or Logging instrument shows each library in its own lane; `xcrun xctrace record --template Logging --launch -- ./program` records them from the command line.
A zone's name is the interval's message, as an interval's own name must be fixed when the program is built.

`openmp` needs an OpenMP runtime with OMPT: LLVM's libomp, which also runs GCC-compiled code, or Intel's; GCC's own libgomp has none.
The runtime looks for a tool once, when it starts, so the source must be asked for before the program's first OpenMP call: in the environment, or by configuring Waggle first.
A region is named after the function it is in; one that shares nothing with its function, last in it, can be compiled as a jump into the runtime and is then named after the function's caller.

## Device work

GPU work runs asynchronously, so a host zone around a launch times the launch, not the work.
Device work is recorded once it is done, with the times the device measured, on a track per device queue, and named after the host zone that submitted it.
It does not nest in the host's call tree; the viewer shows it as rows of its own on the timeline and as a table of time per name.

From Objective-C++, `<Waggle/Metal.h>` records a Metal command buffer:

```objc
#include <Waggle/Metal.h>

id<MTLCommandBuffer> buffer = [queue commandBuffer];
[kernel encodeToCommandBuffer:buffer ...];
WAGGLE_METAL_ZONE(buffer, "mps gemm"); // before commit
[buffer commit];
```

Other devices use the C interface: `waggle_device_submit()` where the work is submitted, then `waggle_device_span()` with the device's times, converted to `waggle_steady_ns()`'s clock, once it is done.

## The viewer

```sh
waggle                    # attach to a program run with WAGGLE_SERVER=1
waggle --load run.json    # open a saved session
waggle report run.json    # hotspots or the tree, as text, CSV or JSON
waggle diff a.json b.json # compare two sessions
```

The viewer needs [Textual](https://textual.textualize.io); `report` and `diff` do not.
Libraries add panels and actions through `waggle.plugin`, and `waggle.testing` has a fake server for testing them.

## Building

```sh
conda env create -f environment.yml
conda activate waggle-dev
cmake -S . -B build -GNinja
cmake --build build
ctest --test-dir build
```

Waggle builds and is tested on Linux, macOS and Windows.
A program's server advertises itself over mDNS, so the viewer finds it without being told the port (the viewer needs the `zeroconf` package for this).
The advertising uses each platform's own responder: Bonjour on macOS, the Avahi daemon on Linux, and the DNS-SD service of Windows 10 1809 and later.
Where none is running, the server still listens and the viewer connects by host and port.

## License

MIT; see [LICENSE.txt](LICENSE.txt).
