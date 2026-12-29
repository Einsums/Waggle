//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

#include "StringTable.hpp"

#include <Waggle/Config.hpp>

#include <atomic>
#include <catch2/catch_test_macros.hpp>
#include <cstdint>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

using namespace waggle;

WAGGLE_NAMESPACE_BEGIN
/// Holds a table's lock the way a thread adding a string does.
struct StringTableTestAccess {
    static auto lock(StringTable &table) { return std::unique_lock(table._mutex); }
};
WAGGLE_NAMESPACE_END

TEST_CASE("StringTable interns each string once", "[profiler][stringtable]") {
    StringTable st;

    uint32_t const a = st.intern("alpha");
    uint32_t const b = st.intern("beta");

    REQUIRE(a != b);
    REQUIRE(st.intern("alpha") == a);
    REQUIRE(st.size() == 3); // the two, and the empty string every table starts with

    REQUIRE(st.get(a) == "alpha");
    REQUIRE(st.get(b) == "beta");
}

TEST_CASE("StringTable ids increase by one after the empty string's 0", "[profiler][stringtable]") {
    StringTable st;

    REQUIRE(st.intern("first") == 1);
    REQUIRE(st.intern("second") == 2);
    REQUIRE(st.intern("third") == 3);
}

// Id 0 is the empty string, so it can mean "no string": ComputeGraph's replay tests a cached zone
// name against 0, which used to be whatever string the process happened to intern first.
TEST_CASE("StringTable gives the empty string id 0", "[profiler][stringtable]") {
    StringTable st;

    REQUIRE(st.intern("") == 0);
    REQUIRE(st.get(0).empty());
    REQUIRE(st.size() == 1);
}

// The regression this file exists for.
//
// Consumer resolves every id it sees straight out of an event popped from a
// ring buffer, so it cannot establish that the id is one this table issued.
// get() used to index the deque unconditionally, which is undefined for an
// out-of-range id: it returned a reference to arbitrary bytes that the caller
// then used as a std::string. Consumer::process_annotate hashes that value into
// a map key, so the wild pointer was dereferenced immediately and killed the
// process from the consumer thread - the Linux coverage leg died exactly there,
// in _Hash_bytes under process_annotate.
//
// Static libEinsums builds are how ids crossed tables in the first place: they
// fold a private profiler into every extension module. That duplication is a
// separate problem. This asserts only that the table survives being asked, and
// says so, because a telemetry consumer must never be able to abort the program
// over an annotation it cannot name.
TEST_CASE("StringTable answers an id it never issued", "[profiler][stringtable]") {
    StringTable st;

    SECTION("a new table, which holds only the empty string") {
        REQUIRE(st.get(0).empty());
        REQUIRE(st.get(1) == StringTable::unknown_string());
        REQUIRE(st.get(12345) == StringTable::unknown_string());
    }

    SECTION("one past the end") {
        uint32_t const id = st.intern("only");
        REQUIRE(st.get(id) == "only");
        REQUIRE(st.get(id + 1) == StringTable::unknown_string());
    }

    SECTION("the largest representable id") {
        st.intern("only");
        REQUIRE(st.get(UINT32_MAX) == StringTable::unknown_string());
    }

    SECTION("the placeholder is distinguishable from an interned empty string") {
        uint32_t const id = st.intern("");
        REQUIRE(st.get(id) != StringTable::unknown_string());
    }
}

TEST_CASE("StringTable reads stay valid while another thread interns", "[profiler][stringtable]") {
    // References handed out by get() point into a deque that keeps growing.
    // deque never invalidates references to existing elements on push_back,
    // which is the property the Consumer relies on when it holds a
    // `std::string const &` past the shared lock.
    StringTable st;

    uint32_t const     first = st.intern("stable");
    std::string const &held  = st.get(first);

    std::atomic<bool> go{false};
    std::thread       writer([&] {
        while (!go.load(std::memory_order_acquire)) {
        }
        for (int i = 0; i < 2000; ++i) {
            st.intern("filler-" + std::to_string(i));
        }
    });

    go.store(true, std::memory_order_release);

    for (int i = 0; i < 2000; ++i) {
        REQUIRE(held == "stable");
        REQUIRE(st.get(first) == "stable");
    }

    writer.join();

    REQUIRE(held == "stable");
    REQUIRE(st.size() >= 2001);
}

// Threads replaying small ComputeGraph graphs spent most of their time waiting for this lock: they
// interned the same few strings again and again, and a shared lock is still a word they all write.
TEST_CASE("StringTable interns a string the thread knows without the lock", "[profiler][stringtable]") {
    StringTable    st;
    uint32_t const known = st.intern("known");

    // Would not return if it took the lock, which this thread holds.
    auto const held = StringTableTestAccess::lock(st);
    CHECK(st.intern("known") == known);
}

TEST_CASE("StringTable keeps the strings a thread knows apart from another table's", "[profiler][stringtable]") {
    // The second table often gets the first one's address, so the address cannot tell them apart.
    for (int i = 0; i < 4; ++i) {
        StringTable st;
        for (int filler = 0; filler < i; ++filler) {
            st.intern("filler-" + std::to_string(filler));
        }
        uint32_t const id = st.intern("shared name");
        CHECK(id == static_cast<uint32_t>(i + 1));
        CHECK(st.get(id) == "shared name");
    }
}

TEST_CASE("StringTable gives every thread the same ids when they know more strings than are kept", "[profiler][stringtable]") {
    StringTable           st;
    constexpr int         count = 5000; // several times what a thread keeps
    std::vector<uint32_t> ids(count);
    for (int i = 0; i < count; ++i) {
        ids[i] = st.intern("name-" + std::to_string(i));
    }

    std::atomic<int>         wrong{0};
    std::vector<std::thread> pool;
    for (int t = 0; t < 4; ++t) {
        pool.emplace_back([&] {
            for (int round = 0; round < 3; ++round) {
                for (int i = 0; i < count; ++i) {
                    wrong += st.intern("name-" + std::to_string(i)) == ids[i] ? 0 : 1;
                }
            }
        });
    }
    for (auto &thread : pool) {
        thread.join();
    }
    CHECK(wrong == 0);
    CHECK(st.size() == count + 1);
}
