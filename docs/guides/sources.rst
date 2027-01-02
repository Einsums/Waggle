..
    Copyright (c) The Einsums Developers. All rights reserved.
    Licensed under the MIT License. See LICENSE.txt in the project root for license information.

=======
Sources
=======

A *source* is an optional instrument built into the collector: it records zones, or adds to them, without anyone writing them by hand.
Each is off unless the ``sources`` setting names it:

.. code-block:: console

    $ WAGGLE_SOURCES=counters,openmp ./myprogram

Each source records into a domain of its own (``openmp``, for one), so switching that domain off mutes it while the program runs.
And each reports its state, so a source you asked for that records nothing says why rather than staying silent:

``off``
    Not asked for.
``active``
    Recording; the detail names what it attached to.
``waiting``
    Asked for, but what it instruments has not started (no OpenMP runtime yet, no thread recorded since).
``missed``
    Asked for after what it instruments started; the detail says what to change.
``unavailable``
    This platform or machine cannot do it; the detail says why.

The state is in the report, in the viewer's status bar (with one warning per session), and in ``waggle_source_status``, ``waggle::source_status`` and ``waggle.source_status``.

counters
========

Each zone's hardware counters, read as it opens and as it closes:

* **Linux**: cycles, instructions, cache misses and branch misses, through ``perf_event_open``, read in user space with ``rdpmc`` on x86-64, or as one group in one system call.
  ``kernel.perf_event_paranoid`` must be 2 or less, and a virtual machine often has no hardware counters; the status says which.
* **macOS**: cycles and instructions, and the share of each that ran on the efficiency cores, through XNU's per-thread counts.
  No root is needed.
  Cache and branch misses are configurable counters, which macOS opens only to root.
  A virtual Mac has no counters, and says so.
* **Windows**: none yet.

On x86-64 Linux a thread reads its counters in user space, with ``rdpmc``, about 30 ns a reading, so a counted zone costs about 90 ns against about 20 for an uncounted one (Xeon 6972P, a node to itself).
Where the kernel does not allow that (``/sys/bus/event_source/devices/cpu/rdpmc`` at 0, software events), when the counters share the PMU in turns, or for a moment when the kernel has moved one off it, a reading is a system call, a few hundred nanoseconds, and a counted zone costs about 800 ns; the status says which.
On macOS a reading is a system call, about 100 ns on an M4, so a counted zone costs about 200 ns.
That suits zones that last microseconds or more.
A thread counts if the source was asked for when it first recorded.

The viewer's ``M`` panel derives IPC and misses per thousand instructions from them, and the report's detailed form lists them per zone.

energy
======

The energy each zone used, on macOS, and the share of it on the efficiency cores.

.. code-block:: console

    $ WAGGLE_SOURCES=energy WAGGLE_REPORT_DETAILED=1 ./myprogram

The figure is XNU's per-thread estimate from the CPU's power model, in nanojoules: good for comparing zones, and work on performance and efficiency cores, but not a meter's reading.
The kernel updates it every few milliseconds, not continuously, so Waggle samples it rather than reading it per zone: as the consumer drains, it reads every recording thread's energy, and credits each change to the zone that was open on that thread when it was read.
A zone pays nothing for it; the consumer pays one read, about 160 ns, per thread per pass.

What that means for the numbers:

* A zone's energy is *exclusive*, as its time is: a parent's own energy excludes its children's.
* A zone of about 100 ms or more gets a figure that is its own.
  Shorter zones get their share over many calls, as a sampling profiler's would, rather than an exact figure each.
* Energy a zone used in its last few milliseconds can arrive in the zone after it, once the kernel adds it.
* A thread that waits uses next to nothing, so a zone that sleeps gets next to nothing.

Every thread that records is read, whenever the source was asked for.
Linux has no per-thread energy (its RAPL measures a whole processor package), and a virtual Mac estimates none; the source says so.

numa
====

Which NUMA node each large block's pages are on, set against the nodes the program's threads run on, on Linux.
Its target is the first-touch mistake: one thread initializes a tensor, every page lands on that thread's node, and threads on other nodes then read it across the interconnect at a fraction of local bandwidth.
No counter makes that obvious, and it can halve a bandwidth-bound contraction on a machine of two sockets.

