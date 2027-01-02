//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

#pragma once

#include <Waggle/Config.hpp>

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <functional>
#include <limits>
#include <map>
#include <memory>
#include <mutex>
#include <shared_mutex>
#include <string>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include "Conditions.hpp"
#include "CounterBackend.hpp"
#include "Detail/InsertionOrderedMap.hpp"
#include "Event.hpp"
#include "RingBuffer.hpp"
#include "Sampling.hpp"
#include "Sites.hpp"
#include "StringTable.hpp"
#include "Trace.hpp"

WAGGLE_NAMESPACE_BEGIN

/// Event ring buffer capacity per thread (64K entries).
static constexpr size_t kRingBufferCapacity = 65536;

using EventRingBuffer = RingBuffer<Event, kRingBufferCapacity>;

/// Samples credited to one zone (or to none), counted by the instruction address each was taken at.
struct SampleCounts {
    uint64_t                               total{0};
    std::unordered_map<uint64_t, uint64_t> by_address;
    /// Samples in code without line information, by the line that called into it: (caller, callee)
    /// as sampling::Caller gives them.
    std::map<std::pair<uint64_t, uint64_t>, uint64_t> by_caller;

    void add(uint64_t ip, sampling::Caller const &caller = {}, uint64_t count = 1) {
        total += count;
        by_address[ip] += count;
        if (caller.caller != 0) {
            by_caller[{caller.caller, caller.callee}] += count;
        }
    }
    void clear() {
        total = 0;
        by_address.clear();
        by_caller.clear();
    }
    void merge(SampleCounts const &other) {
        total += other.total;
        for (auto const &[ip, count] : other.by_address) {
            by_address[ip] += count;
        }
        for (auto const &[call, count] : other.by_caller) {
            by_caller[call] += count;
        }
    }
};

/// Looks that found a zone's thread blocked (or a thread in none), counted by where it waited.
struct WaitCounts {
    /// Where a thread waits: the address it is stopped at, which says what for, and the line of the
    /// program that led there, as sampling::Caller gives it. Kept together, as a zone can wait for
    /// several things from several lines.
    struct Place {
        uint64_t at{0};
        uint64_t caller{0};
        uint64_t callee{0};
        int32_t  call{sampling::kNoCall}; ///< the system call, where the address does not name a function
        auto     operator<=>(Place const &) const = default;
    };
    uint64_t                  total{0};
    std::map<Place, uint64_t> by_place;

    void add(Place const &place, uint64_t count) {
        total += count;
        by_place[place] += count;
    }
    void clear() {
        total = 0;
        by_place.clear();
    }
    void merge(WaitCounts const &other) {
        for (auto const &[place, count] : other.by_place) {
            add(place, count);
        }
    }
};

// ---------------------- Aggregation node ----------------------
struct AggNode {
    std::string name;
    std::string file;
    int         line = 0;
    std::string function;
    uint32_t    domain = 0; ///< the library of the site that created the node (a DomainTable id)

    // counts and times (ns)
    uint64_t call_count = 0;
    ns       total_exclusive{0};

    /// Welford's running mean and sum of squared deviations, in nanoseconds. Double, not integer: an
    /// int64 sum of squares overflows once a zone's spread reaches seconds, and an integer mean
    /// truncates every update.
    double total_exclusive_mean{0.0};
    double total_exclusive_M2{0.0};

    // min/max for exclusive time
    ns exclusive_min{std::numeric_limits<int64_t>::max()};
    ns exclusive_max{0};

    // counters aggregate: name -> total/min/max
    std::map<std::string, uint64_t> counters_total;
    std::map<std::string, uint64_t> counters_min;
    std::map<std::string, uint64_t> counters_max;

    // Structured annotations (insertion-ordered so display matches source order)
    detail::InsertionOrderedMap<std::string, std::string> annotations;
    struct NumericAnnotation {
        double   total{0};
        double   min_val{std::numeric_limits<double>::max()};
        double   max_val{std::numeric_limits<double>::lowest()};
        uint64_t count{0};
    };
    detail::InsertionOrderedMap<std::string, NumericAnnotation> numeric_annotations;

