//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

// What a run was measured under: readings a test makes up, folded into the session file's
// conditions, then the machine's own.

#include "Conditions.hpp"

#include <Waggle/Config.hpp>

#include <catch2/catch_test_macros.hpp>
#include <chrono>
#include <string>
#include <thread>

#ifndef _WIN32
#    include <csignal>
#    include <cstdlib>
#    include <sys/wait.h>
#    include <unistd.h>
#endif

using namespace waggle;

namespace {

auto const kStart = std::chrono::steady_clock::now();

auto at(double seconds) -> ConditionsReading {
    ConditionsReading reading;
    reading.at = kStart + std::chrono::milliseconds(static_cast<int64_t>(seconds * 1000));
    return reading;
}

auto has(std::string const &json, std::string_view part) -> bool {
    return json.find(part) != std::string::npos;
}

} // namespace

TEST_CASE("A run that left mains power and came back says so", "[conditions]") {
    RunConditions run;
    for (auto const &[t, battery] : {std::pair{0.0, false}, {5.0, false}, {10.0, true}, {15.0, true}, {20.0, false}}) {
        auto reading       = at(t);
        reading.on_battery = battery;
        run.add(reading);
    }
    // Both ends are on mains, so only the changes show it.
    INFO(run.json());
    CHECK(has(run.json(), R"("power":{"start":"ac","end":"ac","changes":[[10.0,"battery"],[20.0,"ac"]]})"));
    CHECK(has(run.json(), R"("duration_s":20.000)"));
}

TEST_CASE("A platform that cannot tell says unknown, not a guess", "[conditions]") {
    RunConditions run;
    CHECK(has(run.json(), R"("power":{"start":"unknown","end":"unknown","changes":[]})")); // before any reading
    run.add(at(0));
    run.add(at(10));
    INFO(run.json());
    CHECK(has(run.json(), R"("power":{"start":"unknown","end":"unknown","changes":[]})"));
    CHECK(has(run.json(), R"("low_power_mode":null)"));
    CHECK(has(run.json(), R"("thermal":{"start":"unknown","end":"unknown","worst":"unknown"})"));
    CHECK(has(run.json(), R"("other_cpu":null)"));
}

TEST_CASE("One reading that could not tell the power source is not a change of it", "[conditions]") {
    RunConditions run;
    auto          known = at(0);
    known.on_battery    = true;
    run.add(known);
    run.add(at(5));
    known.at = at(10).at;
    run.add(known);
    INFO(run.json());
    CHECK(has(run.json(), R"("power":{"start":"battery","end":"battery","changes":[]})"));
}

TEST_CASE("The worst thermal level is kept once the machine cools, and Low Power Mode once it is off", "[conditions]") {
    RunConditions run;
    for (auto const &[t, level] : {std::pair{0.0, 0}, {5.0, 2}, {10.0, 1}}) {
        auto reading           = at(t);
        reading.thermal        = level;
        reading.low_power_mode = level == 2;
        run.add(reading);
    }
    INFO(run.json());
    CHECK(has(run.json(), R"("thermal":{"start":"nominal","end":"moderate","worst":"heavy"})"));
    CHECK(has(run.json(), R"("low_power_mode":true)"));
}

TEST_CASE("Other programs' CPU use leaves out this one's, and survives the count's wrap", "[conditions]") {
    // 10 s: the machine used 50 core-seconds, this process 20 of them.
    RunConditions run;
    auto          first = at(0);
    first.machine_busy  = 0xFFFFFFFFU - 999U;
    first.own_busy_s    = 7.0;
    run.add(first);
    auto last         = at(10);
    last.machine_busy = 4000U;
    last.own_busy_s   = 27.0;
    run.add(last);
    REQUIRE(run.other_cpu());
    CHECK(*run.other_cpu() == 3.0);
    CHECK(has(run.json(), R"("other_cpu":3.00)"));

    // The system's ticks can lag this process's own time: never less than none.
    RunConditions quiet;
    first.machine_busy = 0;
    first.own_busy_s   = 0;
    quiet.add(first);
    last.machine_busy = 990;
    last.own_busy_s   = 10.0;
    quiet.add(last);
    CHECK(quiet.other_cpu() == 0.0);

    // Too short for 10 ms ticks to say anything.
    RunConditions brief;
    brief.add(first);
    last.at = at(0.1).at;
    brief.add(last);
    CHECK_FALSE(brief.other_cpu());
}

TEST_CASE("The machine's own state is one of the known ones", "[conditions]") {
    auto const reading = read_conditions();
    if (reading.thermal) {
        CHECK(*reading.thermal >= 0);
        CHECK(*reading.thermal <= 4);
    }
#ifdef __APPLE__
    CHECK(reading.on_battery);
    CHECK(reading.low_power_mode);
    CHECK(reading.machine_busy);
#endif
#ifndef _WIN32
    REQUIRE(reading.own_busy_s);
    CHECK(*reading.own_busy_s > 0);
#endif
}

#ifndef _WIN32
TEST_CASE("A thread-count variable is recorded, and nothing else of the environment", "[conditions]") {
    setenv("OMP_NUM_THREADS", "3", 1);
    setenv("WAGGLE_TEST_SECRET", "hunter2", 1);
    RunConditions run;
    CHECK(has(run.json(), R"("OMP_NUM_THREADS":"3")"));
    CHECK_FALSE(has(run.json(), "hunter2"));
    // Set by the program after it started: seen once asked for.
    setenv("OMP_NUM_THREADS", "4", 1);
    CHECK(has(run.json(), R"("OMP_NUM_THREADS":"3")"));
    run.read_environment();
    CHECK(has(run.json(), R"("OMP_NUM_THREADS":"4")"));
    unsetenv("OMP_NUM_THREADS");
    unsetenv("WAGGLE_TEST_SECRET");
}

// CoreFoundation ends a forked child that calls it, as Python's multiprocessing can fork one.
TEST_CASE("A forked child can take a reading", "[conditions]") {
    (void)read_conditions();
    pid_t const child = fork();
    REQUIRE(child >= 0);
    if (child == 0) {
        auto const reading = read_conditions();
        _exit(reading.own_busy_s && !reading.on_battery ? 0 : 1);
    }
    int status = 0;
    REQUIRE(waitpid(child, &status, 0) == child);
    CHECK(WIFEXITED(status));
    CHECK(WEXITSTATUS(status) == 0);
}
#endif

#ifdef __APPLE__
TEST_CASE("Another process keeping a core busy counts as one", "[conditions]") {
    RunConditions run;
    pid_t const   child = fork();
    REQUIRE(child >= 0);
    if (child == 0) {
        for (unsigned volatile i = 0;; i = i + 1) {
        }
    }
    run.add(read_conditions());
    std::this_thread::sleep_for(std::chrono::seconds(2));
    run.add(read_conditions());
    kill(child, SIGKILL);
    waitpid(child, nullptr, 0);
    REQUIRE(run.other_cpu());
    INFO(run.json());
    // Only from below: what else the machine is doing is not the test's to say.
    CHECK(*run.other_cpu() > 0.7);
    CHECK(*run.other_cpu() <= std::thread::hardware_concurrency());
}
#endif
