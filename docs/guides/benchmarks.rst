..
    Copyright (c) The Einsums Developers. All rights reserved.
    Licensed under the MIT License. See LICENSE.txt in the project root for license information.

==========
Benchmarks
==========

A zone costs a few nanoseconds, so it cannot time work that takes a few itself, and one timing of anything is not a measurement.
``<Waggle/Bench.hpp>`` times short pieces of C++ properly and saves the results with the session.
It is a header of its own, which ``<Waggle/Waggle.hpp>`` does not include, and needs nothing but Waggle to build.

.. code-block:: cpp

    #include <Waggle/Bench.hpp>

    int main(int argc, char **argv) {
        waggle::bench::Bench bench(argc, argv);
        for (std::size_t const n : {64, 1024}) {
            std::vector<double> const x(n, 1.5), y(n, 2.0);
            bench.run(fmt::format("dot N={}", n), [&] { return dot(x, y); }, {.flops = 2.0 * n});
        }
    }

Each ``run`` prints a line: the time of one call, the fastest and slowest batch, any rates, and how many batches of how many calls were timed.

What it does
============

#. **Finds a batch size**: it doubles the calls until a batch takes a millisecond, which hides the clock's own resolution.
#. **Warms up** until two batches in a row agree to 5%.
#. **Times batches** until there are ten and they add up to 0.2 seconds; three are enough once they take a second.
#. **Reports the median batch**, divided by its calls. No batch is thrown away.

Each timed batch is a zone named after the benchmark, so the counters, ``roofline`` and ``sampling`` sources describe the timed work alone.
Finding the size and warming up happen in a zone called ``warm-up``.
On macOS the calling thread asks for the fast cores; on Linux, place it with ``taskset`` or OpenMP's variables.

Keeping the work
================

A compiler drops work whose result nobody uses, and moves work that never changes out of a loop.
What the body returns counts as used, and everything the body refers to counts as changed between calls.
For a value inside the body, ``waggle::bench::keep(value)`` does the same.

The calls follow each other at once, and a processor starts one before the last has finished where neither needs the other's result.
For very short work the time is therefore how often a call can be made, which can be less than how long one takes.

Two things remain yours to avoid:

- An input the compiler knows, such as ``double const a = 2.0``, is still folded into the code.
- The cost of the loop is not subtracted, so a body of a few nanoseconds or less should loop inside itself.

Rates and setup
===============

The last argument says what one call does and needs:

``flops``, ``bytes``, ``items``
    Per call, for rates in GFLOP/s, GB/s and items per second.
``setup``
    Run before every call and not timed, for work that uses up its input.
    A batch is then a single call, so it suits bodies of ten microseconds or more.

Options
=======

``Bench`` takes these out of ``argc`` and ``argv`` and leaves the rest for the program:

``--filter REGEX``
    Only the benchmarks whose name matches.
``--list``
    Print their names and run nothing.
``--min-time SECONDS``
    How long to time each, 0.2 by default.
``--on-battery``
    Go on when the machine is on battery power, where timings mislead.

Otherwise the program ends with exit code 1 when it finds itself on battery, which it checks before and after each benchmark.
What it timed before that stays in the session.
A program that does not pass its command line to ``Bench`` goes on with ``WAGGLE_BENCH_ON_BATTERY=1``.
A machine that does not say what powers it, as most desktops and servers do not, counts as plugged in.
Elsewhere ``waggle::on_battery()`` gives the answer.

``WAGGLE_BENCH_PLAN`` names a file that fixes the work, with a line ``warmup calls batches name`` for each benchmark.
Without it two runs time different numbers of calls, and the totals of their zones say nothing about speed.

Comparing two builds
====================

.. code-block:: console

    $ waggle bench ./old-build/bench_dot ./new-build/bench_dot

This runs the two in turns, makes every run do the same calls, and compares the time of one call; :doc:`sessions` describes it.
To compare with a commit from before the benchmark existed, build the benchmark's source against the old library.

With ``WAGGLE_SAVE`` set, a run's session holds the results under ``benchmarks`` (:doc:`/reference/formats`), and ``waggle diff --runs`` compares them.

A screen, not proof
===================

A benchmark runs one piece of code over and over, with warm caches and nothing beside it.
A change that is faster there can be slower where it is used, so confirm it in the real program, with ``waggle bench`` (:doc:`sessions`) on two builds of it.