    // Memory tracking
    uint64_t mem_alloc_count{0};
    uint64_t mem_free_count{0};
    int64_t  mem_alloc_bytes{0};
    int64_t  mem_free_bytes{0};
    int64_t  mem_current_bytes{0}; // alloc - free (net live bytes within zone)
    int64_t  mem_peak_bytes{0};    // high-water mark of mem_current_bytes

    /// Energy used while this zone was the innermost open one, in nanojoules, and of it on
    /// efficiency cores: the energy source's samples, each credited to the zone open when it was
    /// taken. Exclusive, as time is; a parent's inclusive energy is its own and its children's.
    uint64_t energy_nj{0};
    uint64_t e_core_energy_nj{0};

    /// The sampling source's samples taken while this zone was the innermost open one on its
    /// thread. Exclusive, as time is.
    SampleCounts samples;
    /// For an OpenMP region's zone ("omp parallel: f"): the samples of the other threads' shares
    /// of it, counted here too, so the zone that started the work sees where its workers' time
    /// went. Apart from @ref samples, which stay its own thread's.
    SampleCounts worker_samples;
    /// The sampling source's looks that found this zone's thread blocked (waiting for a lock or for
    /// I/O, asleep), each standing for one sampling period, by where it waited. Apart from
    /// @ref samples, which are CPU time.
    WaitCounts blocked;
    /// The same of an OpenMP region's other threads, as @ref worker_samples is of their samples.
    WaitCounts worker_blocked;

    // Per-call log2 histogram: 21 buckets from 1us to ~2s (bucket i = [2^i us, 2^(i+1) us))
    static constexpr int kHistogramBuckets = 21;
    uint64_t             histogram[kHistogramBuckets]{}; // NOLINT(modernize-avoid-c-arrays)

    /// Children keyed by interned name id, so aggregation never resolves or hashes a string.
    detail::InsertionOrderedMap<uint32_t, std::unique_ptr<AggNode>> children;

    /// Set only on a parent's "(other)" node: the ids of the names folded into it once the parent
    /// held Settings::max_distinct_children named children. Its size is the node's "distinct"
    /// annotation.
    std::unordered_set<uint32_t> folded_names;

    AggNode() = default;
    explicit AggNode(std::string n) : name(std::move(n)) {}

    /// Frees the subtree with a worklist: the implicit destructor recurses once per level, and a
    /// deep enough tree overflows the stack at exit.
    ~AggNode() {
        std::vector<std::unique_ptr<AggNode>> pending;
        // Moved out, not erased: the emptied map then frees nothing recursively.
        auto const detach = [&pending](AggNode &node) {
            for (auto &child : node.children) {
                if (child.second) {
                    pending.push_back(std::move(child.second));
                }
            }
        };

        detach(*this);
        while (!pending.empty()) {
            // Detached first, so the implicit destructor finds no children.
            std::unique_ptr<AggNode> const node = std::move(pending.back());
            pending.pop_back();
            detach(*node);
        }
    }

    AggNode(AggNode const &)            = delete;
    AggNode &operator=(AggNode const &) = delete;
    AggNode(AggNode &&)                 = delete;
    AggNode &operator=(AggNode &&)      = delete;

    /// Fold one exclusive duration into this node's statistics: count, total, mean and variance,
    /// min/max and the log2 histogram. Exported so tests can feed it durations directly.
    WAGGLE_EXPORT void record_exclusive(ns exclusive);
};

/// The time spent in @p node and everything below it: its exclusive time plus its descendants'.
/// Walks with an explicit stack, as recursion overflowed the stack under TSan on deep trees.
WAGGLE_EXPORT auto inclusive_time(AggNode const &node) -> ns;

// ---------------------- Timeline event for Gantt chart ----------------------
struct TimelineEvent {
    uint32_t    thread_id; ///< the host thread; 0 for device work
    std::string name;
    double      start_ms; // relative to program start
    double      end_ms;
    std::string track{}; ///< the device queue, for device work; empty for a host zone
};

