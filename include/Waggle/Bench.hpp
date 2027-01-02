//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

#pragma once

/// @file
/// Timing short pieces of code. A @ref waggle::bench::Bench warms each one up, calls it in batches
/// long enough for the clock, prints the time per call and saves it with the session, where runs of
/// two builds can be compared. <Waggle/Waggle.hpp> does not include this: only a benchmark does.

#include <Waggle/Clock.hpp>
#include <Waggle/Waggle.hpp>

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <optional>
#include <regex>
#include <source_location>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <type_traits>
#include <utility>
#include <vector>

#if defined(__APPLE__)
#    include <pthread.h>
#    include <sys/qos.h>
#elif defined(_MSC_VER) && !defined(__clang__)
#    include <intrin.h>
#endif

WAGGLE_NAMESPACE_BEGIN

namespace bench {

/// Make the compiler treat @p value, and all memory reachable from it, as used and changed here: it
/// cannot drop the work that made the value, nor reuse what it read before.
template <typename T>
WAGGLE_FORCEINLINE void keep(T const &value) {
#if defined(_MSC_VER) && !defined(__clang__)
    static void const volatile *volatile sink;
    sink = &value;
    _ReadWriteBarrier();
#else
    asm volatile("" : : "r"(&value) : "memory");
#endif
}

/// What one call does, and what it needs first.
struct Work {
    double                flops = 0; ///< Floating-point operations per call, for a rate in GFLOP/s.
    double                bytes = 0; ///< Bytes per call, for a rate in GB/s.
    double                items = 0; ///< Anything else counted per call, for a rate per second.
    std::function<void()> setup{};   ///< Run before every call, untimed. A batch is then one call.
};

/// The time of one call, in nanoseconds, over the batches timed.
struct Result {
    std::string  name;
    double       ns{0};      ///< The median batch's.
    double       min_ns{0};  ///< The fastest batch's.
    double       max_ns{0};  ///< The slowest batch's.
    std::int64_t calls{0};   ///< Calls in a batch.
    std::int64_t batches{0}; ///< Batches timed.
    std::int64_t warmup{0};  ///< Batches of the same size run before them.
    double       flops{0};   ///< Per call, as given; likewise the next two.
    double       bytes{0};
    double       items{0};
};

namespace detail {

/// How much of a benchmark to run.
struct Counts {
    std::int64_t warmup{0};
    std::int64_t calls{0};
    std::int64_t batches{0};
};

inline constexpr double       kBatchSeconds   = 1e-3; ///< A batch takes at least this.
inline constexpr double       kSettled        = 0.05; ///< Warm once two batches in a row agree to this fraction.
inline constexpr std::int64_t kMaxWarmup      = 50;
inline constexpr std::int64_t kMinBatches     = 10;
inline constexpr std::int64_t kMinLongBatches = 3; ///< Enough once they take kLong times the time asked for.
inline constexpr double       kLong           = 5;
inline constexpr std::int64_t kMaxBatches     = 10000;
inline constexpr double       kShortForSetup  = 10e3; ///< Nanoseconds; the clock shows in single calls below this.

/// Asks for the power source. A test puts an answer of its own here.
inline std::optional<bool> (*read_power)() = &on_battery;

/// Whether WAGGLE_BENCH_ON_BATTERY lets benchmarks run on battery power, as --on-battery does.
inline auto battery_allowed() -> bool {
    char const *const value = std::getenv("WAGGLE_BENCH_ON_BATTERY"); // NOLINT(concurrency-mt-unsafe)
    return value != nullptr &&
           std::ranges::any_of(std::array{"1", "true", "on", "yes"}, [&](std::string_view yes) { return yes == value; });
}

/// The results of the process, which the session's section outlives every Bench to read.
struct Results {
    std::mutex          mutex;
    std::vector<Result> all;
};

inline auto json_string(std::string_view text) -> std::string {
    std::string out = "\"";
    for (char const c : text) {
        if (c == '"' || c == '\\') {
            out += '\\';
            out += c;
        } else if (static_cast<unsigned char>(c) < 0x20) {
            out += fmt::format("\\u{:04x}", static_cast<unsigned>(c));
        } else {
            out += c;
        }
    }
    return out + "\"";
}

inline auto json(Results &results) -> std::string {
    std::scoped_lock const lock(results.mutex);
    std::string            out = "[";
    for (auto const &r : results.all) {
        out += fmt::format(R"({}{{"name":{},"ns":{},"min_ns":{},"max_ns":{},"calls":{},"batches":{},"warmup":{})",
                           out.size() > 1 ? "," : "", json_string(r.name), r.ns, r.min_ns, r.max_ns, r.calls, r.batches, r.warmup);
        for (auto const &[key, value] : {std::pair{"flops", r.flops}, {"bytes", r.bytes}, {"items", r.items}}) {
            if (value > 0) {
                out += fmt::format(R"(,"{}":{})", key, value);
            }
        }
        out += "}";
    }
    return out + "]";
}

/// The process's results, embedded in its session file from the first call on.
inline auto results() -> std::shared_ptr<Results> const & {
    static std::shared_ptr<Results> const shared = [] {
        auto made = std::make_shared<Results>();
        register_session_section("benchmarks", [made] { return json(*made); });
        return made;
    }();
    return shared;
}

/// The counts in the file WAGGLE_BENCH_PLAN names, by benchmark: a line of each, "warmup calls
/// batches name". Runs that share a plan do the same work, so all their times can be compared.
inline auto read_plan() -> std::map<std::string, Counts, std::less<>> {
    std::map<std::string, Counts, std::less<>> plan;
    char const *const                          path = std::getenv("WAGGLE_BENCH_PLAN"); // NOLINT(concurrency-mt-unsafe)
    if (path == nullptr || *path == '\0') {
        return plan;
    }
    std::ifstream file(path);
    if (!file) {
        throw std::runtime_error(fmt::format("cannot read WAGGLE_BENCH_PLAN={}", path));
    }
    for (std::string line; std::getline(file, line);) {
        if (!line.empty() && line.back() == '\r') {
            line.pop_back();
        }
        if (line.empty()) {
            continue;
        }
        std::istringstream words(line);
        Counts             counts;
        std::string        name;
        if (!(words >> counts.warmup >> counts.calls >> counts.batches) || words.get() != ' ' || !std::getline(words, name) ||
            counts.warmup < 0 || counts.calls < 1 || counts.batches < 1) {
            throw std::runtime_error(fmt::format("{}: not \"warmup calls batches name\": {}", path, line));
        }
        plan[name] = counts;
    }
    return plan;
}

/// @p ns in the unit that suits it.
inline auto time_text(double ns) -> std::string {
    return ns < 1e3   ? fmt::format("{:.2f} ns", ns)
           : ns < 1e6 ? fmt::format("{:.2f} us", ns / 1e3)
           : ns < 1e9 ? fmt::format("{:.2f} ms", ns / 1e6)
                      : fmt::format("{:.2f} s", ns / 1e9);
}

/// Seconds that @p calls calls of @p body take. The body is kept before each call, so what it refers
/// to may have changed and the call cannot be moved out of the loop.
template <typename Body>
auto seconds(Body &body, std::int64_t calls) -> double {
    std::uint64_t const start = TickClock::now();
    for (std::int64_t i = 0; i < calls; ++i) {
        keep(body);
        if constexpr (std::is_void_v<std::invoke_result_t<Body &>>) {
            body();
        } else {
            keep(body());
        }
    }
    keep(body);
    return static_cast<double>(TickClock::now() - start) * TickClock::instance().ns_per_tick * 1e-9;
}

} // namespace detail

/**
 * @brief Times pieces of code, prints each time per call, and saves them in the session.
 *
 * Make one at the start of main and call @ref run for each piece:
 *
 * @code
 * waggle::bench::Bench bench(argc, argv);
 * bench.run("dot N=64", [&] { return dot(x, y); }, {.flops = 128});
 * @endcode
 *
 * On battery power, where timings mislead, @ref run ends the program with exit code 1, unless
 * --on-battery or WAGGLE_BENCH_ON_BATTERY=1 says to go on.
 *
 * It is not for several threads at once, but the code it times may use as many as it likes.
 */
class Bench {
  public:
    /// Takes the options it knows out of @p argc and @p argv and leaves the rest for the program:
    /// --filter REGEX, --list, --min-time SECONDS, and --on-battery.
    Bench(int &argc, char **argv) : Bench() {
        int left = argc > 0 ? 1 : 0;
        for (int i = 1; i < argc; ++i) {
            std::string_view const argument = argv[i];
            auto const             value    = [&](std::string_view option) -> std::optional<std::string> {
                if (argument.starts_with(option) && argument.substr(option.size()).starts_with('=')) {
                    return std::string(argument.substr(option.size() + 1));
                }
                if (argument != option) {
                    return std::nullopt;
                }
                if (i + 1 == argc) {
                    usage(fmt::format("{} needs a value", option));
                }
                return argv[++i];
            };
            if (argument == "--list") {
                _list = true;
            } else if (argument == "--on-battery") {
                _on_battery = true;
            } else if (auto const filter = value("--filter")) {
                try {
                    _filter.emplace(*filter);
                } catch (std::regex_error const &e) {
                    usage(fmt::format("--filter {}: {}", *filter, e.what()));
                }
            } else if (auto const seconds = value("--min-time")) {
                char *end = nullptr;
                _min_time = std::strtod(seconds->c_str(), &end);
                if (end == seconds->c_str() || *end != '\0' || !(_min_time >= 0) || !std::isfinite(_min_time)) {
                    usage(fmt::format("--min-time {}: not a number of seconds", *seconds));
                }
            } else {
                argv[left++] = argv[i];
            }
        }
        if (left < argc) {
            argv[left] = nullptr;
        }
        argc = left;
    }

