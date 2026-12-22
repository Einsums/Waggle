//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

#pragma once

#include <Waggle/Config.hpp>

#include <chrono>
#include <cstdint>
#include <optional>
#include <string>
#include <utility>
#include <vector>

WAGGLE_NAMESPACE_BEGIN

/// The state of the machine at one moment, as far as the platform tells it: an empty member is one
/// it does not.
struct ConditionsReading {
    std::chrono::steady_clock::time_point at;

    std::optional<bool> on_battery;
    std::optional<bool> low_power_mode;
    /// How hard the system is holding the machine back to keep it cool: 0 for not at all, up to 4
    /// (macOS's thermal pressure levels).
    std::optional<int> thermal;
    /// CPU time every process has used on every core, in hundredths of a second, modulo 2^32: only
    /// the difference between two readings means anything.
    std::optional<uint32_t> machine_busy;
    /// CPU time this process has used, in seconds.
    std::optional<double> own_busy_s;
};

/// Read the machine's state now. On macOS it costs some 150 us, nearly all of it asking for the power
/// source, and the first reading about 1 ms. A child forked by a process that had loaded the collector
/// reads only the times: CoreFoundation aborts a forked child that uses it.
WAGGLE_EXPORT auto read_conditions() -> ConditionsReading;

/// What a run was measured under, gathered from readings taken through it. Not thread-safe.
class WAGGLE_EXPORT RunConditions {
  public:
    RunConditions();

    /// Take in @p reading, later than those before it.
    void add(ConditionsReading const &reading);

    /// Read the thread-count variables again, for a program that set one after it started. Reading
    /// the environment races with a thread that sets it, so this is for the program's own threads.
    void read_environment();

    /// The session file's ``conditions`` object. What was never known is "unknown", or null where
    /// the value would be a number or a boolean.
    [[nodiscard]] auto json() const -> std::string;

    /// Cores the rest of the machine kept busy, on average, from the first reading to the last;
    /// empty where the platform does not say, or the run is too short (under kMinShareSeconds) for
    /// the system's 10 ms ticks to say it.
    [[nodiscard]] auto other_cpu() const -> std::optional<double>;

    static constexpr double kMinShareSeconds = 0.5;
    /// Changes of power source kept; later ones are not listed.
    static constexpr size_t kMaxPowerChanges = 100;

  private:
    std::optional<ConditionsReading> _first;
    ConditionsReading                _last;

    /// The latest known values, which outlive a reading that could not tell.
    std::optional<bool> _battery_start, _battery_end;
    std::optional<int>  _thermal_start, _thermal_end, _thermal_worst;
    std::optional<bool> _low_power;

    std::vector<std::pair<double, bool>> _power_changes; ///< seconds into the run, and whether to battery

    /// CPU time summed over the intervals between readings that both know it.
    double _machine_busy_s{0.0};
    double _own_busy_s{0.0};
    double _shared_s{0.0}; ///< those intervals' length

    std::string _cores; ///< JSON, as the machine does not change
    std::string _env;   ///< JSON
};

WAGGLE_NAMESPACE_END