/// Device work of one name on one track, summed.
struct DeviceWork {
    std::string track;
    std::string name;
    uint64_t    count{0};
    double      total_ms{0.0};
    double      min_ms{0.0};
    double      max_ms{0.0};
    /// The host zone that submitted most of it; empty when none was named or none was open.
    std::string submitter;
};

// ---------------------- Allocation history for the allocation track ----------------------
/// The process's live tracked bytes just after one allocation or free.
struct MemorySample {
    uint64_t seq;        ///< 1 for the first sample ever taken, counting on across the ring's wraps
    double   t_ms;       ///< relative to program start
    int64_t  live_bytes; ///< allocated less freed, every thread, every zone
};

/// An allocation not yet freed, as the allocation track lists it.
struct LiveAllocation {
    uint64_t    address;
    int64_t     bytes;
    double      t_ms;      ///< when it was made, relative to program start
    uint32_t    thread_id; ///< the thread that made it
    std::string zone;      ///< the innermost zone open as it was made; empty outside every zone
};

// ---------------------- Per-thread state reconstructed by consumer ----------------------
struct ThreadState {
    struct StackFrame {
        uint32_t  name_id; ///< the zone's name: the event's run-time name, else its site's
        uint32_t  site_id{0};
        ns        child_time{0};
        TimePoint start;
        uint64_t  counters[kNumCounterSlots]{}; // NOLINT(modernize-avoid-c-arrays)
        bool      has_counters{false};          ///< whether the push carried readings

        /// The node this frame accumulates into, resolved at push. Stays valid because nodes are
        /// never erased.
        AggNode *node{nullptr};
    };

    std::string             name;
    std::vector<StackFrame> stack;
    AggNode                 root;
};

// ---------------------- Thread registration info ----------------------
struct ThreadRegistration {
    uint32_t                         thread_id;
    std::shared_ptr<EventRingBuffer> ring_buffer;      ///< Shared so it outlives a transient producer thread.
    uint64_t                         kernel_thread{0}; ///< for reading the thread's energy; 0 where there is none
};

// ---------------------- Consumer thread ----------------------
class WAGGLE_EXPORT Consumer {
  public:
    Consumer(StringTable &strings, SiteTable const &sites);
    ~Consumer();

    // Non-copyable
    Consumer(Consumer const &)            = delete;
    Consumer &operator=(Consumer const &) = delete;

    /// Register a thread's ring buffer. Called once per thread on first push().
    void register_thread(uint32_t thread_id, std::shared_ptr<EventRingBuffer> rb, uint64_t kernel_thread = 0);

    /// Sample every recording thread's energy as the consumer drains, crediting each change to the
    /// zone open on its thread when it was read (the energy source). Safe while the consumer runs.
    void set_energy(bool on) { _energy_on.store(on, std::memory_order_relaxed); }
    /// Energy readings taken so far, for the energy source's status.
    [[nodiscard]] auto energy_reads() const -> uint64_t { return _energy_reads.load(std::memory_order_relaxed); }

    /// Sample every thread of the process at @p rate_hz, crediting each sample to the zone open on
    /// its thread when it was taken (the sampling source); off when @p on is false. With @p blocked,
    /// threads found blocked too, where the sampler can. Safe while the consumer runs: its next pass
    /// opens or closes the events.
    void set_sampling(bool on, uint64_t rate_hz, bool callchain = true, bool blocked = true);

    /// What the sampling source is doing, for its status. Safe from any thread.
    struct SamplingState {
        bool        wanted{false};
        bool        running{false};
        std::string event;
        uint64_t    rate_hz{0};
        bool        callchain{false};
        uint64_t    threads{0};
        uint64_t    refused{0};
        uint64_t    samples{0};
        bool        blocked{false};     ///< whether blocked threads are sampled
        uint64_t    blocked_samples{0}; ///< apart from @ref samples
        std::string blocked_note;       ///< what is missing from the blocked time, and what would give it
        uint64_t    lost{0};
        std::string why_not; ///< why sampling could not start, or why some thread could not be sampled
    };
    [[nodiscard]] auto sampling_state() const -> SamplingState;

