..
    Copyright (c) The Einsums Developers. All rights reserved.
    Licensed under the MIT License. See LICENSE.txt in the project root for license information.

=====================
Reports and sessions
=====================

Waggle writes two things when a program ends: a text report, and, when asked, a session file the viewer and the command line read back.
Both are written when the last library calls ``finalize``, or at exit for a program that never does.

The text report
===============

On by default, to ``profile.txt``, when the program opened at least one zone.

``WAGGLE_REPORT=0``
    No report.
``WAGGLE_REPORT_FILE=run.txt``
    Where it goes.
``WAGGLE_REPORT_APPEND=1``
    Append to the file rather than replace it, keeping every run.
``WAGGLE_REPORT_DETAILED=1``
    Add each zone's minimum, maximum and mean, its counters, and its energy.

The report starts with anything that limited what was recorded (a collector copy switched off, a source that records nothing), then gives each thread's call tree, and ends with what the profiler itself cost.
``waggle::print_report()`` prints it at any time; ``waggle::export_json(path)`` writes the aggregated tree as JSON.

Session files
=============

``WAGGLE_SAVE=run.json`` writes the session: the program and the libraries that used Waggle, every thread's tree, the allocation track, device work, and what libraries added (Einsums' compute graphs).
It also records, unasked, what the run was measured under: whether the machine was on battery at any point, was throttled for heat or was saving power, how many cores other programs kept busy, the run's length, the machine's cores and the thread-count variables that were set.
What a platform does not tell is recorded as unknown; :doc:`/reference/formats` says what each one does.
Saving to a file that already holds sessions appends, so repeated runs collect in one file for comparison.
The viewer also saves the session it shows (``S``, or ``ctrl+s`` for several).

Open one in the viewer with ``waggle --load run.json``, or use the command line:

``waggle report``
-----------------

.. waggle-cli:: report

.. code-block:: console

    $ waggle report run.json                    # the hotspots
    $ waggle report run.json --tree --thread main
    $ waggle report run.json --format csv > zones.csv

The text output starts with the session's name and one line on what the run was measured under: power, heat, how busy other programs kept the machine, its length and the thread-count variables that were set.

``waggle diff``
---------------

.. waggle-cli:: diff

``--fail-above PCT`` turns a comparison into a check: it exits 1 when any zone's exclusive time grew by more than ``PCT`` percent, ignoring zones under ``--min-ms``, so a CI job that saves a session per commit fails when something slows down.

Before the table, ``waggle diff`` says why the two runs may not be comparable, if it finds a reason:

.. code-block:: text

    A: decane (2026-12-22T10:02:11)  AC, 0.4 other cores busy, 48 s
    B: decane (2026-12-22T10:09:40)  AC, then battery after 21 s, 3.1 other cores busy, 63 s

    These runs may not be comparable:
      B went to battery power during the run, after 21 s
      B shared the machine: other programs kept 3.1 cores busy (A: 0.4)

It warns when:

- either run was on battery, changed power source, or was in low power mode;
- one run rose above the nominal heat level and the other did not;
- other programs kept more than one core busy during either run;
- the runs differ in machine, number of cores, build type, thread-count variables, or a library's settings (:doc:`plugins` says how a library records them).

What a session does not know is never a warning; a session without conditions, from an older Waggle, gets a line saying so.
Different commits are shown, not warned about, as comparing them is the usual purpose.
The comparison is printed all the same.
``--strict`` makes it exit 1 when there is any warning, for CI.
With ``--format csv`` or ``json`` the warnings go to standard error, so the output stays readable by a program.

Several runs of each side
~~~~~~~~~~~~~~~~~~~~~~~~~

One run of each program cannot tell a change from the difference between two runs of the same program.
`waggle bench`_ runs both programs several times and compares the runs.
To save them yourself, take turns and use one file per side:

