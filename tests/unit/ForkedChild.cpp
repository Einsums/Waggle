//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

// A child forked while the collector runs records nothing, exits cleanly, and leaves the parent's
// outputs and port to the parent. It used to abort as it exited, joining a consumer thread that
// only the parent has. A plain program, as what it checks happens after main returns: run with
// WAGGLE_REPORT, WAGGLE_REPORT_FILE, WAGGLE_SAVE and WAGGLE_TRACE set.

#include <Waggle/Config.hpp>

#include <Waggle/Waggle.hpp>

#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <string>
#include <sys/wait.h>
#include <thread>
#include <unistd.h>

#include "Sockets.hpp"

namespace {

int g_failures = 0;

void check(bool ok, char const *what) {
    if (!ok) {
        std::fprintf(stderr, "failed: %s\n", what);
        ++g_failures;
    }
}

auto read_file(char const *variable) -> std::string {
    std::ifstream in(std::getenv(variable), std::ios::binary); // NOLINT(concurrency-mt-unsafe)
    return {std::istreambuf_iterator<char>(in), {}};
}

auto contains(std::string const &text, char const *what) -> bool {
    return text.find(what) != std::string::npos;
}

/// What a child does with the collector before it exits; its exit status.
auto use_collector() -> int {
    alarm(60); // a deadlock ends the child, and fails the test, rather than hanging both
    {
        WAGGLE_ZONE("fork: in the child");
        waggle::annotate("key", "value");
    }
    waggle::set_enabled(true);
    waggle_flush();
    waggle_print_report(0);
    return waggle_enabled() == 0 && waggle_total_push_count() == 0 && waggle_snapshot_take(0) == nullptr && waggle_server_running() == 0
               ? 0
               : 3;
}

auto exited_cleanly(pid_t child) -> bool {
    int status = 0;
    return waitpid(child, &status, 0) == child && WIFEXITED(status) && WEXITSTATUS(status) == 0;
}

auto accepts_connections(std::uint16_t port) -> bool {
    auto const fd = waggle_test::connect_to(port);
    if (fd == waggle_test::kNoSocket) {
        return false;
    }
    waggle_test::close_socket(fd);
    return true;
}

} // namespace

int main() {
    waggle::init({.name = "fork"});
    auto const port = waggle_test::free_port();
    waggle::configure({.server = true, .port = port});
    check(waggle_server_running() == 1, "the server runs");
    auto const bound = waggle_server_port();

    // Children forked at many moments of the consumer's work, while another thread records: each
    // exits before the parent has written anything.
    std::atomic<bool> stop{false};
    std::thread       busy([&stop] {
        while (!stop.load()) {
            WAGGLE_ZONE("fork: on another thread");
            std::this_thread::sleep_for(std::chrono::microseconds(50));
        }
    });
    int               bad = 0;
    for (int i = 0; i < 40; ++i) {
        WAGGLE_ZONE("fork: around the fork");
        pid_t const child = fork();
        if (child == 0) {
            std::exit(use_collector()); // NOLINT(concurrency-mt-unsafe)
        }
        bad += exited_cleanly(child) ? 0 : 1;
    }
    stop.store(true);
    busy.join();
    check(bad == 0, "every child exits cleanly");
    check(!std::filesystem::exists(std::getenv("WAGGLE_SAVE")), "no child writes the session file");  // NOLINT(concurrency-mt-unsafe)
    check(!std::filesystem::exists(std::getenv("WAGGLE_REPORT_FILE")), "no child writes the report"); // NOLINT(concurrency-mt-unsafe)

    // A child that outlives the parent's collector: it holds neither the port nor a viewer's
    // connection open, and exits without touching what the parent wrote.
    auto const viewer = waggle_test::connect_to(bound);
    for (int i = 0; i < 500 && waggle_viewer_connected() == 0; ++i) {
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }
    check(waggle_viewer_connected() == 1, "a viewer connects");
    int gate[2]; // NOLINT(modernize-avoid-c-arrays)
    check(pipe(gate) == 0, "pipe");
    pid_t const child = fork();
    if (child == 0) {
        ::close(gate[1]);
        waggle_test::close_socket(viewer);
        char byte = 0;
        (void)!::read(gate[0], &byte, 1); // until the parent closes its end
        std::exit(use_collector());       // NOLINT(concurrency-mt-unsafe)
    }
    {
        WAGGLE_ZONE("fork: after the forks");
    }
    waggle::finalize("fork");
    check(!accepts_connections(bound), "the port is free once the parent has finished");
    waggle_test::set_receive_timeout(viewer, 5);
    std::string received;
    long        got = 1;
    while (got > 0) {
        got = waggle_test::receive(viewer, received);
    }
    check(got == 0, "the viewer sees the connection end");
    auto const report  = read_file("WAGGLE_REPORT_FILE");
    auto const session = read_file("WAGGLE_SAVE");
    auto const trace   = read_file("WAGGLE_TRACE");
    ::close(gate[1]);
    check(exited_cleanly(child), "the child that outlives the collector exits cleanly");
    check(read_file("WAGGLE_REPORT_FILE") == report, "the child leaves the report alone");
    check(read_file("WAGGLE_SAVE") == session, "the child leaves the session file alone");
    check(read_file("WAGGLE_TRACE") == trace, "the child leaves the trace alone");
    for (auto const *text : {&report, &session, &trace}) {
        check(contains(*text, "fork: around the fork") && contains(*text, "fork: after the forks"), "the parent's zones are written");
        check(!contains(*text, "fork: in the child"), "no child's zone is written");
    }
    return g_failures == 0 ? 0 : 1;
}