    /// Hand the consumer samples as if the sampler had read them; its next pass takes them before it
    /// reads any event. For tests of the merge by time, which need samples at chosen times. Takes no
    /// tree lock, so a test can call it while holding the shared lock to keep events unread.
    void add_samples(std::vector<sampling::Sample> const &samples);

    /// Samples taken outside every zone: on a thread with none open, or one that never records.
    /// Caller must hold the shared lock.
    [[nodiscard]] auto unzoned_samples() const -> SampleCounts const & { return _unzoned; }
    /// As @ref unzoned_samples, of threads found blocked: an idle pool's, mostly.
    [[nodiscard]] auto unzoned_blocked() const -> WaitCounts const & { return _unzoned_blocked; }

    /// The session file's "cpu" extension: the machine, then what the sampling and numa sources
    /// found, each when it ran. Empty when neither ran, unless @p always (the roofline source
    /// needs the machine). With @p names, the sampled code's functions by name too, so that the file
    /// can be read once its program was rebuilt; they take tenths of a second in a large program.
    /// Caller must hold the shared lock.
    [[nodiscard]] auto cpu_json(bool always = false, bool names = false) const -> std::string;

    /// The numa source: where each large block's pages are, set against the nodes the program's
    /// threads run on, checked by @ref numa_pass at most every 500 ms while it is on. Blocks of
    /// @p min_bytes or more recorded with an address are checked, the largest 64. Safe while the
    /// consumer runs.
    void set_numa(bool on, int64_t min_bytes);
    /// Check placement now, as the session file does before it is written. Takes the tree lock:
    /// the caller must not hold it.
    void numa_pass();
    /// What the numa source has done, for its status. Safe from any thread.
    struct NumaState {
        bool     wanted{false};
        int      nodes{1};
        uint64_t passes{0};
        uint64_t blocks{0}; ///< checked in the last pass
    };
    [[nodiscard]] auto numa_state() const -> NumaState;

    /// Write every zone from now on to a Perfetto trace at @p path, after closing any trace being
    /// written; an empty path just closes it. The same path again changes nothing. Returns why the
    /// file could not be written, or empty. Safe while the consumer runs.
    auto set_trace(std::string const &path, DomainTable const &domains) -> std::string;

    /// Take a reading of the machine's state and of the thread-count variables now, as the session
    /// file does before it is written. The consumer takes one as it starts and then every
    /// kConditionsInterval. For the program's threads, not the consumer's (see RunConditions).
    void update_conditions();
    /// What the run has been measured under so far: the session file's ``conditions`` object. Safe
    /// from any thread.
    [[nodiscard]] auto                    conditions_json() const -> std::string;
    static constexpr std::chrono::seconds kConditionsInterval{5};

    /// Set a human-readable name for a thread.
    void set_thread_name(uint32_t thread_id, std::string name);

    /// Name @p thread_id @p name unless something already named it: an automatic name must not
    /// replace one a program gave the thread before its first zone.
    void name_thread_if_unnamed(uint32_t thread_id, std::string name);

    /// Get the human-readable name for a thread (empty string if not set).
    /// Caller must hold shared lock on tree.
    auto thread_name(uint32_t thread_id) const -> std::string {
        auto it = _thread_names.find(thread_id);
        return (it != _thread_names.end()) ? it->second : std::string{};
    }

    /// Stop the consumer thread and drain remaining events.
    void shutdown();

    /// Drain all ring buffers now, blocking until done. Call before reading the tree.
    void flush();

    /// Drain, then clear every statistic, annotation and timeline entry and drop every node not
    /// on some thread's stack of open zones. An open zone keeps its node and is timed from now.
    void reset();

    /// Access the aggregated tree (under shared lock for concurrent readers).
    auto lock_shared() -> std::shared_lock<std::shared_mutex> { return std::shared_lock<std::shared_mutex>(_tree_mutex); }

    /// Get thread data map (caller must hold shared lock).
    auto thread_data() const -> std::unordered_map<uint32_t, ThreadState> const & { return _threads; }

    /// Number of events dropped across all threads: the pushes each thread's ring refused, summed.
    auto dropped_count() const -> uint64_t;

