//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

#include "Sampling.hpp"

#include <Waggle/Config.hpp>

#include <Waggle/Clock.hpp>
#include <Waggle/Waggle.hpp>

#include <atomic>
#include <catch2/catch_test_macros.hpp>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <random>
#include <string>
#include <thread>
#include <vector>

#include "Process.hpp"
#include "Profiler.hpp"
#include "Sources.hpp"
#include "Symbols.hpp"

#if defined(__APPLE__) || defined(__linux__)
#    include <ctime>
#    include <mutex>
#    include <unistd.h>
#endif

using namespace waggle;

namespace {

/// A perf record as the kernel writes it: the header, then @p words.
auto record(uint32_t type, std::vector<uint64_t> const &words, uint16_t misc = 0) -> std::vector<unsigned char> {
    std::vector<unsigned char> bytes(8 + 8 * words.size());
    auto const                 size = static_cast<uint16_t>(bytes.size());
    std::memcpy(bytes.data(), &type, 4);
    std::memcpy(bytes.data() + 4, &misc, 2);
    std::memcpy(bytes.data() + 6, &size, 2);
    std::memcpy(bytes.data() + 8, words.data(), 8 * words.size());
    return bytes;
}

auto monotonic_ns(std::chrono::steady_clock::time_point at = std::chrono::steady_clock::now()) -> uint64_t {
    return static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::nanoseconds>(at.time_since_epoch()).count());
}

auto find_node(AggNode const &root, std::string const &name) -> AggNode const * {
    std::vector<AggNode const *> pending{&root};
    while (!pending.empty()) {
        auto const *node = pending.back();
        pending.pop_back();
        if (node->name == name) {
            return node;
        }
        for (auto const &child : node->children) {
            pending.push_back(child.second.get());
        }
    }
    return nullptr;
}

/// The samples credited to zone @p name on any thread.
auto samples_in(std::string const &name) -> SampleCounts {
    auto         lock = Profiler::instance().consumer()->lock_shared();
    SampleCounts total;
    for (auto const &[id, ts] : Profiler::instance().consumer()->thread_data()) {
        if (auto const *node = find_node(ts.root, name)) {
            total.total += node->samples.total;
            for (auto const &[address, count] : node->samples.by_address) {
                total.by_address[address] += count;
            }
        }
    }
    return total;
}

/// The looks that found a thread blocked in zone @p name, on any thread.
auto blocked_in(std::string const &name) -> WaitCounts {
    auto       lock = Profiler::instance().consumer()->lock_shared();
    WaitCounts total;
    for (auto const &[id, ts] : Profiler::instance().consumer()->thread_data()) {
        if (auto const *node = find_node(ts.root, name)) {
            total.merge(node->blocked);
        }
    }
    return total;
}

/// Of @p counts, the looks that found a thread waiting at @p address.
auto looks_at(WaitCounts const &counts, uint64_t address) -> uint64_t {
    uint64_t looks = 0;
    for (auto const &[place, count] : counts.by_place) {
        looks += place.at == address ? count : 0;
    }
    return looks;
}

auto unzoned_at(uint64_t address) -> uint64_t {
    auto        lock    = Profiler::instance().consumer()->lock_shared();
    auto const &unzoned = Profiler::instance().consumer()->unzoned_samples();
    auto const  it      = unzoned.by_address.find(address);
    return it == unzoned.by_address.end() ? 0 : it->second;
}

/// Ask for the sampling source, as the merge needs: every thread then writes a zone's Push as it
/// opens. On Linux the kernel samples too, so the tests below look for their own made-up addresses,
/// which no real instruction has, rather than at totals.
void ask_for_sampling() {
    SettingsUpdate update;
    update.sources = "sampling";
    configure(update);
}

void spin_for(std::chrono::microseconds length) {
    auto const until = std::chrono::steady_clock::now() + length;
    while (std::chrono::steady_clock::now() < until) {
    }
}

} // namespace

