//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

// What a run was measured under: readings a test makes up, folded into the session file's
// conditions, then the machine's own.

#include "Conditions.hpp"

#include <Waggle/Waggle.hpp>

#include <catch2/catch_test_macros.hpp>
#include <chrono>
#include <filesystem>
#include <fstream>
#include <optional>
#include <string>
#include <thread>

#ifdef _WIN32
#    ifndef NOMINMAX
#        define NOMINMAX
#    endif
#    include <windows.h>
#else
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

/// A directory of made-up files, as the kernel gives its own, gone with the object.
struct Files {
    std::filesystem::path root;

    explicit Files(char const *name) : root(std::filesystem::temp_directory_path() / name) { std::filesystem::remove_all(root); }
    ~Files() { std::filesystem::remove_all(root); }
    Files(Files const &)            = delete;
    Files &operator=(Files const &) = delete;

    void write(std::filesystem::path const &file, std::string_view text) const {
        std::filesystem::create_directories((root / file).parent_path());
        std::ofstream(root / file) << text << '\n';
    }
};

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

    // Nor more than the whole machine, when it is full and its ticks run ahead.
    RunConditions full;
    full.add(first);
    last.machine_busy = machine_cores() * 1000 + 2; // hundredths of a second, over 10 s
    last.own_busy_s   = 0.0;
    full.add(last);
    CHECK(full.other_cpu() == static_cast<double>(machine_cores()));

    // Too short for 10 ms ticks to say anything.
    RunConditions brief;
    brief.add(first);
    last.at = at(0.1).at;
    brief.add(last);
    CHECK_FALSE(brief.other_cpu());
}

TEST_CASE("Linux: the power source is the machine's, not a peripheral's", "[conditions]") {
    Files const supplies("waggle_conditions_power");
    auto const  battery = [&] { return linux_conditions::on_battery(supplies.root); };
    CHECK_FALSE(battery()); // no such directory

    // A mouse is no sign of what the machine runs on.
    supplies.write("hidpp_battery_0/type", "Battery");
    supplies.write("hidpp_battery_0/scope", "Device");
    supplies.write("hidpp_battery_0/status", "Discharging");
    CHECK_FALSE(battery());

    // A laptop, plugged in, then not. Plugged in decides it even as the battery drains.
    supplies.write("AC/type", "Mains");
    supplies.write("AC/online", "1");
    supplies.write("BAT0/type", "Battery");
    supplies.write("BAT0/status", "Discharging");
    CHECK(battery() == false);
    supplies.write("AC/online", "0");
    CHECK(battery() == true);
    supplies.write("BAT0/status", "Unknown");
    CHECK(battery() == true);

    // One port of several gives power.
    supplies.write("ucsi-source-psy-1/type", "USB");
    supplies.write("ucsi-source-psy-1/online", "1");
    CHECK(battery() == false);

    // Batteries alone: what they are doing says it, and one that does not know does not.
    Files const alone("waggle_conditions_battery");
    alone.write("BAT0/type", "Battery");
    for (auto const &[status, expected] : {std::pair{"Discharging", std::optional(true)},
                                           {"Full", std::optional(false)},
                                           {"Not charging", std::optional(false)},
                                           {"Unknown", std::optional<bool>{}}}) {
        INFO(status);
        alone.write("BAT0/status", status);
        CHECK(linux_conditions::on_battery(alone.root) == expected);
    }
}

TEST_CASE("Linux: throttle counts are summed over the processors, and none is not zero", "[conditions]") {
    Files const cpus("waggle_conditions_throttle");
    cpus.write("cpu0/online", "1");
    cpus.write("cpufreq/thermal_throttle/core_throttle_count", "1000"); // not a processor
    CHECK_FALSE(linux_conditions::throttles(cpus.root));
    cpus.write("cpu0/thermal_throttle/core_throttle_count", "0");
    CHECK(linux_conditions::throttles(cpus.root) == 0U);
    cpus.write("cpu0/thermal_throttle/package_throttle_count", "7");
    cpus.write("cpu11/thermal_throttle/core_throttle_count", "5");
    CHECK(linux_conditions::throttles(cpus.root) == 12U);
}