    /// Zones abandoned because their closing events were dropped.
    auto unmatched_zone_count() const -> uint64_t { return _unmatched_zones.load(std::memory_order_relaxed); }

    /// Notify the consumer that new events are available (called by producer after push).
    void notify() { _wake_cv.notify_one(); }

    /// Distinct child names a node keeps before the rest fold into its "(other)" node; 0 for no
    /// limit. Safe while the consumer runs.
    void set_max_distinct_children(std::int64_t cap) { _max_distinct_children.store(cap, std::memory_order_relaxed); }

    /// Set a callback run after each drain cycle (the server's tick). Safe while the consumer runs.
    void set_tick_callback(std::function<void()> cb) {
        std::scoped_lock const lock(_tick_mutex);
        _tick_callback = std::move(cb);
    }

    /// The most recent zones for the Gantt chart, oldest first, with their names resolved, and the
    /// most recent device work after them. Caller must hold the shared lock.
    auto timeline_events() const -> std::vector<TimelineEvent>;

    /// Device work by track and name, track by track. Caller must hold the shared lock.
    auto device_work() const -> std::vector<DeviceWork>;
    /// Counts device spans recorded, so a server sends the summary only when it changed. Caller
    /// must hold the shared lock.
    auto device_seq() const -> uint64_t { return _device_seq; }

    /// Maximum number of timeline events to keep.
    static constexpr size_t kMaxTimelineEvents = 1000;

    /// The allocation track's samples after sequence number @p after, oldest first: every one the
    /// ring still holds if it has wrapped past @p after. Caller must hold the shared lock.
    auto memory_samples(uint64_t after = 0) const -> std::vector<MemorySample>;

    /// The @p count largest allocations still live, largest first. Caller must hold the shared lock.
    auto live_allocations(size_t count) const -> std::vector<LiveAllocation>;

    /// The process's live tracked bytes now. Caller must hold the shared lock.
    auto live_bytes() const -> int64_t { return _live_bytes; }
    /// The sequence number of the latest sample. Caller must hold the shared lock.
    auto memory_seq() const -> uint64_t { return _memory_seq; }
    /// Allocations on the curve that the live table never held: those recorded without an
    /// address, and those that came while it was full (it holds kMaxLiveAllocations). Caller
    /// must hold the shared lock.
    auto untracked_allocations() const -> uint64_t { return _untracked_allocations; }

    /// The samples the allocation track keeps, and the allocations its live table holds.
    static constexpr size_t kMaxMemorySamples   = 16384;
    static constexpr size_t kMaxLiveAllocations = 65536;

    /// Collect all annotations from the current zone and all ancestor zones for the given thread.
    /// Child annotations override parent annotations with the same key.
    /// Caller must hold shared lock.
    auto collect_zone_annotations(uint32_t thread_id) const -> detail::InsertionOrderedMap<std::string, std::string> {
        detail::InsertionOrderedMap<std::string, std::string> merged;
        auto                                                  it = _threads.find(thread_id);
        if (it == _threads.end())
            return merged;

        auto const &ts = it->second;
        if (ts.stack.empty())
            return merged;

        // Root to current node; the frames carry their nodes, so no tree lookups are needed.
        for (auto const &frame : ts.stack) {
            if (frame.node == nullptr) {
                break;
            }
            // Merge this node's annotations (child overrides parent)
            for (auto const &[key, val] : frame.node->annotations) {
                merged[key] = val;
            }
        }
        return merged;
    }

  private:
    void consumer_loop();
    /// Drain every ring into the tree; returns how many events it processed.
    size_t drain_all();
    void   process_event(uint32_t thread_id, Event const &evt);
    void   process_push(ThreadState &ts, Event const &evt, uint32_t thread_id);
    void   process_pop(ThreadState &ts, Event const &evt, uint32_t thread_id);
    void   process_annotate(ThreadState &ts, Event const &evt, uint32_t thread_id);
    void   process_mem(ThreadState &ts, Event const &evt, uint32_t thread_id);