TEST_CASE("Sampling - a sample record gives its address, thread and time", "[sampling]") {
    // the event's id, ip, then pid and tid in one word, then time
    auto const       bytes = record(9, {77, 0x401234, (uint64_t{4321} << 32) | 1234, 5'000'000'000});
    sampling::Sample sample{};
    uint64_t         event = 0;
    uint64_t         lost  = 0;
    REQUIRE(sampling::parse_record(bytes.data(), bytes.size(), sample, event, lost) == sampling::Record::Sample);
    CHECK(event == 77);
    CHECK(sample.ip == 0x401234);
    CHECK(sample.tid == 4321);
    CHECK(sample.time_ns == 5'000'000'000);
    CHECK(lost == 0);
}

TEST_CASE("Sampling - a call chain gives the user frames, innermost first, without the kernel's markers", "[sampling]") {
    constexpr uint64_t kContextUser = ~uint64_t{512} + 1; // PERF_CONTEXT_USER, -512
    auto const         bytes =
        record(9, {77, 0x401234, (uint64_t{4321} << 32) | 1234, 5'000'000'000, 4, kContextUser, 0x401234, 0x402000, 0x403000});
    sampling::Sample sample{};
    uint64_t         event = 0;
    uint64_t         lost  = 0;
    REQUIRE(sampling::parse_record(bytes.data(), bytes.size(), sample, event, lost) == sampling::Record::Sample);
    REQUIRE(sample.chain_size == 3);
    CHECK(sample.chain[0] == 0x401234);
    CHECK(sample.chain[1] == 0x402000);
    CHECK(sample.chain[2] == 0x403000);
    // A count past the record's end is cut to what it holds.
    auto const short_chain = record(9, {77, 0x401234, 0, 1, 100, 0x401234});
    REQUIRE(sampling::parse_record(short_chain.data(), short_chain.size(), sample, event, lost) == sampling::Record::Sample);
    CHECK(sample.chain_size == 1);
}

TEST_CASE("Sampling - lost records add up, and other or short records are passed over", "[sampling]") {
    sampling::Sample sample{};
    uint64_t         event  = 0;
    uint64_t         lost   = 0;
    auto const       lost_a = record(2, {7, 12});
    auto const       lost_b = record(2, {7, 30});
    CHECK(sampling::parse_record(lost_a.data(), lost_a.size(), sample, event, lost) == sampling::Record::Lost);
    CHECK(sampling::parse_record(lost_b.data(), lost_b.size(), sample, event, lost) == sampling::Record::Lost);
    CHECK(lost == 42);

    auto const throttle = record(5, {1, 2, 3});
    CHECK(sampling::parse_record(throttle.data(), throttle.size(), sample, event, lost) == sampling::Record::Other);

    auto const shortened = record(9, {0x401234});
    CHECK(sampling::parse_record(shortened.data(), shortened.size(), sample, event, lost) == sampling::Record::Malformed);
    CHECK(sampling::parse_record(shortened.data(), 4, sample, event, lost) == sampling::Record::Malformed);
}

TEST_CASE("Sampling - a switch record says whether its thread waits, was preempted or is back", "[sampling]") {
    constexpr uint16_t kOut     = 1U << 13; // PERF_RECORD_MISC_SWITCH_OUT
    constexpr uint16_t kPreempt = 1U << 14; // PERF_RECORD_MISC_SWITCH_OUT_PREEMPT
    auto const         parsed   = [](uint16_t misc) {
        auto const       bytes = record(14, {(uint64_t{4321} << 32) | 1234, 5'000'000'000, 77}, misc);
        sampling::Sample sample{};
        uint64_t         event = 0;
        uint64_t         lost  = 0;
        auto const       kind  = sampling::parse_record(bytes.data(), bytes.size(), sample, event, lost);
        CHECK(sample.tid == 4321);
        CHECK(sample.time_ns == 5'000'000'000);
        return kind;
    };
    CHECK(parsed(kOut) == sampling::Record::Blocked);
    CHECK(parsed(kOut | kPreempt) == sampling::Record::Preempted);
    CHECK(parsed(0) == sampling::Record::Resumed);
}

TEST_CASE("Sampling - waits put together from context switches add up to the time they took", "[sampling]") {
    constexpr uint64_t    kPeriod = 1'000'000;
    sampling::SwitchWaits waits(kPeriod);
    sampling::Sample      sample{};
    CHECK_FALSE(waits.resumed(500, sample)); // back from a wait nobody saw begin

    // 2.5 periods, read once on the way: each part is stamped inside the wait, with its place.
    waits.place({.time_ns = 0, .ip = 0xa1, .tid = 7});
    waits.left(7, 10 * kPeriod);
    REQUIRE(waits.so_far(11 * kPeriod + kPeriod / 2, sample));
    CHECK(sample.blocked == 1);
    CHECK(sample.time_ns == 10 * kPeriod);
    REQUIRE(waits.resumed(12 * kPeriod + kPeriod / 2, sample));
    CHECK(sample.blocked == 1);
    CHECK(sample.ip == 0xa1);
    CHECK(sample.tid == 7);
    CHECK_FALSE(waits.waiting());

    // The half left over and a hundred waits of a tenth come to ten and a half. The place was the first wait's.
    uint64_t looks = 0;
    for (uint64_t i = 0; i < 100; ++i) {
        waits.left(7, (20 + i) * kPeriod);
        looks += waits.resumed((20 + i) * kPeriod + kPeriod / 10, sample) ? sample.blocked : 0;
        CHECK(sample.ip == 0);
    }
    CHECK(looks == 10);

    // A wait counted past its end, as its record came late, is made up for by the next.
    waits.left(7, 200 * kPeriod);
    waits.in_call(202, 0xb2);
    REQUIRE(waits.so_far(203 * kPeriod, sample));
    CHECK(sample.blocked == 3);
    CHECK(sample.ip == 0xb2);
    CHECK(sample.call == 202);
    CHECK_FALSE(waits.resumed(202 * kPeriod, sample));
    waits.left(7, 210 * kPeriod);
    REQUIRE(waits.resumed(213 * kPeriod, sample));
    CHECK(sample.blocked == 2);

    waits.left(7, 220 * kPeriod);
    waits.forget();
    CHECK_FALSE(waits.resumed(230 * kPeriod, sample));
}

TEST_CASE("Sampling - a sample's time becomes the ticks zones are stamped with", "[sampling]") {
    // Against a pair of reads taken a millisecond earlier, as the consumer takes one each pass: the
    // second pair's instant converts to its own tick count to within a few microseconds. Each pair
    // is as sure as the gap between its two reads, which a loaded machine stretches past one; what
    // matters is staying far inside the millisecond between samples.
    auto const &clock  = TickClock::instance();
    auto const  anchor = sampling::ClockPair::now();
    spin_for(std::chrono::milliseconds(1));
    auto const later = sampling::ClockPair::now();
    auto const back  = sampling::monotonic_to_ticks(later.ns, anchor);
    auto const error = back > later.ticks ? back - later.ticks : later.ticks - back;
    CHECK(static_cast<double>(error) * clock.ns_per_tick < 10'000.0);
}

TEST_CASE("Sampling - each sample goes to the zone open on its thread when it was taken", "[sampling]") {
    ask_for_sampling();
    auto      &prof   = Profiler::instance();
    auto const thread = static_cast<uint32_t>(kernel_thread_id());
    // A thread's first zone registers it, which takes the tree's lock: done before the lock is held.
    prof.push("sampled_registration", "test.cpp", 0, "test");
    prof.pop();
    prof.flush();

    // The shared lock keeps the consumer from reading these zones' events until the samples are
    // handed over, as a pass reads the sampler's rings before the event rings. Samples are stamped
    // between the events, 50 us clear of each, so no timing of the machine's can reorder them.
    std::vector<sampling::Sample> samples;
    auto const                    sample_now = [&](uint64_t ip) {
        spin_for(std::chrono::microseconds(50));
        samples.push_back({.time_ns = monotonic_ns(), .ip = ip, .tid = thread});
        spin_for(std::chrono::microseconds(50));
    };
    {
        auto lock = prof.consumer()->lock_shared();
        sample_now(0xb0);
        prof.push("sampled_outer", "test.cpp", 1, "test");
        sample_now(0xb1);
        prof.push("sampled_inner", "test.cpp", 2, "test");
        sample_now(0xb2);
        prof.pop();
        sample_now(0xb3);
        prof.pop();
        sample_now(0xb4);
        prof.consumer()->add_samples(samples);
    }
    prof.flush();

    auto const outer = samples_in("sampled_outer");
    auto const inner = samples_in("sampled_inner");
    CHECK(outer.by_address.count(0xb1) == 1);
    CHECK(outer.by_address.count(0xb2) == 0);
    CHECK(outer.by_address.count(0xb3) == 1);
    CHECK(inner.by_address.count(0xb2) == 1);
    CHECK(unzoned_at(0xb0) == 1);
    CHECK(unzoned_at(0xb4) == 1);
}

TEST_CASE("Sampling - a sample read before its zone's events have told where it belongs waits", "[sampling]") {
    ask_for_sampling();
    auto      &prof   = Profiler::instance();
    auto const thread = static_cast<uint32_t>(kernel_thread_id());

    // A sample taken after a pass began is read in that pass, before any event says what was open
    // when it was taken: it waits for the next. Here one is stamped 5 ms ahead, inside a zone that
    // is open then: whichever pass credits it, early or late, must give it to that zone.
    prof.push("sampled_late", "test.cpp", 3, "test");
    auto const due = std::chrono::steady_clock::now() + std::chrono::milliseconds(5);
    prof.consumer()->add_samples({{.time_ns = monotonic_ns(due), .ip = 0xc1, .tid = thread}});
    prof.flush();
    CHECK(unzoned_at(0xc1) == 0);
    std::this_thread::sleep_until(due + std::chrono::milliseconds(20));
    prof.pop();
    prof.flush();

    CHECK(samples_in("sampled_late").by_address.count(0xc1) == 1);
    CHECK(unzoned_at(0xc1) == 0);
}

TEST_CASE("Sampling - looks at a blocked thread are counted apart from samples", "[sampling]") {
    ask_for_sampling();
    auto      &prof   = Profiler::instance();
    auto const thread = static_cast<uint32_t>(kernel_thread_id());
    prof.push("blocked_registration", "test.cpp", 0, "test"); // registers the thread, which takes the tree's lock
    prof.pop();
    prof.flush();
    {
        // No pass may read the zone's close before the samples are handed over.
        auto lock = prof.consumer()->lock_shared();
        prof.push("blocked_zone", "test.cpp", 4, "test");
        spin_for(std::chrono::microseconds(50));
        prof.consumer()->add_samples({{.time_ns = monotonic_ns(), .ip = 0xe1, .tid = thread, .blocked = 40},
                                      {.time_ns = monotonic_ns(), .ip = 0xe2, .tid = thread},
                                      {.time_ns = monotonic_ns(), .ip = 0xe3, .tid = 0x7ffffff0, .blocked = 7}});
        spin_for(std::chrono::microseconds(50));
        prof.pop();
    }
    prof.flush();

    auto const blocked = blocked_in("blocked_zone");
    auto const running = samples_in("blocked_zone");
    CHECK(looks_at(blocked, 0xe1) == 40);
    CHECK(looks_at(blocked, 0xe2) == 0);
    CHECK(running.by_address.count(0xe1) == 0);
    CHECK(running.by_address.count(0xe2) == 1);
    CHECK(unzoned_at(0xe3) == 0);
    auto        lock    = prof.consumer()->lock_shared();
    auto const &unzoned = prof.consumer()->unzoned_blocked();
    CHECK(looks_at(unzoned, 0xe3) == 7);
}

TEST_CASE("Sampling - a sample on a thread that never records is in no zone", "[sampling]") {
    auto &prof = Profiler::instance();
    prof.consumer()->add_samples({{.time_ns = monotonic_ns(), .ip = 0xd1, .tid = 0x7ffffff0}});
    prof.flush();
    CHECK(unzoned_at(0xd1) == 1);
}

// Against the kernel: run with WAGGLE_SOURCES=sampling. Skipped, saying why, where perf_event
// cannot sample (macOS, a kernel.perf_event_paranoid above 2, a container's seccomp profile).
namespace {

/// Whether the environment says this machine must sample: WAGGLE_REQUIRE_COUNTERS, which CI's
/// Linux job sets once it lowers kernel.perf_event_paranoid, or WAGGLE_REQUIRE_PMU (the
/// WAGGLE_REQUIRE_PMU_TEST option), on a machine meant to have hardware counters. Linux only:
/// elsewhere there is nothing to sample with.
auto sampling_required() -> bool {
#if defined(__linux__)
    return std::getenv("WAGGLE_REQUIRE_COUNTERS") != nullptr ||
           std::getenv("WAGGLE_REQUIRE_PMU") != nullptr; // NOLINT(concurrency-mt-unsafe)
#else
    return false;
#endif
}

void require_sampling() {
    auto &prof   = Profiler::instance();
    auto  status = sampling::status();
    for (int i = 0; i < 200 && status.state == "waiting"; ++i) {
        prof.flush();
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
        status = sampling::status();
    }
    std::string const why = "sampling is " + status.state + ": " + status.detail;
    if (status.state != "active") {
        if (sampling_required()) {
            FAIL(why);
        }
        SKIP(why);
    }
    // A machine meant to have a PMU samples cycles, not the software clock it falls back to.
    if (std::getenv("WAGGLE_REQUIRE_PMU") != nullptr &&
        prof.consumer()->sampling_state().event != "cycles") { // NOLINT(concurrency-mt-unsafe)
        FAIL("WAGGLE_REQUIRE_PMU is set, but " + why);
    }
}

} // namespace

TEST_CASE("Sampling - zones alternating 3 to 1 get samples 3 to 1", "[source]") {
    require_sampling();
    auto &prof = Profiler::instance();
    // About a millisecond each round, but not exactly: a fixed period beats against the sampling
    // rate (1000 Hz against 997 Hz), and the samples then drift slowly through the round and
    // overweight whichever zone they linger in.
    std::mt19937                       random(12345);
    std::uniform_int_distribution<int> round_us(600, 1400);
    auto const                         end = std::chrono::steady_clock::now() + std::chrono::seconds(3);
    while (std::chrono::steady_clock::now() < end) {
        int const round = round_us(random);
        prof.push("alternating_a", "test.cpp", 10, "test");
        spin_for(std::chrono::microseconds(round * 3 / 4));
        prof.pop();
        prof.push("alternating_b", "test.cpp", 11, "test");
        spin_for(std::chrono::microseconds(round / 4));
        prof.pop();
    }
    prof.flush();

    auto const a = samples_in("alternating_a").total;
    auto const b = samples_in("alternating_b").total;
    INFO("a: " << a << ", b: " << b << ", " << sampling::status().detail);
    // Cycles are sampled only while the thread runs, which a loaded machine cuts short: the share is
    // the check, and a few hundred samples bound it well enough.
    REQUIRE(a + b >= 600);
    double const share = static_cast<double>(a) / static_cast<double>(a + b);
    CHECK(share > 0.70);
    CHECK(share < 0.80);
}

TEST_CASE("Sampling - a thread that records no zones is sampled, in no zone", "[source]") {
    require_sampling();
    auto &prof = Profiler::instance();
    prof.flush();
    uint64_t before = 0;
    {
        auto lock = prof.consumer()->lock_shared();
        before    = prof.consumer()->unzoned_samples().total;
    }
    // A pool thread, as a BLAS library's: never registered, found by the rescan within a second.
    std::thread pool([] { spin_for(std::chrono::milliseconds(2500)); });
    pool.join();
    prof.flush();
    uint64_t after = 0;
    {
        auto lock = prof.consumer()->lock_shared();
        after     = prof.consumer()->unzoned_samples().total;
    }
    INFO(sampling::status().detail);
    CHECK(after - before >= 300); // found within a second, it spins 1.5 s more at 997 Hz, if it gets the CPU
}

namespace {

std::atomic<uint64_t> g_sink{0};

} // namespace

#if defined(__APPLE__) || defined(__linux__)
namespace {

/// Milliseconds that @p counts stands for, each count being one period of the sampler.
auto looks_ms(auto const &counts) -> double {
    return static_cast<double>(counts.total) * 1000.0 / 997.0;
}

std::mutex g_lock;
int        g_pipe[2]; // NOLINT(modernize-avoid-c-arrays)

[[gnu::noinline]] void wait_for_lock() {
    g_lock.lock(); // WAGGLE_TEST_LOCK_WAIT
    g_sink += 1;
}
[[gnu::noinline]] void wait_asleep() {
    timespec const length{.tv_sec = 0, .tv_nsec = 20'000'000};
    nanosleep(&length, nullptr); // WAGGLE_TEST_SLEEP_WAIT
    g_sink += 1;
}
[[gnu::noinline]] void wait_for_pipe() {
    char byte = 0;
    g_sink += static_cast<uint64_t>(::read(g_pipe[0], &byte, 1)); // WAGGLE_TEST_PIPE_WAIT
}

/// Milliseconds spent in each kind of wait.
struct Waited {
    double lock{0.0};
    double sleep{0.0};
    double pipe{0.0};
};

/// Wait @p rounds times for each of a lock, a sleep and a pipe, in zones "waits_lock", "waits_sleep"
/// and "waits_pipe".
auto wait_in_turn(int rounds) -> Waited {
    auto &prof = Profiler::instance();
    REQUIRE(pipe(g_pipe) == 0);
    std::atomic<int> held{0};
    std::atomic<int> wanted{0};
    // Holds the lock for 50 ms after it is wanted, and feeds the pipe once the sleep is over.
    std::thread other([&] {
        for (int i = 1; i <= rounds; ++i) {
            g_lock.lock();
            held = i;
            while (wanted < i) {
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(50));
            g_lock.unlock();
            std::this_thread::sleep_for(std::chrono::milliseconds(50));
            char const byte = 0;
            (void)!::write(g_pipe[1], &byte, 1);
        }
    });
    Waited      waited;
    auto const  timed = [&](char const *zone, double &ms, void (*wait)()) {
        prof.push(zone, "test.cpp", 50, "test");
        auto const start = std::chrono::steady_clock::now();
        wait();
        ms += std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - start).count();
        prof.pop();
    };
    for (int i = 1; i <= rounds; ++i) {
        while (held < i) {
        }
        wanted = i;
        timed("waits_lock", waited.lock, wait_for_lock);
        g_lock.unlock();
        timed("waits_sleep", waited.sleep, wait_asleep);
        timed("waits_pipe", waited.pipe, wait_for_pipe);
    }
    other.join();
    prof.flush();
    close(g_pipe[0]);
    close(g_pipe[1]);
    return waited;
}

/// The share of @p counts whose line of this program, by the call chain, is in @p function.
auto share_from(WaitCounts const &counts, std::string const &function) -> double {
    uint64_t in = 0;
    for (auto const &[place, count] : counts.by_place) {
        in += function_at(reinterpret_cast<void const *>(place.caller)).ends_with(function) ? count : 0;
    }
    return counts.total == 0 ? 0.0 : static_cast<double>(in) / static_cast<double>(counts.total);
}

} // namespace

TEST_CASE("Sampling - time blocked goes to the zone and the line that waits", "[source]") {
    require_sampling();
    Waited const waited = wait_in_turn(20);

    auto const expect = [](char const *zone, double ms, char const *function) {
        auto const blocked = blocked_in(zone);
        auto const running = samples_in(zone);
        INFO(zone << " waited " << ms << " ms; blocked " << looks_ms(blocked) << " ms, running samples " << running.total << ", from "
                  << function << " " << share_from(blocked, function));
        // Once woken, a thread counts as running while it waits for a core, which a loaded machine
        // makes it do: the two together are the zone's time, and blocked all but a little of it.
        CHECK(looks_ms(blocked) + looks_ms(running) > 0.9 * ms);
        CHECK(looks_ms(blocked) < 1.1 * ms);
        CHECK(running.total * 5 < blocked.total);
        // Linux gives the call chains of blocked threads only where the kernel allows it, and says so.
        if (Profiler::instance().consumer()->sampling_state().blocked_note.empty()) {
            CHECK(share_from(blocked, function) > 0.95);
        }
    };
    expect("waits_lock", waited.lock, "wait_for_lock");
    expect("waits_sleep", waited.sleep, "wait_asleep");
    expect("waits_pipe", waited.pipe, "wait_for_pipe");
}

TEST_CASE("Sampling - a wait that has just ended stays out of the next zone", "[source]") {
    require_sampling();
    auto &prof = Profiler::instance();
    // Waits of no fixed length, each followed at once by a zone that only computes. The consumer
    // passes every few milliseconds, so many waits end, and their zones close, just before a pass.
    // Each loses up to half a millisecond at its end: the waking thread counts as running before it
    // runs, and the sampler itself wakes late on an idle machine.
    std::mt19937                       random(2027);
    std::uniform_int_distribution<int> wait_us(5000, 15000);
    double                             slept_ms = 0.0;
    auto const                         end      = std::chrono::steady_clock::now() + std::chrono::seconds(3);
    while (std::chrono::steady_clock::now() < end) {
        prof.push("short_wait", "test.cpp", 60, "test");
        auto const start = std::chrono::steady_clock::now();
        std::this_thread::sleep_for(std::chrono::microseconds(wait_us(random)));
        slept_ms += std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - start).count();
        prof.pop();
        prof.push("then_computes", "test.cpp", 61, "test");
        spin_for(std::chrono::microseconds(3000));
        prof.pop();
    }
    prof.flush();
    auto const waits    = looks_ms(blocked_in("short_wait"));
    auto const computes = looks_ms(blocked_in("then_computes"));
    INFO("slept " << slept_ms << " ms; blocked in short_wait " << waits << " ms (running samples " << samples_in("short_wait").total
                  << "), in then_computes " << computes << " ms");
    CHECK(waits + looks_ms(samples_in("short_wait")) > 0.9 * slept_ms);
    CHECK(waits > 0.8 * slept_ms);
    CHECK(waits < 1.1 * slept_ms);
    CHECK(computes < 0.02 * waits);
}

// Regression: macOS frees a thread's stack a moment before the thread is gone, and a sample taken in
// between read the freed stack, which ended the program.
TEST_CASE("Sampling - threads may end while they are sampled", "[source]") {
    require_sampling();
    uint64_t ended = 0;
    for (auto const stop = std::chrono::steady_clock::now() + std::chrono::seconds(4); std::chrono::steady_clock::now() < stop;) {
        std::vector<std::thread> threads;
        for (int i = 0; i < 64; ++i) {
            // Long enough for the sampler, which lists the threads every 100 ms, to know of them.
            threads.emplace_back([i] { std::this_thread::sleep_for(std::chrono::microseconds(110'000 + 150 * i)); });
        }
        for (auto &thread : threads) {
            thread.join();
            ++ended;
        }
    }
    CHECK(ended >= 64);
}

TEST_CASE("Sampling - a program that waits", "[.waits]") {
    require_sampling();
    wait_in_turn(10);
}

// Run with WAGGLE_SAMPLING_BLOCKED=false as well, in a process of its own: a setting holds for the
// whole process.
TEST_CASE("Sampling - blocked threads are passed over when sampling_blocked is off", "[.blocked_off]") {
    require_sampling();
    auto &prof = Profiler::instance();
    prof.push("half_asleep", "test.cpp", 70, "test");
    std::this_thread::sleep_for(std::chrono::milliseconds(300));
    spin_for(std::chrono::milliseconds(300));
    prof.pop();
    prof.flush();
    CHECK_FALSE(prof.consumer()->sampling_state().blocked);
    CHECK(blocked_in("half_asleep").total == 0);
    CHECK(samples_in("half_asleep").total >= 100);
}
#endif

// Run by tests/sampling_session.py with WAGGLE_SOURCES=sampling and WAGGLE_SAVE set: zones whose
// shares it knows, for `waggle cpu` to read back from the saved session.
TEST_CASE("Sampling - a program for the saved session", "[.program]") {
    auto                              &prof = Profiler::instance();
    std::mt19937                       random(54321);
    std::uniform_int_distribution<int> round_us(600, 1400);
    auto const                         end = std::chrono::steady_clock::now() + std::chrono::seconds(2);
    while (std::chrono::steady_clock::now() < end) {
        int const round = round_us(random);
        prof.push("saved_a", "test.cpp", 20, "test");
        spin_for(std::chrono::microseconds(round * 3 / 4));
        prof.pop();
        prof.push("saved_b", "test.cpp", 21, "test");
        spin_for(std::chrono::microseconds(round / 4));
        prof.pop();
    }
}

namespace {

// The loops' counts, read at run time. With constants, the compiler folds them into the loops,
// which then begin at the function's first instruction, inside the prologue the line table credits
// to the function's opening line; and a sample taken by suspending the thread (macOS) names the
// instruction about to run, in a tight loop always its first, so the loop's time would go there.
uint64_t volatile g_hot_count  = 9'000'000;
uint64_t volatile g_cool_count = 1'000'000;

// The two loops of the hot_line program, each on a line of its own, marked so the test finds the
// lines; noinline, so each is a function of its own in the machine code too.
[[gnu::noinline]] auto hot_loop(uint64_t n) -> uint64_t {
    uint64_t x = 1;
    // clang-format off
    for (uint64_t i = 0; i < n; ++i) { x = x * 6364136223846793005ULL + i; } // WAGGLE_TEST_HOT_LINE
    // clang-format on
    return x;
}

[[gnu::noinline]] auto cool_loop(uint64_t n) -> uint64_t {
    uint64_t x = 3;
    // clang-format off
    for (uint64_t i = 0; i < n; ++i) { x = x * 2862933555777941757ULL + i; } // WAGGLE_TEST_COOL_LINE
    // clang-format on
    return x;
}

} // namespace

// Run by tests/sampling_session.py: a zone whose work is nine parts one loop and one part another,
// for `waggle cpu --lines` to find the first loop's line with about 90% of the zone's samples. The
// clock is read once a round, not in the loops, so its time stays out of their lines. Rounds vary in
// length, as above: a fixed one of a few sampling periods has every sample fall in the same loop.
TEST_CASE("Sampling - a program with one hot line", "[.hot_line]") {
    auto                                   &prof = Profiler::instance();
    std::mt19937                            random(2468);
    std::uniform_int_distribution<uint64_t> vary(60, 140);
    auto const                              end = std::chrono::steady_clock::now() + std::chrono::seconds(2);
    while (std::chrono::steady_clock::now() < end) {
        prof.push("hot_line", "test.cpp", 30, "test");
        uint64_t const percent = vary(random);
        g_sink += hot_loop(g_hot_count / 100 * percent);
        g_sink += cool_loop(g_cool_count / 100 * percent);
        prof.pop();
    }
}

extern "C" auto waggle_test_library_work(uint64_t n) -> uint64_t; // tests/unit/SamplingLibrary.cpp

// Run by tests/sampling_session.py: a zone that calls a library without line information from two
// lines, with three times the work from the first, for `waggle cpu --lines` to credit the library's
// samples to the two lines about 3 to 1. Rounds vary in length here too.
TEST_CASE("Sampling - a program calling a library from two lines", "[.caller_lines]") {
    auto                                   &prof = Profiler::instance();
    std::mt19937                            random(2468);
    std::uniform_int_distribution<uint64_t> vary(60, 140);
    auto const                              end = std::chrono::steady_clock::now() + std::chrono::seconds(2);
    while (std::chrono::steady_clock::now() < end) {
        prof.push("caller_lines", "test.cpp", 40, "test");
        uint64_t const percent = vary(random);
        g_sink += waggle_test_library_work(30'000 * percent); // WAGGLE_TEST_CALLER_A
        g_sink += waggle_test_library_work(10'000 * percent); // WAGGLE_TEST_CALLER_B
        prof.pop();
    }
}
