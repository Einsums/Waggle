# ----------------------------------------------------------------------------------------------
# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.
# ----------------------------------------------------------------------------------------------

"""Print what each source can do on this runner, and why not where it cannot.

ctest prints nothing for a skipped test, and a runner's hardware is a draw: one virtual machine has
no counters, the next passes the FLOP events through and not the cache misses. So a roofline or
sampling test that skips says why here instead. Run with every source asked for in WAGGLE_SOURCES
and the built package on PYTHONPATH.
"""

from __future__ import annotations

import waggle

SOURCES = ("counters", "energy", "numa", "openmp", "roofline", "sampling", "signposts")


def main() -> None:
    # A thread that records opens its counters, which the counter sources' states wait on.
    with waggle.Zone("ci: sources"):
        sum(range(100_000))
    for name in SOURCES:
        state, detail = waggle.source_status(name) or ("absent", "not in this collector")
        print(f"{name:10} {state:12} {detail}")


if __name__ == "__main__":
    main()