    /// Close, unrecorded, the frames deeper than @p depth: their Pops were dropped and will never come.
    /// @p ticks is when that was found out, which the trace gives as their end.
    void unwind_stale_frames(ThreadState &ts, size_t depth, uint32_t thread_id, uint64_t ticks);

    StringTable     &_strings;
    SiteTable const &_sites;

    /// The trace being written, if any, under _tree_mutex.
    TraceWriter _trace{_strings, _sites};

    /// The id of "(other)", the node a parent's names fold into past its distinct-name cap.
    uint32_t _other_id;

    // Registered ring buffers (protected by reg_mutex_)
    mutable std::mutex              _reg_mutex;
    std::vector<ThreadRegistration> _registrations;

    // Aggregated tree (protected by tree_mutex_)
    std::shared_mutex                         _tree_mutex;
    std::unordered_map<uint32_t, ThreadState> _threads;
    std::unordered_map<uint32_t, std::string> _thread_names;

    // Consumer thread
    std::atomic<bool>       _running{false};
    std::thread             _thread;
    std::mutex              _wake_mutex;
    std::condition_variable _wake_cv;

    /// What the run is measured under. A mutex of its own: a reading asks the system, and must not
    /// hold up the tree.
    mutable std::mutex _conditions_mutex;
    RunConditions      _conditions;

    // Zones whose Pop was among the dropped events (see unwind_stale_frames).
    std::atomic<uint64_t> _unmatched_zones{0};

    /// The energy source. A thread's energy, read before its ring is drained, becomes a sample
    /// stamped with the time it was read; the sample is credited to the zone open at that time once
    /// the thread's events up to it are processed. Under _tree_mutex, except the switch and count.
    struct EnergySample {
        uint64_t ticks;
        uint64_t total_nj;
        uint64_t e_core_nj;
    };
    struct EnergyThread {
        uint64_t                 total_nj{0};
        uint64_t                 e_core_nj{0};
        bool                     read{false};
        std::deque<EnergySample> pending;
    };
    std::atomic<bool>                          _energy_on{false};
    std::atomic<uint64_t>                      _energy_reads{0};
    std::unordered_map<uint32_t, EnergyThread> _energy;

    static constexpr size_t kMaxPendingEnergySamples = 4096;
    void                    sample_energy(ThreadRegistration const &reg);
    /// Credit @p thread's samples taken before @p ticks to its innermost open zone.
    void credit_energy(uint32_t thread_id, ThreadState &ts, uint64_t ticks);

    /// The sampling source. Each pass reads the perf rings before the event rings, so a sample
    /// taken before the pass began waits only for its thread's events up to then: crediting it to
    /// the zone open at its time needs nothing later. Samples wait by kernel thread id; those taken
    /// after the pass began wait for the next. Under _tree_mutex, except the switches and the state.
    struct WaitingSample {
        uint64_t         ticks;
        uint64_t         ip;
        sampling::Caller caller;
        uint32_t         blocked; ///< as sampling::Sample::blocked
        int32_t          call;    ///< as sampling::Sample::call
    };
    sampling::Sampler                                       _sampler;
    std::atomic<bool>                                       _sampling_on{false};
    std::atomic<uint64_t>                                   _sampling_rate{997};
    std::atomic<bool>                                       _sampling_callchain{true};
    std::atomic<bool>                                       _sampling_blocked{true};
    sampling::CodeIndex                                     _code;                 ///< which code has line information
    std::atomic<bool>                                       _sampling_busy{false}; ///< running, or samples waiting
    std::atomic<uint64_t>                                   _sampling_settings{0}; ///< bumped as they change
    uint64_t                                                _sampling_tried{0};    ///< the settings last started with
    bool                                                    _sampling_ever{false};
    uint64_t                                                _samples_taken{0};
    uint64_t                                                _blocked_taken{0};
    std::chrono::steady_clock::time_point                   _last_rescan{};
    size_t                                                  _rescanned_registrations{0};
    uint64_t                                                _consumer_tid{0};
    std::unordered_map<uint64_t, std::deque<WaitingSample>> _waiting_samples;           ///< by kernel thread id
    std::unordered_map<uint64_t, uint32_t>                  _thread_of_kernel;          ///< kernel id -> thread id
    std::deque<WaitingSample>                              *_draining_samples{nullptr}; ///< the thread being drained's
    SampleCounts                                            _unzoned;
    WaitCounts                                              _unzoned_blocked;
    /// For crediting a worker's samples to its region's zone: each work site's region site (0 for
    /// none) and whether each site is a region's, asked of the openmp source once per site; and the
    /// node and thread each region site last opened on, kept past its close, as the threads' events
    /// are merged one thread at a time and a worker's may come after its launcher's close.
    std::unordered_map<uint32_t, uint32_t>                                  _region_site_of;
    std::unordered_map<uint32_t, bool>                                      _is_region_site;
    std::unordered_map<uint32_t, std::pair<ThreadState const *, AggNode *>> _launched;
    /// Workers' samples merged before their region was seen to open, by region site, for its node.
    struct Unlaunched {
        SampleCounts samples;
        WaitCounts   blocked;
    };
    std::unordered_map<uint32_t, Unlaunched> _unlaunched;
    /// Where a sample in the share zone @p frame on @p ts counts too, by whether it found its thread
    /// running or blocked.
    struct LauncherCounts {
        SampleCounts *samples{nullptr};
        WaitCounts   *blocked{nullptr};
    };
    /// The worker counts of the region's zone, opened on another thread, or of @ref _unlaunched until
    /// that is seen; nulls when @p frame is no share of another thread's region.
    auto launcher_counts(ThreadState const &ts, ThreadState::StackFrame const &frame) -> LauncherCounts;