TEST_CASE("Linux: the machine's busy time leaves out idle time and waits", "[conditions]") {
    // user nice system idle iowait irq softirq steal guest guest_nice
    CHECK(linux_conditions::machine_busy("cpu  100 20 30 9000 800 4 5 6 50 10\ncpu0 1 1 1 1 1 1 1 1 1 1\n", 100) == 165U);
    CHECK(linux_conditions::machine_busy("cpu  1000 0 0 0 0 0 0 0 0 0", 1000) == 100U);
    // Past 2^32 it wraps, as the difference of two readings allows for.
    CHECK(linux_conditions::machine_busy("cpu  4294967300 0 0 0 0 0 0 0 0 0", 100) == 4U);
    CHECK_FALSE(linux_conditions::machine_busy("", 100));
    CHECK_FALSE(linux_conditions::machine_busy("cpu  1 2", 100));
}

TEST_CASE("A throttle count that rose is heat holding the machine back", "[conditions]") {
    auto const thermal = [](std::initializer_list<uint64_t> counts) {
        RunConditions run;
        double        t = 0;
        for (auto const count : counts) {
            auto reading      = at(t);
            reading.throttles = count;
            run.add(reading);
            t += 5;
        }
        return run.json();
    };
    // One reading says how often since the machine started, which is nothing of this run.
    CHECK(has(thermal({40}), R"("thermal":{"start":"unknown","end":"unknown","worst":"unknown"})"));
    CHECK(has(thermal({40, 40}), R"("thermal":{"start":"nominal","end":"nominal","worst":"nominal"})"));
    CHECK(has(thermal({40, 40, 43, 43}), R"("thermal":{"start":"nominal","end":"nominal","worst":"throttled"})"));
    // A processor taken offline takes its count with it.
    CHECK(has(thermal({40, 41, 12}), R"("thermal":{"start":"throttled","end":"throttled","worst":"throttled"})"));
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
#endif
#ifdef _WIN32
    CHECK(reading.low_power_mode);
#endif
    CHECK(reading.machine_busy);
    REQUIRE(reading.own_busy_s);
    CHECK(waggle::on_battery() == reading.on_battery);
}

TEST_CASE("Work this process does counts as its own", "[conditions]") {
    auto const before = read_conditions();
    REQUIRE(before.own_busy_s);
    // Until it shows, as Windows counts in clock interrupts, some 16 ms apart, and a process may
    // have none yet.
    auto const            deadline = std::chrono::steady_clock::now() + std::chrono::seconds(10);
    std::optional<double> own;
    do {
        for (unsigned volatile i = 0; i < 1'000'000; i = i + 1) {
        }
        own = read_conditions().own_busy_s;
        REQUIRE(own);
    } while (*own < *before.own_busy_s + 0.1 && std::chrono::steady_clock::now() < deadline);
    CHECK(*own >= *before.own_busy_s + 0.1);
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
#    ifdef __APPLE__
        _exit(reading.own_busy_s && !reading.on_battery ? 0 : 1);
#    else
        _exit(reading.own_busy_s ? 0 : 1);
#    endif
    }
    int status = 0;
    REQUIRE(waitpid(child, &status, 0) == child);
    CHECK(WIFEXITED(status));
    CHECK(WEXITSTATUS(status) == 0);
}
#endif

TEST_CASE("Another process keeping a core busy counts as one", "[conditions]") {
    RunConditions run;
#ifdef _WIN32
    STARTUPINFOA        startup{.cb = sizeof(STARTUPINFOA)};
    PROCESS_INFORMATION child{};
    char                command[] = "cmd.exe /d /c for /L %i in (0,0,1) do @rem"; // NOLINT: written to; never ends
    REQUIRE(CreateProcessA(nullptr, command, nullptr, nullptr, FALSE, CREATE_NO_WINDOW, nullptr, nullptr, &startup, &child) != 0);
#else
    pid_t const child = fork();
    REQUIRE(child >= 0);
    if (child == 0) {
        for (unsigned volatile i = 0;; i = i + 1) {
        }
    }
#endif
    run.add(read_conditions());
    std::this_thread::sleep_for(std::chrono::seconds(2));
    run.add(read_conditions());
#ifdef _WIN32
    TerminateProcess(child.hProcess, 0);
    CloseHandle(child.hThread);
    CloseHandle(child.hProcess);
#else
    kill(child, SIGKILL);
    waitpid(child, nullptr, 0);
#endif
    WARN(run.json()); // printed when it passes too: "unknown" is allowed, so CI's log shows what each platform gave
    REQUIRE(run.other_cpu());
    // Only from below: what else the machine is doing is not the test's to say.
    CHECK(*run.other_cpu() > 0.7);
    CHECK(*run.other_cpu() <= machine_cores());
}