.. code-block:: console

    $ WAGGLE_SOURCES=numa WAGGLE_SAVE=run.json ./myprogram
    $ waggle cpu run.json --numa

The blocks are those recorded with an address (``WAGGLE_MEM_ALLOC_AT``) of ``numa_min_bytes`` (16 MB) or more, the 64 largest.
At most every 500 ms, and as the session is saved, the consumer asks the kernel where 256 pages spread over each block are (``move_pages`` with no target, which only queries), reads each thread's CPU and CPU time from ``/proc``, and each block's share of huge pages from ``/proc/self/smaps``.
A block's placement is kept each time it changes, so the session shows when pages moved.
``waggle cpu --numa`` lists every block, and these findings, each naming the zone that allocated the block:

* **First touch**: a block 90% or more on one node while 25% or more of the threads' CPU time, while it was live, ran on other nodes.
  Initialize it in parallel with the compute's schedule, or interleave it.
* **Untouched pages**: more than half of a block never touched; it is larger than it needs to be, or allocated well before it is used.
* **Thread migration**: a thread ran on another node with a zone still open; bind threads (``OMP_PROC_BIND=close``, ``OMP_PLACES=cores``).
* **No huge pages**: a block of 1 GB or more with under 10% of its pages huge.

With the source on, each thread writes a zone's opening as it happens, as with ``sampling``, so the zone open on a thread is known when it moves: about 33 ns a zone rather than 20 on a Xeon 6972P.
A block freed without ``WAGGLE_MEM_FREE`` is seen as gone once its pages are unmapped, not as untouched.
On a machine of one node the source says it is unavailable.

openmp
======

OpenMP parallel regions, through the runtime's OMPT interface:

``omp parallel: <function>``
    The region, on the thread that encountered it, named after the function it is in.
``omp work: <function>``
    Each thread's share of the region.
``omp barrier wait``, ``omp barrier wait (end of region)``, ...
    Time a thread spent waiting at a barrier, by kind.

Together they show what a region's fork costs, how the work divided, and who waited for whom.
A worker's share ends where it reaches the region's closing barrier, so the idle time between regions is not counted as work.
The primary thread's wait at that barrier is recorded: it is how long the slowest worker kept the region open.

With the sampling source too, a worker's samples stay in its share, and are also counted on the region's zone, apart from its own: ``waggle cpu`` lists the lines its workers spent their time on below the zone's own hot lines, so the zone that started the work sees where it went.
They are in no zone's share of the samples twice.
The time its workers were blocked is given in the same way.

The OpenMP runtime must support OMPT: LLVM's libomp does, and serves GCC-compiled code too; Intel's does; GCC's own libgomp does not.
The runtime asks for a tool once, when it starts, so ask for the source before the program's first OpenMP call, in the environment or by configuring Waggle first.
Worksharing chunks and explicit tasks are not recorded: a loop of many small chunks would multiply the events.

Regions are named from the code address of the call into the runtime, using the module's symbol table, so functions with hidden visibility are named too.
A region that shares nothing with its function and comes last in it can be compiled as a jump into the runtime, and is then named after the function's caller.

roofline
========

Each zone's floating-point operations and an estimate of the bytes it moved to and from DRAM, on Linux, from hardware counters read as the zone opens and closes.

.. code-block:: console

    $ WAGGLE_SOURCES=roofline WAGGLE_SAVE=run.json ./myprogram
    $ waggle cpu run.json

``waggle cpu`` gives each counted zone its GFLOP/s, its estimated GB/s and its arithmetic intensity (FLOPs per byte), over its inclusive time: the counters include what the zone's children did.

* **FLOPs** come from Intel's ``FP_ARITH_INST_RETIRED`` events, one for scalar instructions and one for each width of packed ones, weighted by the operations each does (a 512-bit FMA of doubles is 16) and summed as they are read, so a zone's count is exact.
  ``roofline_precision`` picks double (``fp64``, the default) or single (``fp32``).
  Intel cores from Broadwell on are known, servers and client parts without efficiency cores; the events of AMD and Arm cores wait to be checked on real machines, and until then the source says it is unavailable there.
* **Bytes** are last-level cache misses times 64, per thread: an estimate, exact in whom it credits but low for streaming code, as lines the hardware prefetches are not misses.
  A zone that streams 512 MB counts roughly half of it.
  Before taking the event, the source flushes 4096 lines from every cache and reads each once, about half a millisecond; where the event counts far fewer misses than that, as on virtual machines whose hypervisor passes the FLOP events through but not this one, the source says it is unavailable rather than give every zone zero bytes.