.. code-block:: bash

    for i in 1 2 3 4 5; do
      WAGGLE_SAVE=old.json ./old-build/program
      WAGGLE_SAVE=new.json ./new-build/program
    done
    waggle diff old.json new.json --runs

Saving appends, so start from files that do not exist yet; ``waggle diff`` warns when one side's runs are of different commits.
Each zone's time in a run is its exclusive time over all threads, 0 in a run without it, and the table gives the median, smallest and largest over the runs of each side:

.. code-block:: text

    A: old.json, 5 runs
    B: new.json, 5 runs, interleaved with A's

    42 zone(s) of at least 1 ms compared; chance alone would mark up to about 0.33 of them.

    change   A median ms (min-max)  B median ms (min-max)  zone
    -56.0%*    418.2 (411.0-429.3)    184.1 (181.3-190.2)  packed_gemm
     +3.3%     61.20 (58.10-66.40)    63.20 (59.00-67.30)  sort

A change is marked ``*`` when every run of one side beats every run of the other, the medians differ by 1% or more, and the zone's median is at least ``--min-ms`` on one side.
Runs of the same program separate like that by luck too, the less often the more runs there are: in 10% of zones with three runs of each, 0.8% with five and 0.06% with seven.
The line above the table says how many zones that makes for the runs given.
A single disturbed run can hide a real change, as one overlap is enough to withhold the mark; more runs, or running again, settles it.
With only one run on a side nothing is marked.

If one side's runs all came before the other's, ``waggle diff`` says so, as a machine that warmed up in between looks like a slower program.
That does not fail ``--strict``, since a saved baseline is always older.
``--fail-above PCT`` with ``--runs`` fails only for a zone that is marked and whose median grew by more than ``PCT`` percent; it needs two or more runs on each side.

When every run was recorded with a CPU source, the CPU section described next follows the same rule: each figure has one value per run, then a median, a range and a mark, with its own line on what chance alone would mark.

.. code-block:: text

    CPU, zone by zone: 4 figure(s) of zones of at least 1 ms compared; chance alone would mark up to about 0.032 of them.

     change    A median (min-max)   B median (min-max)  metric           zone
     -56.0%*   4.182 (4.11-4.293)  1.841 (1.813-1.902)  time_ms          packed_gemm
    +127.2%*  52.61 (51.25-53.53)  119.5 (115.7-121.3)  gflops           packed_gemm
      +3.3%      6.12 (5.81-6.64)      6.32 (5.9-6.73)  time_ms          sort
      -3.2%    0.98 (0.904-1.033)  0.949 (0.892-1.017)  gflops           sort

``--min-ms`` is held against the zone's own time for its time per call and share of the samples, and against its time with its children for the rest, as the counters behind those include the children.
A figure that some runs lack is shown with how many have it, and never marked.
If only some runs have CPU data, ``waggle diff`` says which do not and leaves the section out.

When two sessions are compared and both were recorded with a CPU source (``sampling``, ``roofline`` or ``numa``), the text output adds a CPU section: each zone's time per call, its blocked time per call (``blocked_ms``) where it waited, share of the samples, FLOP rate and share of peak, bandwidth, byte efficiency, redundant FLOPs and gap to ideal, before and after.
Each change is set against the spread between the zone's own calls, three times the combined standard deviation of its per-call times in the two runs, as the GPU diff does, and one larger is marked ``*``.
A zone called fewer than twice in either run has no spread, so those changes are never marked.
A share of samples is set against the uncertainty of the sample counts instead, however many calls there were.
The spread is what varied inside each run, not from one run to the next: a run slowed as a whole, by heat or by another program, can still be marked, so compare several runs with ``--runs`` before relying on a small change.
``--cpu`` gives the CPU section alone, in any ``--format``, with ``--runs`` or without.

Benchmarks
~~~~~~~~~~

When the runs hold results of ``<Waggle/Bench.hpp>`` (:doc:`benchmarks`), ``--runs`` compares the time of one call of each, before the zones:

