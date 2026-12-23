//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

#include "Conditions.hpp"

#include <fmt/format.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <cctype>
#include <cstdlib>
#include <fstream>
#include <sstream>
#include <string_view>
#include <system_error>
#include <thread>

#include "Detail/JsonEscape.hpp"

#ifdef _WIN32
#    ifndef WIN32_LEAN_AND_MEAN
#        define WIN32_LEAN_AND_MEAN
#    endif
#    ifndef NOMINMAX
#        define NOMINMAX
#    endif
#    include <windows.h>
#else
#    include <sys/resource.h>
#    include <unistd.h>
#endif

#ifdef __APPLE__
#    include <CoreFoundation/CoreFoundation.h>
#    include <IOKit/ps/IOPSKeys.h>
#    include <IOKit/ps/IOPowerSources.h>
#    include <libkern/OSThermalNotification.h>
#    include <mach/mach.h>
#    include <notify.h>
#    include <objc/message.h>
#    include <objc/runtime.h>
#    include <sys/sysctl.h>
#endif

#ifdef __APPLE__
/// Foundation's NSProcessInfo class object.
extern "C" char g_process_info_class __asm__("_OBJC_CLASS_$_NSProcessInfo");
#endif

WAGGLE_NAMESPACE_BEGIN

namespace {

#ifdef __APPLE__

/// The process that loaded the collector. Another id is a forked child's.
pid_t const g_loaded_by = getpid();

auto read_on_battery() -> std::optional<bool> {
    CFTypeRef const sources = IOPSCopyPowerSourcesInfo();
    if (sources == nullptr) {
        return std::nullopt;
    }
    std::optional<bool> battery;
    // Not ours to release: it follows the "get" rule.
    if (CFStringRef const type = IOPSGetProvidingPowerSourceType(sources); type != nullptr) {
        // A UPS is a battery with the mains gone, but the machine runs no slower on it.
        battery = CFStringCompare(type, CFSTR(kIOPMBatteryPowerKey), 0) == kCFCompareEqualTo;
    }
    CFRelease(sources);
    return battery;
}

/// Low Power Mode has no C interface: Foundation's NSProcessInfo is the public one, asked through
/// the Objective-C runtime so the collector stays C++.
auto read_low_power_mode() -> std::optional<bool> {
    // Named by its symbol, not looked up by name: linkers told to drop unused libraries drop
    // Foundation when nothing refers to it.
    Class const info = reinterpret_cast<Class>(&g_process_info_class);
    SEL const   mode = sel_registerName("isLowPowerModeEnabled");
    if (class_getInstanceMethod(info, mode) == nullptr) {
        return std::nullopt; // macOS before 12
    }
    id const process = reinterpret_cast<id (*)(Class, SEL)>(objc_msgSend)(info, sel_registerName("processInfo"));
    return reinterpret_cast<BOOL (*)(id, SEL)>(objc_msgSend)(process, mode) != NO;
}

auto read_thermal() -> std::optional<int> {
    // Registered once and kept, as a registration per reading would be most of its cost.
    static int const token = [] {
        int t = NOTIFY_TOKEN_INVALID;
        return notify_register_check(kOSThermalNotificationPressureLevelName, &t) == NOTIFY_STATUS_OK ? t : NOTIFY_TOKEN_INVALID;
    }();
    uint64_t level = 0;
    if (token == NOTIFY_TOKEN_INVALID || notify_get_state(token, &level) != NOTIFY_STATUS_OK || level > kOSThermalPressureLevelSleeping) {
        return std::nullopt;
    }
    return static_cast<int>(level);
}

auto read_machine_busy() -> std::optional<uint32_t> {
    static mach_port_t const  host = mach_host_self();
    host_cpu_load_info_data_t load{};
    mach_msg_type_number_t    count = HOST_CPU_LOAD_INFO_COUNT;
    if (host_statistics(host, HOST_CPU_LOAD_INFO, reinterpret_cast<host_info_t>(&load), &count) != KERN_SUCCESS) {
        return std::nullopt;
    }
    // Each wraps at 2^32, and so does their sum.
    return load.cpu_ticks[CPU_STATE_USER] + load.cpu_ticks[CPU_STATE_SYSTEM] + load.cpu_ticks[CPU_STATE_NICE];
}

auto sysctl_int(char const *name) -> std::optional<int> {
    int    value = 0;
    size_t size  = sizeof(value);
    if (sysctlbyname(name, &value, &size, nullptr, 0) != 0) {
        return std::nullopt;
    }
    return value;
}

#endif

#ifdef _WIN32

/// A FILETIME that holds a length of time, in its units of 100 ns.
auto ticks_of(FILETIME const &time) -> uint64_t {
    return (static_cast<uint64_t>(time.dwHighDateTime) << 32) | time.dwLowDateTime;
}

void read_power(ConditionsReading &reading) {
    SYSTEM_POWER_STATUS status{};
    if (GetSystemPowerStatus(&status) == 0) {
        return;
    }
    if (status.ACLineStatus == 0 || status.ACLineStatus == 1) { // 255 is unknown
        reading.on_battery = status.ACLineStatus == 0;
    }
    reading.low_power_mode = status.SystemStatusFlag == 1; // battery saver
}

auto read_machine_busy() -> std::optional<uint32_t> {
    // Past 64 processors Windows splits them into groups, and the times may be one group's alone.
    if (GetActiveProcessorGroupCount() != 1) {
        return std::nullopt;
    }
    FILETIME idle{}, kernel{}, user{};
    if (GetSystemTimes(&idle, &kernel, &user) == 0) {
        return std::nullopt;
    }
    // The kernel's time includes the idle time.
    return static_cast<uint32_t>((ticks_of(kernel) + ticks_of(user) - ticks_of(idle)) / 100'000);
}

#endif

/// The first line of @p file; empty when it cannot be read.
auto first_line(std::filesystem::path const &file) -> std::string {
    std::string line;
    std::getline(std::ifstream(file), line);
    return line;
}

auto read_own_busy() -> std::optional<double> {
#ifdef _WIN32
    FILETIME created{}, exited{}, kernel{}, user{};
    if (GetProcessTimes(GetCurrentProcess(), &created, &exited, &kernel, &user) != 0) {
        return static_cast<double>(ticks_of(kernel) + ticks_of(user)) * 1e-7;
    }
#else
    rusage usage{};
    if (getrusage(RUSAGE_SELF, &usage) == 0) {
        auto const seconds = [](timeval const &t) { return static_cast<double>(t.tv_sec) + (static_cast<double>(t.tv_usec) * 1e-6); };
        return seconds(usage.ru_utime) + seconds(usage.ru_stime);
    }
#endif
    return std::nullopt;
}

auto thermal_name(std::optional<int> level) -> std::string_view {
    constexpr std::array<std::string_view, kThermalThrottled + 1> kNames{"nominal",  "moderate", "heavy",
                                                                         "trapping", "sleeping", "throttled"};
    return level && *level >= 0 && static_cast<size_t>(*level) < kNames.size() ? kNames[static_cast<size_t>(*level)] : "unknown";
}

auto power_name(std::optional<bool> on_battery) -> std::string_view {
    return !on_battery ? "unknown" : *on_battery ? "battery" : "ac";
}

/// The machine's cores, and where it has two kinds, how many of each.
auto cores_json() -> std::string {
    std::string out = fmt::format(R"({{"logical":{})", std::max(1U, std::thread::hardware_concurrency()));
#ifdef __APPLE__
    // Level 0 is the fast one. An Intel Mac has only it.
    if (sysctl_int("hw.nperflevels").value_or(1) == 2) {
        auto const performance = sysctl_int("hw.perflevel0.logicalcpu");
        auto const efficiency  = sysctl_int("hw.perflevel1.logicalcpu");
        if (performance && efficiency) {
            out += fmt::format(R"(,"performance":{},"efficiency":{})", *performance, *efficiency);
        }
    }
#endif
    return out + "}";
}

/// The variables that set how many threads the common runtimes use, those that are set. Only these:
/// a file someone shares must not carry the rest of the environment.
auto env_json() -> std::string {
    std::string out = "{";
    for (char const *name : {"OMP_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"}) {
        if (char const *value = std::getenv(name); value != nullptr) // NOLINT(concurrency-mt-unsafe): see read_environment
        {
            out += fmt::format(R"({}"{}":"{}")", out.size() > 1 ? "," : "", name, detail::json_escape(value));
        }
    }
    return out + "}";
}

} // namespace

namespace linux_conditions {

auto on_battery(std::filesystem::path const &directory) -> std::optional<bool> {
    bool                               unplugged = false; // a supply from outside is there, and gives nothing
    std::vector<std::filesystem::path> batteries;
    std::error_code                    error;
    for (std::filesystem::directory_iterator it(directory, error), end; !error && it != end; it.increment(error)) {
        auto const &supply = it->path();
        if (first_line(supply / "scope") == "Device") {
            continue; // a mouse's or a headset's, not the machine's
        }
        auto const type = first_line(supply / "type");
        if (type == "Battery") {
            batteries.push_back(supply);
        } else if (type == "Mains" || type == "Wireless" || type.starts_with("USB")) {
            auto const online = first_line(supply / "online");
            if (!online.empty() && online != "0") {
                return false;
            }
            unplugged = unplugged || online == "0";
        }
    }
    // Only now, as asking a battery can take the firmware milliseconds.
    bool charged = false;
    for (auto const &battery : batteries) {
        auto const status = first_line(battery / "status");
        if (status == "Discharging") {
            return true;
        }
        charged = charged || status == "Charging" || status == "Full" || status == "Not charging";
    }
    if (charged) {
        return false; // on a supply the kernel does not list
    }
    return unplugged && !batteries.empty() ? std::optional(true) : std::nullopt;
}

auto throttles(std::filesystem::path const &directory) -> std::optional<uint64_t> {
    std::optional<uint64_t> total;
    std::error_code         error;
    for (std::filesystem::directory_iterator it(directory, error), end; !error && it != end; it.increment(error)) {
        auto const name = it->path().filename().string();
        if (name.size() < 4 || !name.starts_with("cpu") || std::isdigit(static_cast<unsigned char>(name[3])) == 0) {
            continue; // cpufreq, cpuidle
        }
        for (char const *count : {"core_throttle_count", "package_throttle_count"}) {
            uint64_t value = 0;
            if (std::ifstream(it->path() / "thermal_throttle" / count) >> value) {
                total = total.value_or(0) + value;
            }
        }
    }
    return total;
}

auto machine_busy(std::string_view proc_stat, long ticks_per_second) -> std::optional<uint32_t> {
    std::istringstream in{std::string(proc_stat.substr(0, proc_stat.find('\n')))};
    std::string        label;
    uint64_t           user = 0, nice = 0, system = 0, idle = 0, iowait = 0, irq = 0, softirq = 0, steal = 0;
    // The two after these, the guests' times, are in user and nice already.
    if (!(in >> label >> user >> nice >> system >> idle >> iowait >> irq >> softirq >> steal) || label != "cpu" || ticks_per_second <= 0) {
        return std::nullopt;
    }
    return static_cast<uint32_t>((user + nice + system + irq + softirq + steal) * 100 / static_cast<uint64_t>(ticks_per_second));
}

} // namespace linux_conditions

auto read_conditions() -> ConditionsReading {
    ConditionsReading reading;
#ifdef __APPLE__
    if (getpid() == g_loaded_by) {
        reading.on_battery     = read_on_battery();
        reading.low_power_mode = read_low_power_mode();
        reading.thermal        = read_thermal();
    }
    reading.machine_busy = read_machine_busy();
#elif defined(__linux__)
    reading.on_battery   = linux_conditions::on_battery("/sys/class/power_supply");
    reading.throttles    = linux_conditions::throttles("/sys/devices/system/cpu");
    reading.machine_busy = linux_conditions::machine_busy(first_line("/proc/stat"), sysconf(_SC_CLK_TCK));
#elif defined(_WIN32)
    read_power(reading);
    reading.machine_busy = read_machine_busy();
#endif
    // Together and last, so that the times cover the same interval.
    reading.own_busy_s = read_own_busy();
    reading.at         = std::chrono::steady_clock::now();
    return reading;
}

auto machine_cores() -> unsigned {
#ifndef _WIN32
    if (long const online = sysconf(_SC_NPROCESSORS_ONLN); online > 0) {
        return static_cast<unsigned>(online);
    }
#endif
    return std::max(1U, std::thread::hardware_concurrency());
}

RunConditions::RunConditions() : _cores(cores_json()), _env(env_json()) {
}

void RunConditions::read_environment() {
    _env = env_json();
}

void RunConditions::add(ConditionsReading const &reading) {
    auto thermal = reading.thermal;
    if (!_first) {
        _first = reading;
    } else {
        // A count says something of the stretch since the last reading, not of the moment. It falls
        // when a processor is taken offline, which says nothing.
        if (reading.throttles && _last.throttles && *reading.throttles >= *_last.throttles) {
            thermal = *reading.throttles > *_last.throttles ? kThermalThrottled : 0;
        }
        // Between neighbours, as the machine's count wraps in a long run.
        if (reading.machine_busy && _last.machine_busy && reading.own_busy_s && _last.own_busy_s) {
            _machine_busy_s += static_cast<double>(*reading.machine_busy - *_last.machine_busy) / 100.0;
            _own_busy_s += *reading.own_busy_s - *_last.own_busy_s;
            _shared_s += std::chrono::duration<double>(reading.at - _last.at).count();
        }
    }
    _last = reading;

    if (reading.on_battery) {
        if (!_battery_start) {
            _battery_start = reading.on_battery;
        } else if (*_battery_end != *reading.on_battery && _power_changes.size() < kMaxPowerChanges) {
            _power_changes.emplace_back(std::chrono::duration<double>(reading.at - _first->at).count(), *reading.on_battery);
        }
        _battery_end = reading.on_battery;
    }
    if (thermal) {
        if (!_thermal_start) {
            _thermal_start = thermal;
        }
        _thermal_end   = thermal;
        _thermal_worst = std::max(_thermal_worst.value_or(0), *thermal);
    }
    if (reading.low_power_mode) {
        // On for any of the run is what a reader must know.
        _low_power = _low_power.value_or(false) || *reading.low_power_mode;
    }
}

auto RunConditions::other_cpu() const -> std::optional<double> {
    if (_shared_s < kMinShareSeconds) {
        return std::nullopt;
    }
    // The machine's count moves in ticks and this process's does not, so a quiet machine can come
    // out just below zero, and a full one just above the cores it has.
    return std::clamp((_machine_busy_s - _own_busy_s) / _shared_s, 0.0, static_cast<double>(machine_cores()));
}

auto RunConditions::json() const -> std::string {
    std::string changes = "[";
    for (auto const &[at_s, battery] : _power_changes) {
        changes += fmt::format(R"({}[{:.1f},"{}"])", changes.size() > 1 ? "," : "", at_s, power_name(battery));
    }
    changes += "]";
    auto const other = other_cpu();
    return fmt::format(R"({{"power":{{"start":"{}","end":"{}","changes":{}}},"low_power_mode":{},)"
                       R"("thermal":{{"start":"{}","end":"{}","worst":"{}"}},"other_cpu":{},"duration_s":{:.3f},"cores":{},"env":{}}})",
                       power_name(_battery_start), power_name(_battery_end), changes,
                       !_low_power   ? "null"
                       : *_low_power ? "true"
                                     : "false",
                       thermal_name(_thermal_start), thermal_name(_thermal_end), thermal_name(_thermal_worst),
                       other ? fmt::format("{:.2f}", *other) : "null",
                       _first ? std::chrono::duration<double>(_last.at - _first->at).count() : 0.0, _cores, _env);
}

WAGGLE_NAMESPACE_END