``waggle cpu`` also says what the numbers mean, zone by zone, in *findings* that name the numbers behind them: one line taking 30% or more of a zone's samples, 30% or more of them in a library called from one line, compute-bound work at under 25% of a core's peak, moving over twice the compulsory DRAM bytes, 1.2x or more the FLOPs it needs, four times its ideal time or more, and the ``numa`` source's placement findings.
They read only the summary's neutral numbers, so they hold whatever measured them.

With a calibration, each counted zone also gets what its numbers mean against the machine:

.. code-block:: console

    $ waggle calibrate          # once per kind of machine, in an exclusive job
    $ waggle cpu run.json

* **Share of peak**: its FLOP rate against one core's measured peak, as a zone's counters are its own thread's: how busy the arithmetic units of the cores it ran on were.
* With the ``work.flops`` and ``work.bytes`` annotations a library gives an operation (the least FLOPs and DRAM bytes its problem needs, per call), **redundant FLOPs** (counted over needed, above 1 for padding, recomputation or masked lanes), **byte efficiency** (needed over counted bytes, 1 when each operand crossed DRAM once), **gap to ideal** (its time over the larger of its FLOPs at the machine's peak and its bytes at the machine's bandwidth: the most it could speed up) and whether its work is **compute or memory bound**.

``waggle calibrate`` runs ``waggle-calibrate``, built with Waggle, which runs fused multiply-adds at the widest width the CPU has on every core at once, then a STREAM triad on each socket, and keeps the peaks in the machine file.
Peaks are measured rather than taken from a data sheet, as turbo and wide-vector frequency limits make those wrong by 20% or more; so it needs the machine to itself.
On a shared login node, ``--threads 2`` checks it works, and the result says it is partial.
One calibration serves every node with the same CPU.

The source shares each thread's counter group with ``counters``: with both asked for, a zone carries cycles and instructions beside the FLOPs and bytes, and not the counters source's cache and branch misses.
A group holds cycles, instructions and five more events; where the PMU cannot hold them at once (four general counters per thread with hyper-threading on), it is split in two, which take turns, and the counts are scaled by the time each ran, as ``perf`` does.
The status then says so, as short zones carry more error.
The counters are chosen before any thread opens them, so ask for the source in the environment, or configure Waggle before threads record.
Reading costs a zone what ``counters`` does, as it opens and as it closes: in user space when the group fits the PMU, about 115 ns a zone on a Xeon 6972P for its seven events, and a system call when it is split.

sampling
========

Where each zone's CPU time goes, by instruction address, on Linux and macOS: every running thread of the process is stopped about a thousand times a second, where it was is recorded, and each sample is credited to the zone open on its thread at that moment.

.. code-block:: console

    $ WAGGLE_SOURCES=sampling WAGGLE_SAVE=run.json ./myprogram
    $ waggle cpu run.json

On Linux the samples come from ``perf_event_open``: hardware cycles at ``sampling_rate`` (997 Hz) per thread, user space only, which ``kernel.perf_event_paranoid`` 2 allows; on a machine without hardware counters, as many virtual machines are, the software CPU clock instead.
Each thread's samples go into a 64 KB ring of its own, which the consumer reads as it drains; a sample is stamped with ``CLOCK_MONOTONIC``, the clock zones are on, so it lands in the right zone without the recording thread doing anything.
The kernel also writes there each time a thread leaves its core to wait and each time it comes back, which gives the time it was *blocked*, and, where ``kernel.perf_event_paranoid`` is 1 or lower, the call chain it left with.
A thread that is preempted could have gone on, so it is not blocked.

On macOS, which has no such interface, a sampler thread inside the process does what Apple's ``sample`` tool does: at ``sampling_rate`` it takes each thread that is running, suspends it, reads its registers, walks its frame pointers within its stack, and resumes it.
A thread blocked on a lock, on I/O or asleep is no sample, so, as on Linux, samples follow CPU time.
It is counted apart, by its zone and where it waits: it is stopped and read when it is first found blocked and every 100 ms after, and otherwise only looked at, which does not stop it.
``sampling_blocked=false`` passes blocked threads over.
The sampler runs at real-time priority: at any other, the scheduler can preempt it while it holds a thread suspended, which then stalls for milliseconds.
Each sample stops its thread for a few microseconds: on an Apple M4, 3 to 9 µs on average and under 15 µs for 99 in 100, which slowed busy threads by a few percent when they filled every core and by under 1% otherwise.
Its samples go into one ring the consumer reads as it drains.

