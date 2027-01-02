//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

#pragma once

#include <Waggle/Config.hpp>

#include <array>
#include <cstddef>
#include <cstdint>
#include <functional>
#include <memory>
#include <optional>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

WAGGLE_NAMESPACE_BEGIN

namespace sampling {

/// Frames of a call chain kept per sample.
inline constexpr std::size_t kMaxChain = 32;

/// For @ref Sample::call: no system call is known.
inline constexpr int32_t kNoCall = -1;
/// Likewise: a futex call as glibc makes it to wait for a mutex, which tells it from other waits.
inline constexpr int32_t kLockCall = -2;

/// The name of the system call numbered @p call ("futex"; "futex lock" for @ref kLockCall), or "syscall N" for one that seldom blocks.
auto call_name(int32_t call) -> std::string;

/// Where one thread was when it was sampled, and when.
struct Sample {
    uint64_t time_ns; ///< steady_clock's nanoseconds: CLOCK_MONOTONIC on Linux, CLOCK_UPTIME_RAW on macOS
    uint64_t ip;      ///< the user-space instruction address
    uint32_t tid;     ///< the kernel's id for the thread (on macOS its thread id cut to 32 bits, as thread_key() gives)
    /// The user-space call chain, from frame pointers, innermost first: the sample's own address,
    /// then each caller's return address. Empty when call chains are off.
    uint32_t                        chain_size{0};
    std::array<uint64_t, kMaxChain> chain{};
    /// 0 for a thread found running. For one found blocked, how many looks in a row found it so, each
    /// standing for one sampling period; @ref time_ns is within the wait, and the address and the
    /// chain say where it waits. The address is 0 where that is not known (Linux).
    uint32_t blocked{0};
    /// The system call a blocked thread is in, by its number, where that was read (Linux).
    int32_t call{kNoCall};
};

/// Where a sample in code without line information was called from: the innermost frame of its
/// chain in code with line information, and the frame just inside that call, both as addresses
/// within their instructions (a return address less one). Zeros when the sample's own code has
/// line information, or no frame of its chain does.
struct Caller {
    uint64_t caller{0};
    uint64_t callee{0};
};

/**
 * @brief Which loaded code has line information, by module, to credit a library's samples to the
 * line that called it.
 *
 * A module has line information when its file has a .debug_line section; each file is read once.
 * The process's modules are listed again when an address falls in none of them (a library loaded
 * since), at most once a second. Not thread-safe: the consumer drives it.
 */
class WAGGLE_EXPORT CodeIndex {
  public:
    /// The caller of @p sample, as @ref Caller says.
    auto caller_of(Sample const &sample) -> Caller;
    /// Whether @p address is in a module whose file has line information.
    auto has_lines(uint64_t address) -> bool;
    /// On Linux, an address in the innermost function with a name that the blocked thread of
    /// @p sample waits in, short of the program's own code. A distribution's C library keeps the
    /// names of the functions it exports only, and blocks in others: pthread_mutex_lock says what the
    /// wait is, where the function it calls has no name. None where no frame has one, and on other
    /// systems, where the thread's own address has.
    auto waits_in(Sample const &sample) -> std::optional<uint64_t>;

  private:
    struct Range {
        uint64_t start;
        uint64_t end;
        bool     lines;
    };
    std::vector<Range>                    _ranges; ///< by start
    std::unordered_map<std::string, bool> _lines_of_file;
    std::unordered_map<uint64_t, bool>    _named;        ///< whether an address's function has a name, as asked
    int64_t                               _listed_ns{0}; ///< when the modules were last listed
    void                                  list_modules();
};

/// What one perf ring record held.
enum class Record : std::uint8_t {
    Sample,    ///< a sample, written to the sample argument
    Blocked,   ///< the thread left its core to wait; its id and the time are in the sample argument
    Preempted, ///< the thread left its core, and could have gone on; likewise
    Resumed,   ///< the thread got a core again; likewise
    Lost,      ///< samples the kernel dropped on a full ring, added to the lost argument
    Other,     ///< a record the sampler does not use (throttling, and the like)
    Malformed, ///< too short for its type
};

/// Read one record from a ring the sampler opened (samples of IDENTIFIER, IP, TID and TIME, and
/// CALLCHAIN when call chains are on, which the record's length shows): @p bytes is the whole record,
/// its perf_event_header first, @p size its length. @p event is the id of the event a sample is from,
/// as two write to one ring. Exported for tests, which feed it fixture bytes.
WAGGLE_EXPORT auto parse_record(void const *bytes, std::size_t size, Sample &sample, uint64_t &event, uint64_t &lost) -> Record;

/// One thread's waits, put together from its context switches (Linux), as samples with
/// @ref Sample::blocked set. The time is exact, and counted in sampling periods: what is left of one
/// wait goes toward the next, so many short waits add up to what they took. Exported for tests.
class WAGGLE_EXPORT SwitchWaits {
  public:
    explicit SwitchWaits(uint64_t period_ns) : _period(static_cast<int64_t>(period_ns)) {}