    /// The numa source, under _tree_mutex except the switches and the pass mutex. A block keeps
    /// its placement each time it changes, and the CPU time the process's threads spent on each
    /// node while it was live; freed blocks are kept, up to kMaxKeptNumaBlocks. A thread that runs
    /// on another node than at the last pass, with the same zone still open, counts a migration.
    struct NumaPlacement {
        double                t_ms;
        std::vector<uint32_t> pages;
        uint32_t              untouched;
        uint32_t              sampled;
        double                huge_pct;
    };
    struct NumaBlock {
        uint64_t                   address{0};
        int64_t                    bytes{0};
        double                     t_ms{0.0};
        uint32_t                   thread_id{0};
        uint32_t                   name_id{0};
        bool                       freed{false};
        std::vector<double>        busy_s; ///< by node
        std::vector<NumaPlacement> placements;
    };
    struct NumaThread {
        uint64_t       busy_ticks{0};
        AggNode const *zone{nullptr};
        uint64_t       zone_calls{0};
        int            node{-1};
    };
    std::atomic<bool>                                    _numa_on{false};
    std::atomic<int64_t>                                 _numa_min_bytes{int64_t{16} << 20};
    std::mutex                                           _numa_pass_mutex; ///< one pass at a time
    std::map<uint64_t, NumaBlock>                        _numa_blocks;     ///< by address
    std::unordered_map<uint64_t, NumaThread>             _numa_threads;    ///< by kernel thread id
    std::vector<double>                                  _numa_busy_s;     ///< by node, the whole run
    std::map<std::pair<std::string, uint32_t>, uint64_t> _numa_migrations; ///< (zone, thread) -> times
    std::atomic<uint64_t>                                _numa_passes{0};
    std::atomic<uint64_t>                                _numa_blocks_checked{0};
    static constexpr size_t                              kMaxNumaBlocks     = 64;
    static constexpr size_t                              kMaxKeptNumaBlocks = 256;
    [[nodiscard]] auto                                   numa_json() const -> std::string;
    std::mutex                                           _added_mutex;
    std::vector<sampling::Sample>                        _added_samples;   ///< from add_samples, for the next pass
    sampling::ClockPair                                  _sample_anchor{}; ///< read as each pass reads samples
    static constexpr size_t                              kMaxWaitingSamples = 16384;
    mutable std::mutex                                   _sampling_state_mutex;
    SamplingState                                        _sampling_state;

