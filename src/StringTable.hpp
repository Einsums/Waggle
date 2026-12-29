//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

#pragma once

#include <Waggle/Config.hpp>

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <functional>
#include <mutex>
#include <shared_mutex>
#include <string>
#include <string_view>
#include <unordered_map>
#include <utility>

WAGGLE_NAMESPACE_BEGIN

/// Thread-safe string interning with ids counting up from 0. Interning a string this thread
/// interned recently takes no lock, any other known string a shared one, and only a new string the
/// exclusive one.
class StringTable {
  public:
    /// Id 0 is the empty string, which doubles as "no string": a caller can test an id against 0.
    StringTable() { intern(""); }

    /// Intern a string and return its ID. Thread-safe.
    auto intern(std::string_view s) -> uint32_t {
        Recent &recent = this_threads_recent();
        if (recent.table != _serial) {
            recent = Recent{.table = _serial};
        }
        auto &set = recent.sets[std::hash<std::string_view>{}(s) % kRecentSets];
        for (RecentEntry const &entry : set) {
            if (entry.data != nullptr && std::string_view(entry.data, entry.length) == s) {
                return entry.id;
            }
        }
        auto const [stored, id] = intern_shared(s);
        set[1]                  = set[0];
        set[0]                  = {.data = stored.data(), .length = stored.size(), .id = id};
        return id;
    }

    /// Retrieve a string by id. Thread-safe alongside intern().
    ///
    /// An id this table never issued returns @ref unknown_string. Ids arrive from events, and with
    /// a static libEinsums each extension module has its own profiler, so an id can come from
    /// another table; reading it out of range would crash the consumer thread.
    auto get(uint32_t id) const -> std::string const & {
        std::shared_lock lock(_mutex);
        if (id >= _strings.size()) {
            return unknown_string();
        }
        return _strings[id];
    }

    /// What @ref get returns for an id this table never issued: visible in a report, unlike "".
    static auto unknown_string() -> std::string const & {
        static std::string const value{"<unknown>"};
        return value;
    }

    /// Number of interned strings.
    auto size() const -> size_t {
        std::shared_lock lock(_mutex);
        return _strings.size();
    }

  private:
    friend struct StringTableTestAccess;

    /// A string of the table and its id. The characters are the table's own, which never move.
    struct RecentEntry {
        char const *data{nullptr};
        size_t      length{0};
        uint32_t    id{0};
    };

    static constexpr size_t kRecentSets = 512;

    /// The strings a thread interned lately, two for each value of the hash. A shared lock is still
    /// one word every thread writes, so threads that intern the same few strings over and over queued
    /// on it. Ids never change, so an entry is never stale. Of a fixed size and without a destructor,
    /// so a thread can still intern while its other thread_locals are destroyed.
    struct Recent {
        uint64_t    table{0}; ///< The serial of the table the entries belong to; 0 is no table.
        RecentEntry sets[kRecentSets][2]{};
    };

    static auto this_threads_recent() -> Recent & {
        static thread_local constinit Recent recent;
        return recent;
    }

    /// A number no other table of the process has had. An address could be used again.
    static auto next_serial() -> uint64_t {
        static std::atomic<uint64_t> last{0};
        return last.fetch_add(1, std::memory_order_relaxed) + 1;
    }

    /// Look @p s up in the table itself, adding it when it is new.
    auto intern_shared(std::string_view s) -> std::pair<std::string_view, uint32_t> {
        // Fast path: shared lock read
        {
            std::shared_lock lock(_mutex);
            auto             it = _map.find(s);
            if (it != _map.end())
                return *it;
        }
        // Slow path: exclusive lock for insert
        std::unique_lock lock(_mutex);
        // Double-check after acquiring exclusive lock
        auto it = _map.find(s);
        if (it != _map.end())
            return *it;
        auto id = static_cast<uint32_t>(_strings.size());
        _strings.emplace_back(s);
        return *_map.emplace(_strings.back(), id).first;
    }

    uint64_t const                                 _serial{next_serial()};
    mutable std::shared_mutex                      _mutex;
    std::deque<std::string>                        _strings;
    std::unordered_map<std::string_view, uint32_t> _map;
};

WAGGLE_NAMESPACE_END