    /// Where the thread is as it leaves its core, which the next @ref left is about.
    void place(Sample const &where);
    /// Thread @p tid left its core at @p time_ns to wait.
    void left(uint32_t tid, uint64_t time_ns);
    /// It got a core again. True with the periods not counted yet in @p sample, if there are any.
    auto resumed(uint64_t time_ns, Sample &sample) -> bool;
    /// It still waits at @p time_ns: as @ref resumed, and the wait goes on.
    auto so_far(uint64_t time_ns, Sample &sample) -> bool;
    /// What was known of it is not to be trusted: records were lost, or it was preempted or ended.
    void forget();

    [[nodiscard]] auto waiting() const -> bool { return _waiting; }
    /// Whether @ref in_call was told of the wait under way.
    [[nodiscard]] auto looked_at() const -> bool { return _looked_at; }
    /// The wait under way is in system call @p call, at address @p ip.
    void in_call(int32_t call, uint64_t ip);

  private:
    int64_t  _period;
    int64_t  _left_over{0}; ///< ns waited and not counted; below 0 where too many were
    uint64_t _counted_to{0};
    bool     _waiting{false};
    bool     _looked_at{false};
    bool     _placed{false};
    Sample   _next{}; ///< the place of the next wait, when _placed
    Sample   _wait{}; ///< the wait under way's place
};

/// The two clocks read together: a tick count and the CLOCK_MONOTONIC instant beside it.
struct ClockPair {
    uint64_t ticks;
    uint64_t ns;
    /// Both clocks now.
    WAGGLE_EXPORT static auto now() -> ClockPair;
};

/// The CLOCK_MONOTONIC instant @p ns as TickClock ticks, the clock zones are stamped with, counted
/// from @p anchor. The TSC's rate is measured, not known, so the error grows with the distance
/// from the anchor: one read within milliseconds of @p ns keeps a sample on the right side of a
/// zone's edge, where the process's anchor, seconds or hours away, would not.
WAGGLE_EXPORT auto monotonic_to_ticks(uint64_t ns, ClockPair const &anchor) -> uint64_t;

/// The machine, as a JSON object for the session file: its ``host``, its ``cpu`` model, and its
/// ``sockets`` and ``cpus``, which name its entry in the machine file `waggle calibrate` writes.
WAGGLE_EXPORT auto machine_json() -> std::string;

/// The process's loaded code, as a JSON array for the session file: each module's ``path``, its
/// GNU ``build_id`` (hexadecimal; empty if it has none, and then the file's ``size`` and
/// ``mtime_ns`` instead, 0 otherwise), its load ``base`` and the address
/// ``ranges`` of its executable segments, so a sample's address names a module and an offset that
/// addr2line resolves, and a rebuilt file is told from the one that ran. Empty where the platform
/// has no dl_iterate_phdr.
WAGGLE_EXPORT auto module_map_json() -> std::string;

/**
 * @brief The sampling source's sampler.
 *
 * Every thread is sampled, not only those that record zones, as time in a BLAS library runs on
 * pool threads that never open one.
 *
 * On Linux: one perf_event sampling event per thread. Threads are found in /proc/self/task when
 * sampling starts and at each @ref rescan. Each event has its own 64 KB ring, which the kernel
 * writes as it samples and @ref drain reads; the thread being sampled pays nothing. Each time a
 * thread leaves its core and comes back, the kernel writes that too, which gives the time it was
 * blocked; a second event, which needs kernel.perf_event_paranoid at 1 or lower, writes the call
 * chain it left with to the same ring. Of a thread still blocked at a @ref drain, the system call it
 * is in is read from /proc, which needs no permission.
 *
 * On macOS: a sampler thread at real-time priority, which at each period suspends every running
 * thread of the process in turn, reads its registers, walks its frame pointers within its stack and
 * resumes it, writing the sample to one ring that @ref drain reads. A sampled thread stops for a few
 * microseconds. Threads are listed with task_threads every 100 ms and at each @ref rescan. A thread
 * found blocked is stopped and read once, and while it stays blocked the looks at it are only
 * counted; what was counted since the last @ref drain makes one sample, with @ref Sample::blocked set.
 *
 * Not thread-safe: the consumer drives it under its tree lock.
 */
class WAGGLE_EXPORT Sampler {
  public:
    /// Receives each sample as the rings are read, oldest first per thread.
    using Sink = std::function<void(Sample const &)>;