.. code-block:: text

    Time of one call: 2 benchmark(s) compared; chance alone would mark up to about 0.0012 of them.

     change  A median ns (min-max)  B median ns (min-max)  benchmark
     -8.1%*    105.2 (104.8-106.0)    96.70 (96.10-97.90)  dot N=256
     +0.4%     402.1 (398.8-409.5)    403.7 (399.0-411.2)  dot N=1024

The rule for a mark is the same, without ``--min-ms``.
``--fail-above`` then checks the benchmarks and not the zones, and ``--format csv`` and ``json`` give the benchmarks alone.
Left to itself a benchmark chooses how many calls to make, and more calls take longer whatever the speed.
So where the runs did not make the same calls the zones are left out; `waggle bench`_ sees to it that they do.

Functions
~~~~~~~~~

``--functions`` compares the CPU time of each function in two sessions recorded with the ``sampling`` source, over the whole program or, with ``--zone NAME``, in one zone without its children:

.. code-block:: text

    $ waggle diff old.json new.json --functions --zone gemm

    CPU time by function in gemm: 2 function(s) of at least 1 ms compared.

     change    A ms   B ms  function
    -75.0%*   400.0  100.0  ns::pack<double>
     +0.2%     4000   4010  ns::kernel

    * a change larger than three times the uncertainty of the sample counts

A function's time is its samples, each worth the time between two; code inlined into a function is counted as that function's.
Times are compared rather than shares, as one function's share changes whenever another's time does.
Code without a name, such as most of a vendor's BLAS, is counted by its file, in brackets.
The names are the ones each program saved with its samples, so the comparison works after a rebuild in the same place; a session from an older Waggle has none, and needs the files that ran.

For two sessions a change is marked when it is more than chance would move the sample counts, which says nothing of how much the program varies from run to run.
With ``--runs`` a function follows the rule for zones instead: every run of one side beats every run of the other.
``--fail-above`` checks the zones' times, here as elsewhere.

``waggle bench``
----------------

.. waggle-cli:: bench

Is this build faster than that one?

.. code-block:: console

    $ waggle bench "./old-build/program --size 100" "./new-build/program --size 100"

It runs the two in turns, each time in a new process, and prints what ``waggle diff --runs`` would.
Each is a command in quotes, run without a shell, so two variants of one program are two commands with different arguments.
Any program that uses Waggle will do, and nothing in it has to change.

- The first run of each is a warm-up and does not count: it loads the program from disk, and shows a command that does not work before the rounds start.
- The order swaps from round to round (A B, B A, A B), so a machine that slowly warms up costs both sides nearly the same.
- It stops when the machine is on battery power, where timings mislead, and compares the rounds completed before that; ``--on-battery`` goes on regardless.
- It stops when a program fails or saves no session, and shows the end of its output.
- Ctrl-C ends it early and compares the rounds completed so far.

The exit code is 1 when it stopped early or a check such as ``--fail-above`` failed, and 130 after Ctrl-C.
Settings in the environment, such as ``WAGGLE_SOURCES``, reach both programs.
``--functions`` turns the ``sampling`` source on by itself, and no text report is written unless ``WAGGLE_REPORT`` is set.

It never builds anything, and it cannot see which libraries a program loads: two builds that both find the same installed library compare it with itself.
Where the libraries record their commits, the lines above the table say which differ.

Programs written with ``<Waggle/Bench.hpp>`` (:doc:`benchmarks`) are compared by the time of one call, before their zones.
Every run makes the calls that A chose in its warm-up, so the totals of zones and functions can be compared too.

Other programs have to do the same amount of work on both sides.
Zones are compared by their total time in the run, so a program that chooses its own number of repetitions looks slower whenever it chose more.

Recording a live stream
=======================

``waggle --record stream.jsonl`` records everything the viewer receives; ``waggle --replay stream.jsonl`` plays it back at any speed.
A recording keeps the timeline and the order of events, which a session file, a summary at the end, does not.

:doc:`/reference/formats` describes the session file and the stream.
