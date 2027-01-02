..
    Copyright (c) The Einsums Developers. All rights reserved.
    Licensed under the MIT License. See LICENSE.txt in the project root for license information.

=======
Formats
=======

The live stream
===============

The server writes JSON lines over TCP: one object per line, each with a ``type``.

``meta``
    Once, on connect: the process (``pid``, ``hostname``, ``executable``, ``executable_path``, ``start_time``), the libraries that called ``init`` (``clients``, each with ``name``, ``version``, ``git_commit``, ``git_branch``, ``git_dirty``, ``build_type``), collector copies switched off (``duplicates``, each with ``path`` and ``abi``), request handlers (``handlers``), sources and their states (``sources``, each with ``name``, ``state``, ``detail``), what the run is measured under (``conditions``, below), and the counters zones carry (``counters``).

``snapshot``
    The call tree of every thread: ``threads`` maps a thread id to its ``name`` and ``children``, each a zone with ``name``, ``call_count``, ``exclusive_ms``, ``inclusive_ms``, ``exclusive_min_ms``, ``exclusive_max_ms``, ``stddev_ms``, ``file``, ``line``, ``function``, ``annotations``, ``counters``, ``histogram``, ``memory``, ``energy`` (``nj`` and ``e_core_nj``, with the energy source) and its own ``children``.
    Also ``seq``, ``dropped`` (events lost to full rings), and the current ``handlers``, ``sources`` and ``conditions``, which can change after ``meta``.

``timeline``
    Recent zones for the Gantt chart, ``events``: each with ``tid``, ``name``, ``start_ms`` and ``end_ms``; device work has ``track`` in place of ``tid``.

``memory``
    The allocation track: ``samples`` as ``[t_ms, live_bytes]`` pairs, the sequence number ``seq`` of the last, ``live_bytes``, ``untracked``, and ``live``, the largest blocks still allocated (``address``, ``bytes``, ``t_ms``, ``tid``, ``zone``).
    The first after connecting holds the whole curve; later ones only what is new.
    Samples are consecutive, so a viewer drops those it already has by ``seq``.

``devices``
    Device work by ``track`` and ``name``: ``count``, ``total_ms``, ``min_ms``, ``max_ms`` and the ``submitter`` zone; sent when it changes.

``log``, ``output``
    A library's log messages (``level``, ``timestamp``, ``file``, ``line``, ``function``, ``message``) and printed output.

``response``
    The answer to a viewer's ``request``: ``{"type": "request", "id": ..., "method": ..., "params": {...}}`` is answered with ``{"type": "response", "id": ..., "data": {...}}``.
    Besides the handlers libraries register, the collector answers ``cpu`` with the ``cpu`` extension a session file would hold now (below), or ``{}`` when no CPU source has run.

Messages a library publishes carry its own ``type``.
All times are milliseconds since the program started.

Session files
=============

A session file is a JSON object, or ``{"sessions": [...]}`` holding several (saving to a file that already has one appends).
Each session holds:

``format``, ``version``
    ``"waggle-session"`` and ``1``.
``label``, ``meta``
    The session's name, and the program as in the stream's ``meta`` message, without ``handlers``.
    ``conditions`` is what the run was measured under, from readings as it started, every 5 seconds, and as the file was written: ``power`` (``start``, ``end``: ``ac``, ``battery`` or ``unknown``; ``changes``, each ``[seconds, source]``), ``low_power_mode`` (true if it was on at any reading), ``thermal`` (``start``, ``end`` and ``worst``: ``nominal``, ``moderate``, ``heavy``, ``trapping``, ``sleeping``, ``throttled`` or ``unknown``), ``other_cpu`` (cores every other process together kept busy, on average), ``duration_s``, ``cores`` (``logical`` and, where the machine has two kinds, ``performance`` and ``efficiency``) and ``env`` (those set of ``OMP_NUM_THREADS``, ``VECLIB_MAXIMUM_THREADS``, ``OPENBLAS_NUM_THREADS`` and ``MKL_NUM_THREADS``; no other variable is read).
    What the platform does not tell is ``unknown`` or null.
    ``power`` and ``other_cpu`` are read on every platform: a Linux machine that lists no power supply, as most desktops and servers do not, gives ``unknown``, and so does ``other_cpu`` on Windows with more than 64 processors, as null.
    On a Linux virtual machine ``other_cpu`` includes the time the host gave to others while the machine had work to do.
    ``low_power_mode`` is macOS's Low Power Mode and Windows' battery saver; Linux gives null.
    ``thermal`` is macOS's pressure level; on Linux with an Intel processor, ``throttled`` where a processor slowed itself for heat since the reading before, else ``nominal``, so that ``start`` is the first stretch between two readings; elsewhere ``unknown``.
    ``performance`` and ``efficiency`` cores are told apart on macOS only.
``seq``, ``dropped``, ``threads``
    The call trees, as in the stream's ``snapshot`` message.
``memory``, ``devices``
    The allocation track and device work, as in the stream.