    /// Without a command line.
    Bench() : _results(detail::results()), _plan(detail::read_plan()), _on_battery(detail::battery_allowed()) {
        (void)TickClock::instance(); // calibrated now, not in the first batch
#if defined(__APPLE__)
        // Threads cannot be pinned here; this is what keeps one on the fast cores.
        pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
#endif
    }

    Bench(Bench const &)                     = delete;
    auto operator=(Bench const &) -> Bench & = delete;

    ~Bench() {
        if (_filter && _matched == 0) {
            std::fputs("no benchmark matches --filter\n", stderr);
        }
    }

    /**
     * @brief Time @p body and give back what one call takes; empty when an option leaves it out.
     *
     * What the body returns counts as used. Values the compiler knows at compile time are still
     * folded, so take inputs from variables it cannot see through.
     *
     * @param name Names the benchmark in the output, in its zone and in the session: one line, and
     * different from every other's in the process.
     */
    template <typename Body>
    auto run(std::string const &name, Body &&body, Work const &work = {},
             std::source_location const &where = std::source_location::current()) -> std::optional<Result> {
        if (name.empty() || name.front() == ' ' || name.find_first_of("\r\n") != std::string::npos) {
            throw std::invalid_argument(fmt::format("a benchmark's name is one line that does not start with a space: \"{}\"", name));
        }
        if (_filter && !std::regex_search(name, *_filter)) {
            return std::nullopt;
        }
        ++_matched;
        if (_list) {
            fmt::print("{}\n", name);
            return std::nullopt;
        }
        {
            std::scoped_lock const lock(_results->mutex);
            if (std::ranges::any_of(_results->all, [&](Result const &r) { return r.name == name; })) {
                throw std::invalid_argument(fmt::format("two benchmarks are named \"{}\"", name));
            }
        }

        need_mains("nothing more is timed");

        auto const batch = [&](std::int64_t calls) {
            if (work.setup) {
                work.setup();
            }
            return detail::seconds(body, calls);
        };
        auto const     planned = _plan.find(name);
        bool const     fixed   = planned != _plan.end();
        detail::Counts counts  = fixed ? planned->second : detail::Counts{};
        if (fixed && work.setup && counts.calls != 1) {
            throw std::runtime_error(fmt::format("WAGGLE_BENCH_PLAN gives \"{}\" {} calls to a batch, but its setup runs before every call",
                                                 name, counts.calls));
        }
        {
            ZoneSite const   site{"warm-up", where.file_name(), static_cast<int>(where.line()), where.function_name()};
            ScopedZone const zone(site);
            if (fixed) {
                for (std::int64_t i = 0; i < counts.warmup; ++i) {
                    batch(counts.calls);
                }
            } else {
                counts = warm_up(batch, static_cast<bool>(work.setup));
            }
        }

        std::vector<double> ns;
        {
            ZoneSite const site{name, where.file_name(), static_cast<int>(where.line()), where.function_name()};
            double         total = 0;
            while (fixed ? static_cast<std::int64_t>(ns.size()) < counts.batches : !enough(static_cast<std::int64_t>(ns.size()), total)) {
                if (work.setup) {
                    work.setup();
                }
                ScopedZone const zone(site);
                double const     took = detail::seconds(body, counts.calls);
                total += took;
                ns.push_back(took * 1e9 / static_cast<double>(counts.calls));
            }
        }
        need_mains(fmt::format("the time of \"{}\" is dropped", name)); // unplugged meanwhile
        std::ranges::sort(ns);
        std::size_t const half = ns.size() / 2;
        Result const      result{.name    = name,
                                 .ns      = ns.size() % 2 == 1 ? ns[half] : 0.5 * (ns[half - 1] + ns[half]),
                                 .min_ns  = ns.front(),
                                 .max_ns  = ns.back(),
                                 .calls   = counts.calls,
                                 .batches = static_cast<std::int64_t>(ns.size()),
                                 .warmup  = counts.warmup,
                                 .flops   = work.flops,
                                 .bytes   = work.bytes,
                                 .items   = work.items};
        print(result, static_cast<bool>(work.setup));
        std::scoped_lock const lock(_results->mutex);
        _results->all.push_back(result);
        return result;
    }