What that means for the numbers:

* A zone's samples are *exclusive*, as its time is: a parent's own samples exclude its children's.
* Every thread is sampled, not only those that record zones, because time inside a BLAS library runs on pool threads that never open one.
  Threads are found as they record and by a scan of the process's threads every second (every 100 ms on macOS), so a thread that lives shorter than that and never records can be missed.
  A sample on a thread with no zone open is in ``(no zone)``.
* A zone with fewer than 200 samples has a share a longer run could move; ``waggle cpu`` marks it.
  The fix is a longer run, not a faster rate.
* Samples lost to a full ring are counted, and the status gives the count.

With the source on, each thread writes a zone's opening as it happens, so the consumer knows which zones are open when it reads a sample; a zone with nothing inside then costs two events rather than one, about 33 ns rather than 20 on a Xeon 6972P.
On Linux the sampling itself costs the program next to nothing: at 997 Hz it slowed a 4.6 ms busy loop by under 0.1%, within the run-to-run spread.
The consumer's own thread is not sampled.
``waggle cpu`` ranks zones by their share of the samples, each with its hottest source lines.
``--zone NAME --lines`` lists every line and function of one zone with samples, ``--zone NAME --asm`` the machine code of its hottest function with the samples on each instruction (``--line N`` picks the function holding line N and marks its instructions), and ``--zone NAME`` alone its samples by address.
The viewer's detail panel shows a zone's hot lines too, with its rates, efficiencies and findings: for a saved session, and for a live program, whose CPU data it asks for every few seconds while a zone is shown.

.. code-block:: console

    $ waggle cpu run.json --zone contract --lines
    contract: 1923 samples

    samples %   samples  line
         90.2      1735  src/Contract.cpp:212  pack_b
          9.7       187  src/Contract.cpp:240  pack_a