    /// Hold @p sample until its thread's events say which zone was open when it was taken.
    void queue_sample(sampling::Sample const &sample);
    /// Start, stop, rescan and read the sampler as the settings and the threads ask: the first part
    /// of a pass.
    void run_sampler(size_t registrations);
    /// Credit samples waiting in @p waiting taken before @p ticks to @p ts's innermost open zone, or
    /// to no zone when @p ts is null or has none open.
    void credit_samples(std::deque<WaitingSample> &waiting, ThreadState *ts, uint64_t ticks);
    /// Credit one sample to the zone open on @p ts now, and to its region's launcher if it is a share.
    void credit_sample(WaitingSample const &sample, ThreadState *ts, bool launcher);
    /// Credit every sample taken before @p ticks: the last part of a pass.
    void credit_waiting_samples(uint64_t ticks);

    // Tick callback (the server's), installed after the consumer thread starts.
    std::mutex            _tick_mutex;
    std::function<void()> _tick_callback;

    std::atomic<std::int64_t> _max_distinct_children{256};

    /// The last kMaxTimelineEvents closed zones, for the Gantt chart: a ring written at
    /// _timeline_next, under _tree_mutex.
    struct TimelineRecord {
        uint32_t thread_id;
        uint32_t name_id;
        double   start_ms;
        double   end_ms;
    };
    std::vector<TimelineRecord> _timeline;
    size_t                      _timeline_next{0};

    /// Device work, under _tree_mutex: the last kMaxTimelineEvents spans for the Gantt chart, in a
    /// ring of their own so host zones cannot crowd them out; the summary by track and name; the
    /// innermost zone of each submission not yet matched to its span; and spans whose submission
    /// has not been read yet, which another thread's ring may still hold.
    struct DeviceRecord {
        uint32_t track;
        uint32_t name_id;
        double   start_ms;
        double   end_ms;
    };
    struct DeviceStats {
        uint64_t                               count{0};
        double                                 total_ms{0.0};
        double                                 min_ms{0.0};
        double                                 max_ms{0.0};
        std::unordered_map<uint32_t, uint64_t> submitters; ///< zone name id -> spans
    };
    struct PendingSpan {
        Event    event;
        uint32_t passes; ///< drain passes it has waited
    };
    std::vector<DeviceRecord>                            _device_timeline;
    size_t                                               _device_timeline_next{0};
    std::map<std::pair<uint32_t, uint32_t>, DeviceStats> _device_stats; ///< by (track, name id)
    std::unordered_map<uint64_t, uint32_t>               _submissions;  ///< token -> zone name id
    std::vector<PendingSpan>                             _pending_spans;
    uint64_t                                             _device_seq{0};
    static constexpr size_t                              kMaxPendingSubmissions = 65536;

    void process_device_span(Event const &evt, uint32_t submitter);
    /// Match waiting spans to submissions read since; one that has waited a whole pass lost its
    /// submission (a full ring dropped it) and is recorded without.
    void resolve_device_spans();

    /// The allocation track, under _tree_mutex: a ring of the last kMaxMemorySamples samples written
    /// at _memory_next, the running total, and the allocations not yet freed, by address.
    struct LiveRecord {
        int64_t  bytes;
        double   t_ms;
        uint32_t thread_id;
        uint32_t name_id;
    };
    std::vector<MemorySample>                _memory;
    size_t                                   _memory_next{0};
    uint64_t                                 _memory_seq{0};
    int64_t                                  _live_bytes{0};
    uint64_t                                 _untracked_allocations{0};
    std::unordered_map<uint64_t, LiveRecord> _live;

    /// When the last reset happened, in raw ticks; 0 before any. A zone open across a reset whose
    /// Push was still waiting on its thread arrives afterwards with its real start, and is timed
    /// from the reset, as a zone the reset found open is. Under _tree_mutex.
    uint64_t _reset_ticks{0};

    /// The counter backend's slot names, read once, and whether it is active at all.
    bool                                      _counters_checked{false};
    std::array<std::string, kNumCounterSlots> _counter_names;
    std::array<uint32_t, kNumCounterSlots>    _counter_name_ids{}; ///< the same, interned, for the trace
    TimePoint                                 _program_start{std::chrono::steady_clock::now()};
};

WAGGLE_NAMESPACE_END