  private:
    [[noreturn]] static void usage(std::string const &problem) {
        fmt::print(stderr, "{}\noptions: --filter REGEX, --list, --min-time SECONDS, --on-battery\n", problem);
        std::exit(2); // NOLINT(concurrency-mt-unsafe): main has only begun
    }

    /// End the program when the machine is on battery power and nobody said to go on; @p so says what
    /// comes of it. A platform that cannot tell is taken to be on mains power.
    void need_mains(std::string const &so) const {
        if (_on_battery || !detail::read_power().value_or(false)) {
            return;
        }
        fmt::print(stderr,
                   "The machine is on battery, where timings mislead, so {}. Plug it in, or give --on-battery or set "
                   "WAGGLE_BENCH_ON_BATTERY=1.\n",
                   so);
        std::exit(1); // NOLINT(concurrency-mt-unsafe): the benchmarks run one at a time
    }

    /// Whether @p batches batches that took @p total seconds are enough.
    [[nodiscard]] auto enough(std::int64_t batches, double total) const -> bool {
        return batches >= detail::kMaxBatches || (batches >= detail::kMinBatches && total >= _min_time) ||
               (batches >= detail::kMinLongBatches && total >= detail::kLong * _min_time);
    }

    /// Double the calls until a batch is long enough, then repeat it until its time settles.
    template <typename Batch>
    auto warm_up(Batch const &batch, bool single) const -> detail::Counts {
        detail::Counts counts{.warmup = 0, .calls = 1, .batches = 0};
        double         previous = -1; // none of this size yet
        double         total    = 0;
        for (;;) {
            double const took = batch(counts.calls);
            total += took;
            if (!single && took < detail::kBatchSeconds && counts.calls < (std::int64_t{1} << 40)) {
                counts.calls *= 2;
                counts.warmup = 0;
                previous      = -1;
                continue;
            }
            ++counts.warmup;
            bool const settled = previous >= 0 && std::abs(took - previous) <= detail::kSettled * previous;
            if (settled || counts.warmup >= detail::kMaxWarmup || total >= _min_time) {
                return counts;
            }
            previous = took;
        }
    }

