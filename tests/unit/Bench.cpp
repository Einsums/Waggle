//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

// Timing short pieces of code: how often each is called, and that the compiler leaves the work in.
// tests/bench_session.py checks the options, the plan and what a session holds.

#include <Waggle/Bench.hpp>

#include <chrono>
#include <cstdint>
#include <numeric>
#include <stdexcept>
#include <thread>
#include <vector>

#include <catch2/catch_all.hpp>

using waggle::bench::Bench;

namespace {

// These count calls, which a machine on battery does as well as any.
[[maybe_unused]] bool const on_mains = [] {
    waggle::bench::detail::read_power = []() -> std::optional<bool> { return false; };
    return true;
}();

/// A Bench told on its command line how long to time for.
struct Quick {
    char  name[8]      = "program";
    char  option[16]   = "--min-time=0.01";
    char *arguments[3] = {name, option, nullptr};
    int   count        = 2;
    Bench bench{count, arguments};
};

} // namespace

TEST_CASE("Short work is called in batches the clock can time", "[bench]") {
    Quick        quick;
    std::int64_t calls  = 0;
    auto const   result = quick.bench.run("count", [&] { ++calls; });
    REQUIRE(result);
    CHECK(quick.count == 1);
    CHECK(result->calls > 1000);
    CHECK(result->batches >= 3);
    CHECK(result->warmup >= 1);
    CHECK(result->min_ns <= result->ns);
    CHECK(result->ns <= result->max_ns);
    // A batch is long enough, with room for one that ran faster than those that sized it.
    CHECK(result->ns * static_cast<double>(result->calls) > 0.2e6);
    // Sizing doubles from one call, so it adds one less than the final size, and more when a batch
    // that seemed long enough was only disturbed.
    CHECK(calls >= (result->calls - 1) + (result->warmup + result->batches) * result->calls);
}

TEST_CASE("Long work is called once a batch and only a few times", "[bench]") {
    Quick        quick;
    std::int64_t calls  = 0;
    auto const   result = quick.bench.run("sleep", [&] {
        ++calls;
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
    });
    REQUIRE(result);
    CHECK(result->calls == 1);
    CHECK(result->warmup == 1);
    CHECK(result->batches == 3); // over five times the 0.01 s asked for
    CHECK(calls == 4);
    CHECK(result->ns >= 19e6);
}

// The times are made up: real ones agree, or fail to, by chance on a busy machine.
TEST_CASE("Warming up goes on until two batches agree", "[bench]") {
    std::vector<std::int64_t> calls;
    auto const                warm_up = [&](std::vector<double> const &seconds, double min_time) {
        calls.clear();
        return waggle::bench::detail::warm_up(
            [&](std::int64_t n) {
                calls.push_back(n);
                return seconds.at(calls.size() - 1);
            },
            false, min_time);
    };

    // Each twice as long as the one before, until the fifth is within 5% of the fourth.
    auto counts = warm_up({0.001, 0.002, 0.004, 0.008, 0.0083}, 1);
    CHECK(counts.warmup == 5);
    CHECK(counts.calls == 1);
    // Batches too short to time double the calls and do not count.
    counts = warm_up({0.0003, 0.0006, 0.0012, 0.0012}, 1);
    CHECK(counts.warmup == 2);
    CHECK(calls == std::vector<std::int64_t>{1, 2, 4, 4});
    // Times that never agree stop at the time asked for.
    counts = warm_up({0.1, 0.2, 0.4, 0.8}, 0.5);
    CHECK(counts.warmup == 3);
}

TEST_CASE("Work whose result nobody reads is still done", "[bench]") {
    Quick                     quick;
    std::vector<double> const x(20000, 1.5);
    auto const                sum = [&] { return std::accumulate(x.begin(), x.end(), 0.0); };
    // Without fused or reordered additions, 20000 of them take well over a microsecond anywhere.
    auto const          returned = quick.bench.run("returned", sum);
    auto const          inside   = quick.bench.run("kept inside", [&] {
        double const total = sum();
        waggle::bench::keep(total);
    });
    std::vector<double> y(20000);
    auto const          written = quick.bench.run("written", [&] {
        for (std::size_t i = 0; i < y.size(); ++i) {
            y[i] = x[i] * 3.0;
        }
    });
    REQUIRE((returned && inside && written));
    CHECK(returned->ns > 1000);
    CHECK(inside->ns > 1000);
    CHECK(written->ns > 200);
}

TEST_CASE("Setup runs before every call and is not timed", "[bench]") {
    Quick            quick;
    std::int64_t     setups = 0, calls = 0;
    std::vector<int> fresh;
    bool             always_fresh = true;
    auto const       result       = quick.bench.run("setup",
                                                    [&] {
                                            ++calls;
                                            always_fresh = always_fresh && fresh.size() == 1;
                                            fresh.clear();
                                                    },
                                                    {.setup = [&] {
                                            ++setups;
                                            fresh.assign(1, 0);
                                            std::this_thread::sleep_for(std::chrono::microseconds(50));
                                                    }});
    REQUIRE(result);
    CHECK(always_fresh);
    CHECK(setups == calls);
    CHECK(result->calls == 1);
    CHECK(result->ns < 40e3);
}

TEST_CASE("A benchmark needs a name of its own, on one line", "[bench]") {
    Quick quick;
    REQUIRE(quick.bench.run("once", [] {}));
    CHECK_THROWS_AS(quick.bench.run("once", [] {}), std::invalid_argument);
    CHECK_THROWS_AS(quick.bench.run("", [] {}), std::invalid_argument);
    CHECK_THROWS_AS(quick.bench.run("two\nlines", [] {}), std::invalid_argument);
}

TEST_CASE("Times read well at any size", "[bench]") {
    using waggle::bench::detail::time_text;
    CHECK(time_text(3.14159) == "3.14 ns");
    CHECK(time_text(3141.59) == "3.14 us");
    CHECK(time_text(3.14159e6) == "3.14 ms");
    CHECK(time_text(3.14159e9) == "3.14 s");
}