    Sampler();
    ~Sampler();
    Sampler(Sampler const &)            = delete;
    Sampler &operator=(Sampler const &) = delete;

    /// Sample every thread of the process at @p rate_hz, with each sample's user-space call chain
    /// when @p callchain: on Linux hardware cycles where the machine has a PMU and the software CPU
    /// clock where it has none; on macOS each running thread by suspending it. With @p blocked, the
    /// time each thread is blocked too. False when no thread could be sampled; @ref why_not then
    /// says why.
    auto start(uint64_t rate_hz, bool callchain = true, bool blocked = true) -> bool;

    /// Read what the rings still hold into @p sink, then close every event.
    void stop(Sink const &sink);

    [[nodiscard]] auto running() const -> bool { return _running; }

    /// Never sample thread @p tid (the consumer's own), closing its event if one is open.
    void exclude(uint32_t tid);

    /// Open events for threads started since the last scan; read and close those of threads gone.
    void rescan(Sink const &sink);

    /// Read every ring into @p sink.
    void drain(Sink const &sink);

    /// The event sampled: "cycles", or "cpu-clock" on a machine without hardware counters, or
    /// "suspend" on macOS.
    [[nodiscard]] auto event() const -> std::string;
    [[nodiscard]] auto rate() const -> uint64_t { return _rate; }
    [[nodiscard]] auto callchain() const -> bool { return _callchain; }
    /// Whether blocked threads are sampled.
    [[nodiscard]] auto blocked() const -> bool { return _blocked; }
    /// Threads sampled now.
    [[nodiscard]] auto threads() const -> std::size_t;
    /// Threads whose event could not be opened, since start.
    [[nodiscard]] auto refused() const -> uint64_t;
    /// Samples dropped because a ring was full, since start.
    [[nodiscard]] auto lost() const -> uint64_t;
    /// What is missing from the blocked time, and what would give it; empty if nothing is.
    [[nodiscard]] auto blocked_note() const -> std::string const & { return _blocked_note; }
    /// Why the last event could not be opened; empty if every one could.
    [[nodiscard]] auto why_not() const -> std::string const & { return _why_not; }

  private:
    struct Ring;
    struct Thread; ///< the macOS sampler thread and the ring it writes

    /// Open thread @p tid's event; false, with @ref why_not set, if it cannot be.
    auto open_thread(uint32_t tid) -> bool;
    /// Open the event that gives the places where @p tid, whose ring is @p ring, blocks.
    void open_places(uint32_t tid, Ring &ring);
    void drain_ring(Ring &ring, Sink const &sink);

    bool                                                _running{false};
    bool                                                _hardware{true};
    bool                                                _callchain{true};
    bool                                                _blocked{false};
    bool                                                _places{true}; ///< call chains of blocked threads may be had
    uint64_t                                            _rate{0};
    std::unordered_map<uint32_t, std::unique_ptr<Ring>> _rings;
    std::unordered_set<uint32_t>                        _refused; ///< threads not to try again
    std::unordered_set<uint32_t>                        _excluded;
    uint64_t                                            _refused_count{0};
    uint64_t                                            _lost{0};
    std::string                                         _why_not;
    std::string                                         _blocked_note;
    std::vector<unsigned char>                          _record; ///< one record, copied out of a ring
    std::unique_ptr<Thread>                             _thread;
};

} // namespace sampling

WAGGLE_NAMESPACE_END
