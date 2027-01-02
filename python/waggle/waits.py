# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.

"""What a blocked thread waits for, from the function it is stopped in.

On macOS a thread blocks in a system call, so the function its stack ends in is the system library's
stub for that call, and its name says what kind of wait it is. On Linux one call, futex, serves for
locks and most other waits, so there the name is that of the C library's function that waits
(``pthread_mutex_lock``), and the system call is the fallback where no function has a name.
``kind_of`` sorts the names into a few kinds a person looks for; one it does not know is ``other``,
with the function's own name beside it.
"""

from __future__ import annotations

#: Kinds of wait, each with the functions that make one.
_KINDS = {
    "lock": ("__psynch_mutexwait", "__psynch_rw_rdlock", "__psynch_rw_wrlock", "__psynch_rw_longrdlock", "__ulock_wait", "__ulock_wait2",
             "pthread_mutex_lock", "pthread_mutex_timedlock", "pthread_mutex_clocklock", "pthread_rwlock_rdlock", "pthread_rwlock_wrlock",
             "pthread_rwlock_timedrdlock", "pthread_rwlock_timedwrlock", "pthread_rwlock_clockrdlock", "pthread_rwlock_clockwrlock",
             "lll_lock_wait", "lll_lock_wait_private", "gthread_mutex_lock", "flock", "futex lock"),
    "condition variable": ("__psynch_cvwait", "pthread_cond_wait", "pthread_cond_timedwait", "pthread_cond_clockwait",
                           "gthread_cond_wait"),
    "lock or condition variable": ("futex",),
    "barrier": ("pthread_barrier_wait",),
    "semaphore": ("semaphore_wait_trap", "semaphore_timedwait_trap", "semaphore_wait_signal_trap", "semaphore_timedwait_signal_trap",
                  "sem_wait", "sem_timedwait", "sem_clockwait"),
    "sleep": ("__semwait_signal", "nanosleep", "clock_nanosleep", "mach_wait_until", "clock_sleep_trap", "usleep"),
    "i/o": ("read", "pread", "readv", "preadv", "write", "pwrite", "writev", "pwritev", "open", "openat", "close", "fsync", "fcntl",
            "ftruncate", "msync", "recvfrom", "recvmsg", "sendto", "sendmsg", "sendfile", "accept", "connect",
            "pread64", "pwrite64", "open64", "openat64", "fdatasync", "recv", "send", "accept4"),
    "events": ("poll", "ppoll", "select", "pselect", "kevent", "kevent64", "kevent_qos", "kevent_id", "sigwait", "sigsuspend",
               "pselect6", "epoll_wait", "epoll_pwait", "sigwaitinfo", "sigtimedwait", "rt_sigtimedwait", "rt_sigsuspend"),
    "message": ("mach_msg_trap", "mach_msg2_trap", "mach_msg_overwrite_trap"),
    "process": ("wait4", "waitid", "waitpid"),
    "thread exit": ("pthread_join", "pthread_timedjoin_np", "pthread_clockjoin_np"),
    "idle worker": ("__workq_kernreturn",),
}  # fmt: skip
#: Kinds that leave open what the wait is for.
UNSURE = ("lock or condition variable", "other")
_KIND_OF = {name: kind for kind, names in _KINDS.items() for name in names}


def _known(function: str) -> str:
    # macOS adds variants after "$", glibc a symbol's version after "@".
    name = function.split("$", 1)[0].split("@", 1)[0]
    name = name.removesuffix("_nocancel")
    return _KIND_OF.get(name) or _KIND_OF.get(name.lstrip("_").removeprefix("GI_").lstrip("_").removeprefix("libc_")) or ""


def kind_of(function: str, callee: str = "", call: str = "") -> str:
    """The kind of wait of a thread stopped in @p function, which the program reached by calling
    @p callee, in the system call @p call where the run read it. One system call serves for locks and
    for waiting until a thread ends; the function the program called tells them apart, and from
    waiting for an atomic to change."""
    known = _known(function) or _known(callee) or _known(call) or "other"
    unsure = known in UNSURE
    if known == "lock" or unsure:
        if "join" in callee.rsplit("::", 1)[-1] or function.endswith("::join"):
            return "thread exit"
        if "atomic_wait" in callee or "atomic_wait" in function:
            return "atomic"
    # Not where a lock is known: a condition variable's wait takes its mutex back at the end.
    if unsure and ("condition_variable" in callee or "condition_variable" in function):
        return "condition variable"
    return known