``extensions``
    What libraries added, each under its own namespaced key (``einsums.compute_graphs``; ``<library>.settings``, a flat object, is what ``waggle diff`` compares), the results of ``<Waggle/Bench.hpp>``, and the collector's own:
    ``benchmarks``, a list with each benchmark's ``name``, the time of one call in nanoseconds (``ns``, the median batch's; ``min_ns`` and ``max_ns``, the fastest and slowest), ``calls`` in a batch, ``batches`` timed, ``warmup`` batches before them, and ``flops``, ``bytes`` and ``items`` per call where the program gave them;
    ``cpu``, with the ``sampling`` or ``roofline`` source: ``schema`` (``"waggle.cpu/1"``), ``machine`` (``host``, ``cpu`` model, ``sockets``, ``cpus``: the machine file's key); with the ``numa`` source ``numa``: ``nodes``, ``node_cpus``, ``passes``, ``busy_s_by_node`` (the threads' CPU time on each node), ``blocks`` (each with the ``zone`` that allocated it, ``thread``, ``address``, ``bytes``, ``t_ms``, ``freed``, ``busy_s_by_node`` while it was live, and ``placements``, each ``t_ms``, ``pages`` by node, ``untouched``, ``sampled`` and ``huge_pct``) and ``migrations`` (``zone``, ``thread``, ``count``); and with sampling ``sampling`` (``event``: ``cycles``, ``cpu-clock`` or, on macOS, ``suspend``; ``rate_hz``, ``callchain``, ``threads``, ``samples``, ``lost``, and ``blocked_samples`` where the source looks for blocked threads, the periods of ``rate_hz`` it found one for, with ``blocked_note``, what it could not tell of the waits and what would give it, when there is such), ``modules``, each loaded file's ``path``, ``build_id`` (hexadecimal, empty when it has none, and then its ``size`` and ``mtime_ns`` instead; on macOS the image's UUID), load ``base`` (on macOS the slide) and executable address ``ranges``, and on macOS ``arch``, which architecture's slice of the file was loaded, ``image``, the address its header was mapped at, and ``shared_cache``, whether it came from the dyld shared cache, ``zones``, each with its ``thread``, its ``path`` of zone names from the thread's root, its ``samples``, its ``addresses`` (hexadecimal address to samples, most first) and, with call chains, its ``callers``: ``[caller, callee, samples]`` for samples in code without line information, the caller the innermost frame in code with it and the callee the frame just inside that call, both addresses within their instructions, and, for an OpenMP region's zone, ``workers``: the samples of the other threads' shares of it, in the same form (``samples``, ``addresses``, ``callers``), counted in their own zones too, and, for a zone whose thread was found blocked, ``blocked``: ``samples``, how many times, each standing for one period of ``rate_hz`` and in no other count, ``waits``, ``[address, caller, callee, samples]`` for each place it waited, the caller and callee as in ``callers`` and null where the chain gives none, the address null where the place is not known (Linux), and a fifth entry, the system call's name (``futex lock`` for a futex call that waits for a mutex), where no function there has a name (Linux), and for an OpenMP region's zone ``workers``, the same of its other threads, ``no_zone``, the samples taken outside every zone, in the same form, ``blocked`` included, and in a saved session ``functions``, the functions that hold the sampled addresses, each ``[start, end, name]`` with the name demangled in full; one without a symbol is left out.

The viewer's own saves nest the trees under ``snapshot`` and add ``bookmarks`` and ``node_history``; both shapes load.

The machine file
================

``waggle calibrate`` keeps each machine's measured peaks in the machine file (``WAGGLE_MACHINE_FILE``, else ``~/.cache/waggle/machine.json``), and a library's own calibration may write it too: ``{"schema": "waggle.machine/1", "machines": [...]}``, one entry per ``host`` and ``cpu`` model, each with ``sockets``, ``cpus``, ``threads`` (those measured with), ``complete`` (whether that was every CPU), ``calibrated`` (an ISO 8601 time) and ``peak``: ``fp64_gflops`` and ``fp32_gflops`` for the whole machine, ``fp64_gflops_per_core`` and ``fp32_gflops_per_core``, ``dram_gbs`` and ``dram_gbs_per_socket`` (a list).
A writer replaces the entry for its host and CPU and keeps the rest.
``waggle cpu`` takes a session's own machine, or else the latest entry for the same CPU and socket count, as a cluster's nodes are alike.

Traces
======

The ``trace`` setting writes a `Perfetto <https://perfetto.dev>`_ trace: a protobuf ``Trace`` of ``TracePacket`` messages, as Perfetto's ``protos/perfetto/trace`` define them.
Each recording thread is a packet sequence of its own, starting with a clock snapshot and its track; its zones are ``TrackEvent`` begins and ends, with interned names, call sites and argument names, and times on an incremental clock of the sequence's own.
Sequence 1 holds the tracks (process, threads, device queues, counters), device work and counters, with absolute ``CLOCK_MONOTONIC`` times.
:doc:`/guides/traces` says what each track holds.

Recordings
==========

``waggle --record`` writes one ``{"_ts": seconds, "_msg": message}`` object per line: each message of the stream with when it arrived, which ``--replay`` uses to pace it.
