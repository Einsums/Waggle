# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.

"""What a blocked thread waits for, from the function it is stopped in.

A thread blocks in a system call, so the function its stack ends in is the system library's stub
for that call, and its name says what kind of wait it is. ``kind_of`` sorts those names into a few
kinds a person looks for; one it does not know is ``other``, with the function's own name beside it.
"""

from __future__ import annotations

#: Kinds of wait, each with the functions that make one.
_KINDS = {
    "lock": ("__psynch_mutexwait", "__psynch_rw_rdlock", "__psynch_rw_wrlock", "__psynch_rw_longrdlock", "__ulock_wait", "__ulock_wait2"),
    "condition variable": ("__psynch_cvwait",),
    "semaphore": ("semaphore_wait_trap", "semaphore_timedwait_trap", "semaphore_wait_signal_trap", "semaphore_timedwait_signal_trap",
                  "sem_wait"),
    "sleep": ("__semwait_signal", "nanosleep", "clock_nanosleep", "mach_wait_until", "clock_sleep_trap"),
    "i/o": ("read", "pread", "readv", "preadv", "write", "pwrite", "writev", "pwritev", "open", "openat", "close", "fsync", "fcntl",
            "ftruncate", "msync", "recvfrom", "recvmsg", "sendto", "sendmsg", "sendfile", "accept", "connect"),
    "events": ("poll", "ppoll", "select", "pselect", "kevent", "kevent64", "kevent_qos", "kevent_id", "sigwait", "sigsuspend"),
    "message": ("mach_msg_trap", "mach_msg2_trap", "mach_msg_overwrite_trap"),
    "process": ("wait4", "waitid"),
    "idle worker": ("__workq_kernreturn",),
}  # fmt: skip
_KIND_OF = {name: kind for kind, names in _KINDS.items() for name in names}


def kind_of(function: str, callee: str = "") -> str:
    """The kind of wait of a thread stopped in @p function, which the program reached by calling
    @p callee. One system call serves for locks and for waiting until a thread ends; the function
    the program called tells them apart, and from waiting for an atomic to change."""
    name = function.split("$", 1)[0]
    name = name.removesuffix("_nocancel")
    known = _KIND_OF.get(name) or _KIND_OF.get(name.lstrip("_")) or "other"
    if known == "lock" and "join" in callee.rsplit("::", 1)[-1]:
        return "thread exit"
    if known == "lock" and "atomic_wait" in callee:
        return "atomic"
    return known
