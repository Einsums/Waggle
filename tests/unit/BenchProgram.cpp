//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

// A benchmark as a user writes one, for tests/bench_session.py to run.

#include <Waggle/Bench.hpp>

#include <cstdio>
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
    for (int i = 1; i < argc; ++i) {
        std::printf("left for the program: %s\n", argv[i]);
    }
    for (std::size_t const n : {64, 1024}) {
        std::vector<double> const x(n, 1.5), y(n, 2.0);
        bench.run(fmt::format("dot \"N\"={}", n), [&] { return dot(x, y); },
                  {.flops = 2.0 * static_cast<double>(n), .bytes = 16.0 * static_cast<double>(n)});
    }
    std::vector<double> const x(1024, 1.5);
    bench.run("zones inside", [&] {
        WAGGLE_ZONE("inner");
        return dot(x, x);
    });
}
