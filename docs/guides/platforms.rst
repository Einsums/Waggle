..
    Copyright (c) The Einsums Developers. All rights reserved.
    Licensed under the MIT License. See LICENSE.txt in the project root for license information.

=========
Platforms
=========

Waggle builds and is tested on Linux, macOS and Windows; what differs is what each platform offers.

.. list-table::
    :header-rows: 1
    :widths: 28 24 24 24

    * -
      - Linux
      - macOS
      - Windows
    * - Zones, reports, sessions, server
      - yes
      - yes
      - yes
    * - Finding programs (mDNS)
      - Avahi daemon
      - Bonjour
      - Windows 10 1809+
    * - ``counters`` source
      - perf: cycles, instructions, cache and branch misses
      - XNU: cycles and instructions, P/E split
      - not yet
    * - ``numa`` source
      - yes, with two nodes or more
      - no (one node)
      - not yet
    * - ``roofline`` source
      - perf: Intel cores from Broadwell on
      - no (no public FLOP counters)
      - no
    * - ``sampling`` source
      - perf: cycles, or the CPU clock without a PMU
      - yes, by suspending each running thread
      - no
    * - ``waggle calibrate``
      - yes
      - yes (portable loop)
      - not built (MSVC)
    * - ``energy`` source
      - no (RAPL is per package)
      - yes, per thread
      - no
    * - ``openmp`` source
      - LLVM or Intel runtime
      - LLVM runtime
      - not tested
    * - ``signposts`` source
      - no
      - yes
      - no
    * - Device work
      - C interface
      - Metal, C interface
      - C interface

Linux
=====

Hardware counters, sampling and the roofline counters need ``kernel.perf_event_paranoid`` at 2 or less; Ubuntu sets 4.
At 1 or less, ``sampling`` also gives the line where each blocked thread waits.
In a container, the runtime's seccomp profile blocks ``perf_event_open`` unless the container has ``CAP_PERFMON``; the sources' status says which stopped them.
The ``roofline`` source knows the FLOP events of Intel cores from Broadwell on, without efficiency cores; AMD's and Arm's are to come once checked on real machines.
A virtual machine often has no PMU: ``sampling`` then samples the CPU clock, and ``roofline`` says it is unavailable.
Some pass the FLOP events through but not the last-level cache misses, which then count nothing; ``roofline`` checks for that before it starts, and says it is unavailable there too.
``waggle cpu`` names samples with ``addr2line`` from binutils, or ``llvm-symbolizer`` where it is on the path, and disassembles with ``objdump``; it reads the program's files, so run it where they are.
Avahi's client library is loaded only when the server starts, so a machine without Avahi runs the server unadvertised.
OpenMP regions need LLVM's libomp (which runs GCC-compiled code too) or Intel's runtime; GCC's libgomp has no OMPT.

macOS
=====

A virtual Mac, such as a CI runner, has no performance counters; the ``counters`` source says so.
``waggle cpu`` names samples with ``atos``, which comes with Xcode's command-line tools, or ``llvm-symbolizer`` for a file with a dSYM beside it; it reads the program's files and the object files the build left, so run it where they are.
Recording signposts from a CI runner needs ``sudo DevToolsSecurity -enable``.

Windows
=======

The library is ``waggle.dll``; programs and the Python module find it beside them or on ``PATH``.
Waggle writes its report and session file from an exit hook installed when the header is included, because Windows stops a process's other threads before DLLs unload.
The DNS-SD functions are looked up at run time, so an older Windows still loads Waggle.
