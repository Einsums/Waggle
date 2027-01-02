//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

// A benchmark as a user writes one, for tests/bench_session.py to run.

#include <Waggle/Bench.hpp>

#include <cstdio>
#include <cstdlib>
#include <optional>
#include <string_view>
#include <vector>

namespace {
double dot(std::vector<double> const &x, std::vector<double> const &y) {
    double sum = 0;
    for (std::size_t i = 0; i < x.size(); ++i) {
        sum += x[i] * y[i];
    }
    return sum;
}
} // namespace

int main(int argc, char **argv) {
    waggle::bench::Bench bench(argc, argv);
    int                  repeat = 1; // --slow makes the longer dot product do its work four times
    for (int i = 1; i < argc; ++i) {
        if (std::string_view(argv[i]) == "--slow") {
            repeat = 4;
        } else if (std::string_view(argv[i]) == "--unplug" && i + 1 < argc) { // on battery once asked N times
            static int asks_left              = 0;
            asks_left                         = std::atoi(argv[++i]);
            waggle::bench::detail::read_power = []() -> std::optional<bool> { return asks_left-- <= 0; };
        } else if (std::string_view(argv[i]) == "--unknown-power") {
            waggle::bench::detail::read_power = []() -> std::optional<bool> { return std::nullopt; };
        } else {
            std::printf("left for the program: %s\n", argv[i]);
        }
    }
    for (std::size_t const n : {64, 1024}) {
        std::vector<double> const x(n, 1.5), y(n, 2.0);
        bench.run(fmt::format("dot \"N\"={}", n),
                  [&] {
                      double sum = 0;
                      for (int i = 0; i < (n > 64 ? repeat : 1); ++i) {
                          waggle::bench::keep(x);
                          sum += dot(x, y);
                      }
                      return sum;
                  },
                  {.flops = 2.0 * static_cast<double>(n), .bytes = 16.0 * static_cast<double>(n)});
    }
    std::vector<double> const x(1024, 1.5);
    bench.run("zones inside", [&] {
        WAGGLE_ZONE("inner");
        return dot(x, x);
    });
}