    static void print(Result const &r, bool setup) {
        std::string rates;
        if (r.flops > 0) {
            rates += fmt::format("  {:.4g} GFLOP/s", r.flops / r.ns);
        }
        if (r.bytes > 0) {
            rates += fmt::format("  {:.4g} GB/s", r.bytes / r.ns);
        }
        if (r.items > 0) {
            rates += fmt::format("  {:.4g} items/s", r.items / r.ns * 1e9);
        }
        fmt::print("{:<32} {:>10}  ({} to {}){}  [{} x {}]\n", r.name, detail::time_text(r.ns), detail::time_text(r.min_ns),
                   detail::time_text(r.max_ns), rates, r.batches, r.calls);
        std::fflush(stdout);
        if (setup && r.ns < detail::kShortForSetup) {
            fmt::print(stderr, "{}: too short to time one call at a time, as its setup asks; do more work in each call\n", r.name);
        }
    }

    std::shared_ptr<detail::Results>                   _results;
    std::map<std::string, detail::Counts, std::less<>> _plan;
    std::optional<std::regex>                          _filter;
    bool                                               _on_battery{false}; ///< Time on battery power too.
    bool                                               _list{false};
    double                                             _min_time{0.2};
    int                                                _matched{0};
};

} // namespace bench

WAGGLE_NAMESPACE_END