The session saves raw addresses and the program's loaded files; the names are found when you look, so recording pays nothing for them.
On Linux they come from ``llvm-symbolizer`` when it is on the path and ``addr2line`` otherwise.
On macOS a build leaves its line information in its object files, which the program's debug map names, not in the program: ``atos`` reads it there, and reads the system's libraries from the dyld shared cache, so it names every file but one with a dSYM beside it, which ``llvm-symbolizer`` reads when it is on the path.
Keep the object files, or make a dSYM with ``dsymutil``, for lines.
Build with line information (``-g``, or CMake's ``RelWithDebInfo``) for lines; without it, functions only.
A line inside inlined code is the innermost one, where the time went, and also names the function and line it was inlined into.
The functions after the lines are counted the other way, by the *outer* function that holds the code, so a function's time is one row however many heap or iterator helpers were inlined into it.
Under each are the calls inlined straight into it, up to three with at least 1% of the zone's samples, each by the file and line of the call: a lambda has only the compiler's name (``$_5``), and the line says which it is.
``--by inner`` counts the functions by the innermost inlined one instead, which shows what the helpers cost across all their callers.
A function that was not inlined has its own row, a library's included.
In JSON, ``outer_functions`` has the first grouping, with every inlined call, and ``hot_functions`` the second.
An instruction the compiler gave no line of its own (line 0, such as a register copy) takes the line of the next instruction that has one, in the same function, and ``--lines`` says how many samples were moved so.
It matters most for tight loops: a sample names the instruction about to run, which in a short loop is the loop's first nearly every time, and that is often such a copy; ``--asm`` shows the instruction as it is.
Each file is checked to be the one that ran, by its build id (its UUID on macOS), or by its size and time when it was linked without one: a rebuilt file is reported, not read, as its lines would be wrong.
Its functions keep their names all the same: the program saves the names of the functions it was sampled in with the session, so only their lines and machine code need the file that ran.
Code with no file, the kernel's vDSO (``clock_gettime``), is named by its module alone.

Time in code without line information, a BLAS library or the vDSO, says little by itself: "38% in ``mkl_blas_avx512_dgemm_kernel``".
So each sample also records its call chain, and a sample in such code is credited to its *caller line*: the innermost frame of the chain in code with line information, which is the line of yours that called into the library.
``waggle cpu`` lists caller lines after a zone's hot lines, each with the function it called.
Call chains come from frame pointers: build your code with ``-fno-omit-frame-pointer`` (the default on Fedora and Ubuntu), and the line that called a library is found however the library was built.
A library built without them can make the chain skip a frame inside it, so the function named as called may be one the library called in turn; the line that called is still yours.
``sampling_callchain=false`` keeps only where each sample was.

Each zone also has the time its threads were *blocked*: waiting for a lock or for I/O, or asleep.
``waggle cpu`` splits each zone's time into working and blocked, and below the zones lists those that waited, longest first, each with what it waited for and the line that did:

.. code-block:: text

    Blocked: waiting for a lock, for I/O, or asleep, apart from the samples above

            ms  working  blocked  zone
         541.6     0.2%    99.8%  waits_lock
                                  100.0%  lock  tests/unit/Sampling.cpp:394  wait_for_lock  in std::__1::mutex::lock

* The kinds are ``lock``, ``condition variable``, ``semaphore``, ``atomic``, ``sleep``, ``i/o``, ``events`` (``poll``, ``select``, ``kevent``), ``message``, ``process``, ``thread exit`` (a join), ``barrier``, ``idle worker`` and ``other``, told by the system's function the thread is in.
* Blocked time is in no count or share of the samples, which stay CPU time.
* A thread that spins while it waits is working, as far as the source can tell, and so is one that is ready to run but has no core.
* On Linux the time is exact, from when the thread left its core to when it got one again, so what a woken thread waits for a core counts as blocked.
  It is counted in whole periods of ``sampling_rate``, and what is left of one wait goes toward the thread's next.
* The line needs ``kernel.perf_event_paranoid`` at 1 or lower on Linux.
  At 2, ``waggle cpu`` gives the time and the kind of each wait and says what the lines need.
  The kind is then told by the system call alone: one serves for condition variables, joins and the locks of some libraries, shown as ``lock or condition variable``, and a wait that ends within about 10 ms can be ``not seen``, its time counted all the same.
* On Linux the line comes from frame pointers in the C library too, which Ubuntu 24.04 and Fedora build it with.
  Without them the chain can skip the function that waits and name the line that called it.
* On Linux a thread that waits more than about 25,000 times a second can fill its ring between two reads; what is lost is counted with the lost samples.
* On macOS a waking thread counts as running before it runs, so waits of a few milliseconds come out 12 to 14% short on an idle machine, those of 5 to 15 ms about 4%, and those of 20 ms or more within 1%.
  Single waits under a millisecond are mostly missed, though the total over many is right in proportion.
* Threads in no zone get one line with their total, as a pool's idle threads would otherwise lead every list.
* ``waggle diff`` compares ``blocked_ms``, the blocked time of one call, for zones that were blocked for 1% of their time or more in any run.

With the openmp source too, a region's zone also counts the samples of the other threads' shares of it (see openmp above).
The source reports ``unavailable`` on Windows, where the kernel or a container's seccomp profile refuses ``perf_event_open``, and on macOS where the sampler thread is refused real-time priority, saying what to change.

signposts
=========

Every zone also emitted as an ``os_signpost`` interval, so Apple's Instruments shows Waggle's zones beside its own CPU, GPU, Metal and memory tracks (macOS only).

Intervals go under the subsystem ``waggle``, one category per library, so each library has a lane of its own.
Record with Instruments' *Logging* template, or from the command line:

.. code-block:: console

    $ WAGGLE_SOURCES=signposts xcrun xctrace record --template Logging --launch -- ./myprogram

An interval's name must be fixed when the program is built, so every interval is named ``zone`` and carries the zone's name as its message.
Switched off, the source costs a zone one branch.
Instruments starts recording just after it launches a program; a zone already open then is not emitted, rather than emitted without its beginning.
On a CI machine, ``xctrace`` records only after ``sudo DevToolsSecurity -enable``, or it waits for an authorization nobody can give.

Planned
=======

Sources tied to vendor libraries (CUPTI and rocprofiler-sdk for GPU kernels, PAPI for more counters, PMPI for MPI) will be plugins, loaded by name when asked for, so the collector itself depends on none of them.
