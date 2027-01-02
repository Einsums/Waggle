..
    Copyright (c) The Einsums Developers. All rights reserved.
    Licensed under the MIT License. See LICENSE.txt in the project root for license information.

========
Settings
========

Every setting by name (as ``waggle_config_set``, ``waggle.configure`` and ``waggle.setting`` take it), its environment variable, and its default.
:doc:`/guides/configuration` explains how they combine.

.. list-table::
    :header-rows: 1
    :widths: 22 30 14 34

    * - Name
      - Environment
      - Default
      - Meaning
    * - ``record``
      - ``WAGGLE_DISABLE`` (inverted)
      - ``true``
      - Record zones and annotations at all.
    * - ``report``
      - ``WAGGLE_REPORT``
      - ``true``
      - Write the text report when the program ends, if it opened a zone.
    * - ``report_file``
      - ``WAGGLE_REPORT_FILE``
      - ``profile.txt``
      - Where the report goes.
    * - ``report_append``
      - ``WAGGLE_REPORT_APPEND``
      - ``false``
      - Append the report to the file rather than replace it.
    * - ``report_detailed``
      - ``WAGGLE_REPORT_DETAILED``
      - ``false``
      - Add each zone's minimum, maximum, mean and counters to the report.
    * - ``save``
      - ``WAGGLE_SAVE``
      - empty
      - Write the session to this file when the program ends, appending to the sessions already in it.
    * - ``server``
      - ``WAGGLE_SERVER``
      - ``false``
      - Serve the session to viewers while the program runs.
    * - ``port``
      - ``WAGGLE_PORT``
      - ``19216``
      - The server's port.
    * - ``wait_for_viewer``
      - ``WAGGLE_WAIT_FOR_VIEWER``
      - ``false``
      - Hold the program until a viewer connects.
    * - ``max_distinct_children``
      - ``WAGGLE_MAX_DISTINCT_CHILDREN``
      - ``256``
      - Distinct zone names one parent keeps before the rest fold into ``(other)``; 0 for no limit.
    * - ``disabled_domains``
      - ``WAGGLE_DISABLE_DOMAINS``
      - empty
      - Libraries whose zones are not recorded, comma-separated.
    * - ``sources``
      - ``WAGGLE_SOURCES``
      - empty
      - Optional instruments to turn on, comma-separated: ``counters``, ``energy``, ``numa``, ``openmp``, ``roofline``, ``sampling``, ``signposts``.
    * - ``trace``
      - ``WAGGLE_TRACE``
      - empty
      - Write every zone to a Perfetto trace at this path (``{pid}`` becomes the process id); see :doc:`/guides/traces`.
    * - ``sampling_rate``
      - ``WAGGLE_SAMPLING_RATE``
      - ``997``
      - Samples per second per thread, for the ``sampling`` source; at most ``kernel.perf_event_max_sample_rate`` on Linux and 10000 on macOS.
    * - ``roofline_precision``
      - ``WAGGLE_ROOFLINE_PRECISION``
      - ``fp64``
      - Which FLOPs the ``roofline`` source counts: ``fp64`` or ``fp32``.
    * - ``numa_min_bytes``
      - ``WAGGLE_NUMA_MIN_BYTES``
      - ``16777216``
      - Smallest block, in bytes, whose NUMA placement the ``numa`` source checks.
    * - ``sampling_callchain``
      - ``WAGGLE_SAMPLING_CALLCHAIN``
      - ``true``
      - Record each sample's call chain, so time in code without line information is credited to the line that called it; ``false`` keeps only where each sample was.
    * - ``sampling_blocked``
      - ``WAGGLE_SAMPLING_BLOCKED``
      - ``true``
      - Count the time each thread is blocked too, apart from its samples, for the ``sampling`` source on macOS; ``false`` passes blocked threads over.

Booleans accept ``1``, ``true``, ``on``, ``yes`` and ``0``, ``false``, ``off``, ``no``.

Not settings
============

``WAGGLE_MACHINE_FILE`` names the machine file ``waggle calibrate`` writes and ``waggle cpu`` reads (default ``~/.cache/waggle/machine.json``), and ``WAGGLE_CALIBRATE`` the ``waggle-calibrate`` program when it is not beside the ``waggle`` package or on the path; the collector reads neither.

``WAGGLE_BENCH_PLAN`` names a file that fixes how much work a program's benchmarks do, and ``WAGGLE_BENCH_ON_BATTERY=1`` lets them run on battery power (:doc:`/guides/benchmarks`).

``WAGGLE_DISABLE`` and ``WAGGLE_DETAIL`` are also *preprocessor* macros: defined before ``<Waggle/Waggle.hpp>``, the first compiles a translation unit's zones out and the second compiles its ``WAGGLE_ZONE_DETAIL`` zones in.
