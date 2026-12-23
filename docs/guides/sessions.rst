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

When both sessions were recorded with a CPU source (``sampling``, ``roofline`` or ``numa``), the text output adds a CPU section: each zone's time per call, share of the samples, FLOP rate and share of peak, bandwidth, byte efficiency, redundant FLOPs and gap to ideal, before and after.
Each change is set against the spread between the zone's own calls, three times the combined standard deviation of its per-call times in the two runs, as the GPU diff does, and one larger is marked ``*``.
A zone called fewer than twice in either run has no spread, so those changes are never marked.
A share of samples is set against the uncertainty of the sample counts instead, however many calls there were.
The spread is what varied inside each run, not from one run to the next: a run slowed as a whole, by heat or by another program, can still be marked, so repeat the runs before relying on a small change.
``--cpu`` gives that section alone, in any ``--format``.

Recording a live stream
=======================

``waggle --record stream.jsonl`` records everything the viewer receives; ``waggle --replay stream.jsonl`` plays it back at any speed.
A recording keeps the timeline and the order of events, which a session file, a summary at the end, does not.

:doc:`/reference/formats` describes the session file and the stream.
