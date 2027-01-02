//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

#include "Sampling.hpp"

#include <Waggle/Config.hpp>

#include <Waggle/Clock.hpp>

#include <fmt/format.h>

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstddef>
#include <cstring>
#include <fstream>

#if defined(__linux__)
#    include <ctime>
#    include <dirent.h>
#    include <fcntl.h>
#    include <link.h>
#    include <linux/perf_event.h>
#    include <sys/ioctl.h>
#    include <sys/mman.h>
#    include <sys/stat.h>
#    include <sys/syscall.h>
#    include <unistd.h>

#    include "CounterBackend.hpp"
#    include "Detail/JsonEscape.hpp"
#    include "Process.hpp"
#    include "Symbols.hpp"
#endif

#if defined(__APPLE__)
#    include <atomic>
#    include <condition_variable>
#    include <mach-o/dyld.h>
#    include <mach-o/loader.h>
#    include <mach-o/nlist.h>
#    include <mach/mach.h>
#    include <mach/mach_error.h>
#    include <mach/mach_time.h>
#    include <mach/mach_vm.h>
#    include <mach/thread_policy.h>
#    include <mutex>
#    include <pthread.h>
#    include <sys/stat.h>
#    include <sys/sysctl.h>
#    include <thread>
#    include <unistd.h>

#    include "Detail/JsonEscape.hpp"
#endif

WAGGLE_NAMESPACE_BEGIN

namespace sampling {

auto ClockPair::now() -> ClockPair {
    // The tick count between two reads of the other clock, against their midpoint. A thread
    // preempted between the reads would pair instants milliseconds apart, so the closest of a few
    // tries is kept, and a close one ends the search.
    ClockPair best{};
    auto      best_gap = std::chrono::steady_clock::duration::max();
    for (int attempt = 0; attempt < 8; ++attempt) {
        auto const before = std::chrono::steady_clock::now();
        auto const ticks  = TickClock::now();
        auto const after  = std::chrono::steady_clock::now();
        if (after - before < best_gap) {
            best_gap       = after - before;
            auto const mid = before + (after - before) / 2;
            best = {.ticks = ticks,
                    .ns    = static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::nanoseconds>(mid.time_since_epoch()).count())};
        }
        if (best_gap < std::chrono::microseconds(1)) {
            break;
        }
    }
    return best;
}

auto CodeIndex::caller_of(Sample const &sample) -> Caller {
    if (sample.chain_size < 2 || has_lines(sample.chain[0])) {
        return {};
    }
    for (uint32_t i = 1; i < sample.chain_size; ++i) {
        if (has_lines(sample.chain[i])) {
            // Return addresses point past their call, often at the next line's code: one less is
            // inside the call. The leaf is the sample's own address, already inside its instruction.
            return {.caller = sample.chain[i] - 1, .callee = i == 1 ? sample.chain[0] : sample.chain[i - 1] - 1};
        }
    }
    return {};
}

auto monotonic_to_ticks(uint64_t ns, ClockPair const &anchor) -> uint64_t {
    auto const delta = static_cast<double>(static_cast<int64_t>(ns - anchor.ns)) / TickClock::instance().ns_per_tick;
    return anchor.ticks + static_cast<uint64_t>(std::llround(delta));
}

namespace {

// The records a ring holds, as linux/perf_event.h lays them out, spelled here so the parser builds
// and is tested everywhere. A ring opened with PERF_SAMPLE_IDENTIFIER | PERF_SAMPLE_IP |
// PERF_SAMPLE_TID | PERF_SAMPLE_TIME, and sample_id_all, which ends other records with the last two
// and the event's id.
struct RecordHeader {
    uint32_t type;
    uint16_t misc;
    uint16_t size;
};

constexpr uint32_t kRecordLost   = 2;  // PERF_RECORD_LOST
constexpr uint32_t kRecordSample = 9;  // PERF_RECORD_SAMPLE
constexpr uint32_t kRecordSwitch = 14; // PERF_RECORD_SWITCH

constexpr uint16_t kSwitchOut        = 1U << 13; // PERF_RECORD_MISC_SWITCH_OUT: left the core, not came back
constexpr uint16_t kSwitchOutPreempt = 1U << 14; // PERF_RECORD_MISC_SWITCH_OUT_PREEMPT

struct SampleRecord {
    RecordHeader header;
    uint64_t     id;
    uint64_t     ip;
    uint32_t     pid;
    uint32_t     tid;
    uint64_t     time;
};

struct LostRecord {
    RecordHeader header;
    uint64_t     id;
    uint64_t     lost;
};

struct SwitchRecord {
    RecordHeader header;
    uint32_t     pid;
    uint32_t     tid;
    uint64_t     time;
};

} // namespace

auto parse_record(void const *bytes, std::size_t size, Sample &sample, uint64_t &event, uint64_t &lost) -> Record {
    RecordHeader header{};
    if (size < sizeof(header)) {
        return Record::Malformed;
    }
    std::memcpy(&header, bytes, sizeof(header));
    switch (header.type) {
    case kRecordSample: {
        if (size < sizeof(SampleRecord)) {
            return Record::Malformed;
        }
        SampleRecord record{};
        std::memcpy(&record, bytes, sizeof(record));
        event  = record.id;
        sample = {.time_ns = record.time, .ip = record.ip, .tid = record.tid};
        // With PERF_SAMPLE_CALLCHAIN, the frame count and the frames follow. The kernel marks where
        // each context's frames begin (PERF_CONTEXT_USER, ...) with values in the top 4095.
        if (size >= sizeof(SampleRecord) + sizeof(uint64_t)) {
            auto const *at = static_cast<unsigned char const *>(bytes) + sizeof(SampleRecord);
            uint64_t    nr = 0;
            std::memcpy(&nr, at, sizeof(nr));
            nr                               = std::min<uint64_t>(nr, (size - sizeof(SampleRecord) - sizeof(nr)) / sizeof(uint64_t));
            constexpr uint64_t kFirstContext = ~uint64_t{4095} + 1; // PERF_CONTEXT_MAX, -4095
            for (uint64_t i = 0; i < nr && sample.chain_size < kMaxChain; ++i) {
                uint64_t frame = 0;
                std::memcpy(&frame, at + sizeof(nr) + i * sizeof(frame), sizeof(frame));
                if (frame < kFirstContext) {
                    sample.chain[sample.chain_size++] = frame;
                }
            }
        }
        return Record::Sample;
    }
    case kRecordLost: {
        if (size < sizeof(LostRecord)) {
            return Record::Malformed;
        }
        LostRecord record{};
        std::memcpy(&record, bytes, sizeof(record));
        lost += record.lost;
        return Record::Lost;
    }
    case kRecordSwitch: {
        if (size < sizeof(SwitchRecord)) {
            return Record::Malformed;
        }
        SwitchRecord record{};
        std::memcpy(&record, bytes, sizeof(record));
        sample = {.time_ns = record.time, .ip = 0, .tid = record.tid};
        if ((header.misc & kSwitchOut) == 0) {
            return Record::Resumed;
        }
        return (header.misc & kSwitchOutPreempt) != 0 ? Record::Preempted : Record::Blocked;
    }
    default:
        return Record::Other;
    }
}

void SwitchWaits::place(Sample const &where) {
    _next   = where;
    _placed = true;
}

void SwitchWaits::left(uint32_t tid, uint64_t time_ns) {
    _wait       = _placed ? _next : Sample{};
    _wait.tid   = tid;
    _counted_to = time_ns;
    _waiting    = true;
    _looked_at  = false;
    _placed     = false;
}

auto SwitchWaits::so_far(uint64_t time_ns, Sample &sample) -> bool {
    if (!_waiting) {
        return false;
    }
    // Below zero when the thread got its core back just before the time last counted to, which its
    // record told only afterwards: the next wait makes up for it.
    _left_over += static_cast<int64_t>(time_ns - _counted_to);
    int64_t const looks = _left_over > 0 ? _left_over / _period : 0;
    _left_over -= looks * _period;
    sample         = _wait;
    sample.time_ns = _counted_to; // in the wait for certain, and so in the zone that waits
    sample.blocked = static_cast<uint32_t>(looks);
    _counted_to    = time_ns;
    return looks > 0;
}

auto SwitchWaits::resumed(uint64_t time_ns, Sample &sample) -> bool {
    bool const any = so_far(time_ns, sample);
    forget();
    return any;
}

void SwitchWaits::forget() {
    _waiting = false;
    _placed  = false;
}

void SwitchWaits::in_call(int32_t call, uint64_t ip) {
    _looked_at = true;
    _wait.call = call;
    if (_wait.ip == 0) {
        _wait.ip = ip;
    }
}

#if defined(__linux__)

static_assert(sizeof(RecordHeader) == sizeof(perf_event_header));

namespace {

struct Module {
    std::string                                  path;
    std::string                                  build_id;
    uintptr_t                                    base{0};
    int64_t                                      size{0};     ///< of the file, for one without a build id
    int64_t                                      mtime_ns{0}; ///< likewise
    std::vector<std::pair<uintptr_t, uintptr_t>> ranges;
};

/// The GNU build id in the note segment at @p notes, @p size bytes long and aligned to @p align.
auto build_id_in(unsigned char const *notes, std::size_t size, std::size_t align) -> std::string {
    auto const  padded = [align](std::size_t n) { return (n + align - 1) / align * align; };
    std::size_t at     = 0;
    while (at + sizeof(ElfW(Nhdr)) <= size) {
        ElfW(Nhdr) note{};
        std::memcpy(&note, notes + at, sizeof(note));
        std::size_t const name = at + sizeof(note);
        std::size_t const desc = name + padded(note.n_namesz);
        if (desc + note.n_descsz > size) {
            break;
        }
        if (note.n_type == NT_GNU_BUILD_ID && note.n_namesz == 4 && std::memcmp(notes + name, "GNU", 4) == 0) {
            std::string hex;
            for (std::size_t i = 0; i < note.n_descsz; ++i) {
                hex += fmt::format("{:02x}", notes[desc + i]);
            }
            return hex;
        }
        at = desc + padded(note.n_descsz);
    }
    return {};
}

auto add_module(dl_phdr_info *info, std::size_t /*size*/, void *data) -> int {
    auto  &modules = *static_cast<std::vector<Module> *>(data);
    Module module{.path = info->dlpi_name != nullptr ? info->dlpi_name : "", .build_id = {}, .base = info->dlpi_addr};
    // The loader names every object but the executable, which comes first.
    if (module.path.empty() && modules.empty()) {
        module.path = executable_path();
    }
    for (ElfW(Half) i = 0; i < info->dlpi_phnum; ++i) {
        ElfW(Phdr) const &phdr  = info->dlpi_phdr[i];
        auto const        start = info->dlpi_addr + phdr.p_vaddr;
        if (phdr.p_type == PT_LOAD && (phdr.p_flags & PF_X) != 0) {
            module.ranges.emplace_back(start, start + phdr.p_memsz);
        } else if (phdr.p_type == PT_NOTE && module.build_id.empty()) {
            module.build_id = build_id_in(reinterpret_cast<unsigned char const *>(start), phdr.p_memsz, phdr.p_align == 8 ? 8 : 4);
        }
    }
    // Many toolchains link no build id (conda-forge's among them): the file's size and time then
    // tell a rebuilt file from the one that ran, as long as it was not rebuilt while running.
    if (struct stat st{}; module.build_id.empty() && stat(module.path.c_str(), &st) == 0) {
        module.size     = st.st_size;
        module.mtime_ns = int64_t{st.st_mtim.tv_sec} * 1'000'000'000 + st.st_mtim.tv_nsec;
    }
    if (!module.ranges.empty()) {
        modules.push_back(std::move(module));
    }
    return 0;
}

/// Whether the ELF file at @p path has a .debug_line section: whether it was built with line
/// information. Read with pread, the section headers and their names only.
auto file_has_lines(std::string const &path) -> bool {
    int const fd = open(path.c_str(), O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return false;
    }
    bool found = false;
    ElfW(Ehdr) ehdr{};
    if (pread(fd, &ehdr, sizeof(ehdr), 0) == sizeof(ehdr) && std::memcmp(ehdr.e_ident, ELFMAG, SELFMAG) == 0 &&
        ehdr.e_shentsize == sizeof(ElfW(Shdr)) && ehdr.e_shstrndx < ehdr.e_shnum) {
        std::vector<ElfW(Shdr)> sections(ehdr.e_shnum);
        auto const              bytes = static_cast<ssize_t>(sections.size() * sizeof(ElfW(Shdr)));
        if (pread(fd, sections.data(), static_cast<size_t>(bytes), static_cast<off_t>(ehdr.e_shoff)) == bytes) {
            ElfW(Shdr) const &names = sections[ehdr.e_shstrndx];
            std::string       text(names.sh_size, '\0');
            if (pread(fd, text.data(), text.size(), static_cast<off_t>(names.sh_offset)) == static_cast<ssize_t>(text.size())) {
                for (auto const &section : sections) {
                    if (section.sh_name < text.size() && std::strcmp(text.c_str() + section.sh_name, ".debug_line") == 0) {
                        found = section.sh_size > 0;
                        break;
                    }
                }
            }
        }
    }
    close(fd);
    return found;
}

} // namespace

void CodeIndex::list_modules() {
    std::vector<Module> modules;
    dl_iterate_phdr(&add_module, &modules);
    _ranges.clear();
    for (auto const &module : modules) {
        auto [entry, added] = _lines_of_file.try_emplace(module.path, false);
        if (added) {
            entry->second = module.path.starts_with('/') && file_has_lines(module.path);
        }
        for (auto const &[start, end] : module.ranges) {
            _ranges.push_back({.start = start, .end = end, .lines = entry->second});
        }
    }
    std::ranges::sort(_ranges, {}, &Range::start);
    _listed_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
}

auto CodeIndex::has_lines(uint64_t address) -> bool {
    auto const find = [&] {
        auto it = std::ranges::upper_bound(_ranges, address, {}, &Range::start);
        return it == _ranges.begin() || address >= std::prev(it)->end ? nullptr : &*std::prev(it);
    };
    Range const *range = find();
    if (range == nullptr) {
        // A library loaded since the modules were listed: list them again, at most once a second.
        auto const now = std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
        if (_listed_ns == 0 || now - _listed_ns >= 1'000'000'000) {
            list_modules();
            range = find();
        }
    }
    return range != nullptr && range->lines;
}

auto CodeIndex::waits_in(Sample const &sample) -> std::optional<uint64_t> {
    auto const named = [&](uint64_t address) {
        auto [entry, added] = _named.try_emplace(address, false);
        if (added) {
            auto const functions = functions_holding({address});
            // syscall() makes any call there is, so its name says nothing.
            entry->second = !functions.empty() && functions.front().name != "syscall";
        }
        return entry->second;
    };
    if (sample.ip != 0 && named(sample.ip)) {
        return sample.ip;
    }
    for (uint32_t i = 1; i < sample.chain_size && !has_lines(sample.chain[i]); ++i) {
        if (named(sample.chain[i] - 1)) { // inside the call, as in caller_of
            return sample.chain[i] - 1;
        }
    }
    return std::nullopt;
}

auto call_name(int32_t call) -> std::string {
    // Those a thread waits in; which of them there are differs between processors.
    static std::unordered_map<int32_t, char const *> const names{
        {SYS_futex, "futex"},
        {SYS_nanosleep, "nanosleep"},
        {SYS_clock_nanosleep, "clock_nanosleep"},
        {SYS_read, "read"},
        {SYS_readv, "readv"},
        {SYS_pread64, "pread64"},
        {SYS_preadv, "preadv"},
        {SYS_write, "write"},
        {SYS_writev, "writev"},
        {SYS_pwrite64, "pwrite64"},
        {SYS_pwritev, "pwritev"},
        {SYS_openat, "openat"},
        {SYS_close, "close"},
        {SYS_fsync, "fsync"},
        {SYS_fdatasync, "fdatasync"},
        {SYS_msync, "msync"},
        {SYS_ftruncate, "ftruncate"},
        {SYS_fcntl, "fcntl"},
        {SYS_flock, "flock"},
        {SYS_sendfile, "sendfile"},
        {SYS_recvfrom, "recvfrom"},
        {SYS_recvmsg, "recvmsg"},
        {SYS_sendto, "sendto"},
        {SYS_sendmsg, "sendmsg"},
        {SYS_connect, "connect"},
        {SYS_accept, "accept"},
        {SYS_accept4, "accept4"},
        {SYS_ppoll, "ppoll"},
        {SYS_pselect6, "pselect6"},
        {SYS_epoll_pwait, "epoll_pwait"},
#    ifdef SYS_poll
        {SYS_poll, "poll"},
#    endif
#    ifdef SYS_select
        {SYS_select, "select"},
#    endif
#    ifdef SYS_epoll_wait
        {SYS_epoll_wait, "epoll_wait"},
#    endif
#    ifdef SYS_open
        {SYS_open, "open"},
#    endif
        {SYS_rt_sigtimedwait, "rt_sigtimedwait"},
        {SYS_rt_sigsuspend, "rt_sigsuspend"},
        {SYS_wait4, "wait4"},
        {SYS_waitid, "waitid"},
    };
    if (call == kLockCall) {
        return "futex lock";
    }
    auto const it = names.find(call);
    return it != names.end() ? it->second : fmt::format("syscall {}", call);
}

auto machine_json() -> std::string {
    std::string   model = "unknown";
    std::ifstream cpuinfo("/proc/cpuinfo");
    for (std::string line; std::getline(cpuinfo, line);) {
        if (line.rfind("model name", 0) == 0 && line.find(':') != std::string::npos) {
            model = line.substr(std::min(line.size(), line.find(':') + 2));
            break;
        }
    }
    std::unordered_set<std::string> sockets;
    long const                      online = sysconf(_SC_NPROCESSORS_CONF);
    for (long cpu = 0; cpu < online; ++cpu) {
        std::string   id;
        std::ifstream in(fmt::format("/sys/devices/system/cpu/cpu{}/topology/physical_package_id", cpu));
        if (in >> id) {
            sockets.insert(id);
        }
    }
    char host[256] = {}; // NOLINT(modernize-avoid-c-arrays)
    gethostname(host, sizeof(host) - 1);
    return fmt::format(R"({{"host": "{}", "cpu": "{}", "sockets": {}, "cpus": {}}})", detail::json_escape(host), detail::json_escape(model),
                       std::max<size_t>(1, sockets.size()), online);
}

auto module_map_json() -> std::string {
    std::vector<Module> modules;
    dl_iterate_phdr(&add_module, &modules);
    std::string out = "[";
    for (auto const &module : modules) {
        out += fmt::format(R"({}{{"path": "{}", "build_id": "{}", "size": {}, "mtime_ns": {}, "base": "0x{:x}", "ranges": [)",
                           out.size() > 1 ? ", " : "", detail::json_escape(module.path), module.build_id, module.size, module.mtime_ns,
                           module.base);
        for (std::size_t i = 0; i < module.ranges.size(); ++i) {
            out += fmt::format(R"({}["0x{:x}", "0x{:x}"])", i > 0 ? ", " : "", module.ranges[i].first, module.ranges[i].second);
        }
        out += "]}";
    }
    return out + "]";
}

namespace {

/// Bytes of samples each thread's ring holds: about 2 s of samples at the default rate, or some 250
/// waits with the places they are in, which the consumer reads every 10 ms or sooner.
constexpr std::size_t kRingBytes = 64 * 1024;

/// What every sample holds. The identifier comes first and says which event the sample is from.
constexpr uint64_t kSampleType = PERF_SAMPLE_IDENTIFIER | PERF_SAMPLE_IP | PERF_SAMPLE_TID | PERF_SAMPLE_TIME;

auto perf_event_open(perf_event_attr *attr, pid_t pid, int cpu, int group_fd, unsigned long flags) -> int {
    return static_cast<int>(syscall(__NR_perf_event_open, attr, pid, cpu, group_fd, flags));
}

/// Sets perf_event_attr::sample_max_stack, which Linux 4.8 added. Older kernel headers, such as the
/// 3.10 ones in conda-forge's glibc 2.17 sysroot, call those bytes __reserved_3; the kernel reads the
/// field at the same offset, right after aux_watermark, whatever headers the build had.
template <typename Attr>
void set_sample_max_stack(Attr &attr, uint16_t frames) {
    if constexpr (requires { attr.sample_max_stack; }) {
        attr.sample_max_stack = frames;
    } else {
        std::memcpy(reinterpret_cast<char *>(&attr) + offsetof(Attr, aux_watermark) + sizeof(attr.aux_watermark), &frames, sizeof(frames));
    }
}

/// Sets perf_event_attr::context_switch, which Linux 4.3 added, as @ref set_sample_max_stack does: in
/// older headers it is among the reserved bits after use_clockid.
template <typename Attr>
void set_context_switch(Attr &attr) {
    if constexpr (requires { attr.context_switch; }) {
        attr.context_switch = 1;
    } else {
        constexpr std::size_t kFlags = offsetof(Attr, read_format) + sizeof(attr.read_format);
        uint64_t              flags  = 0;
        std::memcpy(&flags, reinterpret_cast<char const *>(&attr) + kFlags, sizeof(flags));
        flags |= uint64_t{1} << 26; // the lowest bit first, as on every processor Waggle runs on
        std::memcpy(reinterpret_cast<char *>(&attr) + kFlags, &flags, sizeof(flags));
    }
}

/// steady_clock's time now, which is CLOCK_MONOTONIC, the clock records are stamped with.
auto steady_ns() -> uint64_t {
    return static_cast<uint64_t>(
        std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now().time_since_epoch()).count());
}

/// What /proc says a thread of this process is doing.
struct Doing {
    enum class What : std::uint8_t { Ended, Running, Blocked } what{What::Ended};
    int32_t  call{kNoCall}; ///< the system call it is blocked in; none for a page not yet in memory
    uint64_t ip{0};         ///< where it goes on in user space
};

auto doing(uint32_t tid) -> Doing {
    int const fd = open(fmt::format("/proc/self/task/{}/syscall", tid).c_str(), O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return {};
    }
    // "running", or the call's number, its six arguments, the stack pointer and the program counter;
    // outside a call, -1 and the last two.
    char       text[256]{}; // NOLINT(modernize-avoid-c-arrays)
    auto const n = ::read(fd, text, sizeof(text) - 1);
    close(fd);
    if (n <= 0) {
        return {};
    }
    char       *end  = nullptr;
    long const  call = std::strtol(text, &end, 10);
    char const *last = std::strrchr(text, ' ');
    if (end == text || last == nullptr) {
        return {.what = Doing::What::Running};
    }
    Doing found{
        .what = Doing::What::Blocked, .call = call < 0 ? kNoCall : static_cast<int32_t>(call), .ip = std::strtoull(last + 1, nullptr, 16)};
    if (call == SYS_futex) {
        // glibc waits for a mutex while it holds 2, "locked with waiters", and with FUTEX_WAIT (0, or
        // 128 for one of this process); its other waits are FUTEX_WAIT_BITSET.
        std::strtoull(end, &end, 16); // the address
        uint64_t const operation = std::strtoull(end, &end, 16);
        uint64_t const value     = std::strtoull(end, &end, 16);
        if ((operation & 127) == 0 && value == 2) {
            found.call = kLockCall;
        }
    }
    return found;
}

/// The process's threads now.
auto task_ids() -> std::vector<uint32_t> {
    std::vector<uint32_t> ids;
    DIR                  *dir = opendir("/proc/self/task");
    if (dir == nullptr) {
        return ids;
    }
    while (dirent const *entry = readdir(dir)) { // NOLINT(concurrency-mt-unsafe): the consumer's own DIR
        char *end = nullptr;
        auto  id  = std::strtoul(entry->d_name, &end, 10);
        if (end != entry->d_name && *end == '\0') {
            ids.push_back(static_cast<uint32_t>(id));
        }
    }
    closedir(dir);
    return ids;
}

/// Why the ring's mmap failed: past the memory perf lets a user lock, or something else.
auto mmap_refusal(int error) -> std::string {
    if (error == EPERM || error == ENOMEM) {
        return fmt::format("the sampling ring could not be mapped ({}): a user may lock only kernel.perf_event_mlock_kb of perf "
                           "rings, shared by every process of theirs",
                           std::strerror(error));
    }
    return fmt::format("the sampling ring could not be mapped: {}", std::strerror(error));
}

/// The largest rate the kernel takes, which it may have lowered after slow sampling interrupts.
auto max_rate() -> uint64_t {
    uint64_t rate = 0;
    std::ifstream("/proc/sys/kernel/perf_event_max_sample_rate") >> rate;
    return rate;
}

} // namespace

struct Sampler::Thread {};

struct Sampler::Ring {
    int         fd{-1};
    void       *base{MAP_FAILED};
    std::size_t length{0};
    uint32_t    tid{0};
    int         places_fd{-1}; ///< the event that samples each context switch, writing to this ring too
    uint64_t    places_id{0};  ///< its id, which its samples carry
    SwitchWaits waits;

    explicit Ring(uint64_t period_ns) : waits(period_ns) {}
    Ring(Ring const &)            = delete;
    Ring &operator=(Ring const &) = delete;
    ~Ring() {
        if (places_fd >= 0) {
            ::close(places_fd);
        }
        if (base != MAP_FAILED) {
            munmap(base, length);
        }
        if (fd >= 0) {
            ::close(fd);
        }
    }
};

Sampler::Sampler() = default;

Sampler::~Sampler() = default;

auto Sampler::start(uint64_t rate_hz, bool callchain, bool blocked) -> bool {
    _rings.clear();
    _refused.clear();
    _refused_count = 0;
    _lost          = 0;
    _why_not.clear();
    _blocked_note.clear();
    _blocked   = blocked;
    _places    = true;
    _hardware  = true;
    _rate      = rate_hz;
    _callchain = callchain;
    _running   = false;
    if (rate_hz == 0) {
        _why_not = "sampling_rate must be at least 1";
        return false;
    }
    if (auto const most = max_rate(); most > 0 && rate_hz > most) {
        _why_not = fmt::format("sampling_rate {} is above kernel.perf_event_max_sample_rate, {}", rate_hz, most);
        return false;
    }
    for (uint32_t const tid : task_ids()) {
        if (!_excluded.contains(tid)) {
            open_thread(tid);
        }
    }
    _running = !_rings.empty();
    return _running;
}

void Sampler::stop(Sink const &sink) {
    drain(sink);
    _rings.clear();
    _running = false;
}

void Sampler::exclude(uint32_t tid) {
    _excluded.insert(tid);
    _rings.erase(tid);
}

auto Sampler::open_thread(uint32_t tid) -> bool {
    perf_event_attr attr{};
    attr.size                     = sizeof(attr);
    attr.type                     = _hardware ? PERF_TYPE_HARDWARE : PERF_TYPE_SOFTWARE;
    attr.config                   = _hardware ? uint64_t{PERF_COUNT_HW_CPU_CYCLES} : uint64_t{PERF_COUNT_SW_CPU_CLOCK};
    attr.freq                     = 1;
    attr.sample_freq              = _rate;
    attr.sample_type              = kSampleType | (_callchain ? PERF_SAMPLE_CALLCHAIN : 0);
    attr.sample_id_all            = 1;
    attr.exclude_kernel           = 1; // user space only, which kernel.perf_event_paranoid 2 allows
    attr.exclude_hv               = 1;
    attr.exclude_callchain_kernel = 1;
    attr.use_clockid              = 1; // the clock zones are on, so every sample finds its zone
    attr.clockid                  = CLOCK_MONOTONIC;
    set_sample_max_stack(attr, static_cast<uint16_t>(_callchain ? kMaxChain : 0)); // user frames, from frame pointers

    perf_event_attr const without_switches = attr;
    if (_blocked) {
        set_context_switch(attr);
    }

    int fd = perf_event_open(&attr, static_cast<pid_t>(tid), -1, -1, PERF_FLAG_FD_CLOEXEC);
    if (fd < 0 && _blocked && errno == EINVAL) {
        // Only a kernel that does not know the bit refuses it.
        attr = without_switches;
        fd   = perf_event_open(&attr, static_cast<pid_t>(tid), -1, -1, PERF_FLAG_FD_CLOEXEC);
        if (fd >= 0) {
            _blocked      = false;
            _blocked_note = "the time threads are blocked needs Linux 4.3 or later";
        }
    }
    if (fd < 0 && _hardware && (errno == ENOENT || errno == EOPNOTSUPP || errno == ENODEV)) {
        // No PMU, as on many virtual machines: the software clock samples by time on the CPU too.
        _hardware   = false;
        attr.type   = PERF_TYPE_SOFTWARE;
        attr.config = PERF_COUNT_SW_CPU_CLOCK;
        fd          = perf_event_open(&attr, static_cast<pid_t>(tid), -1, -1, PERF_FLAG_FD_CLOEXEC);
    }
    if (fd < 0) {
        // A thread that ended since the scan is not a refusal.
        if (errno != ESRCH) {
            _why_not = perf_refusal(errno);
            ++_refused_count;
        }
        _refused.insert(tid);
        return false;
    }

    auto ring = std::make_unique<Ring>(1'000'000'000 / _rate);
    ring->fd  = fd;
    ring->tid = tid;
    // One page of metadata, then a power-of-two number of pages of samples.
    auto const page = static_cast<std::size_t>(sysconf(_SC_PAGESIZE));
    ring->length    = page * (1 + std::max<std::size_t>(1, kRingBytes / page));
    ring->base      = mmap(nullptr, ring->length, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (ring->base == MAP_FAILED) {
        _why_not = mmap_refusal(errno);
        ++_refused_count;
        _refused.insert(tid);
        return false;
    }
    if (_blocked) {
        open_places(tid, *ring);
        // A thread that is blocked already wrote no record of leaving its core.
        uint64_t const now = steady_ns();
        if (Doing const found = doing(tid); found.what == Doing::What::Blocked) {
            ring->waits.left(tid, now);
            ring->waits.in_call(found.call, found.ip);
        }
    }
    _rings[tid] = std::move(ring);
    return true;
}

void Sampler::open_places(uint32_t tid, Ring &ring) {
    if (!_places) {
        return;
    }
    perf_event_attr attr{};
    attr.size          = sizeof(attr);
    attr.type          = PERF_TYPE_SOFTWARE;
    attr.config        = PERF_COUNT_SW_CONTEXT_SWITCHES;
    attr.sample_period = 1;
    attr.sample_type   = kSampleType | PERF_SAMPLE_CALLCHAIN;
    attr.sample_id_all = 1;
    // A switch happens in the kernel, so an event kept out of it would never fire; the chain is the
    // program's alone.
    attr.exclude_callchain_kernel = 1;
    attr.use_clockid              = 1;
    attr.clockid                  = CLOCK_MONOTONIC;
    set_sample_max_stack(attr, static_cast<uint16_t>(kMaxChain));
    // In the first event's group: before Linux 6.2 a software event alone could not write to the ring
    // of a hardware one.
    int const fd = perf_event_open(&attr, static_cast<pid_t>(tid), -1, ring.fd, PERF_FLAG_FD_CLOEXEC);
    if (fd >= 0 && ioctl(fd, PERF_EVENT_IOC_ID, &ring.places_id) == 0 && ioctl(fd, PERF_EVENT_IOC_SET_OUTPUT, ring.fd) == 0) {
        ring.places_fd = fd;
        return;
    }
    int const error = errno;
    if (fd >= 0) {
        ::close(fd);
    }
    if (error == ESRCH) {
        return; // the thread ended
    }
    _places = false;
    if (error == EACCES || error == EPERM) {
        std::string level = "unknown";
        std::ifstream("/proc/sys/kernel/perf_event_paranoid") >> level;
        _blocked_note = fmt::format("the lines where threads wait need kernel.perf_event_paranoid at 1 or lower (it is {}): "
                                    "sysctl kernel.perf_event_paranoid=1",
                                    level);
    } else {
        _blocked_note = fmt::format("the lines where threads wait could not be had: {}", std::strerror(error));
    }
}

void Sampler::rescan(Sink const &sink) {
    if (!_running) {
        return;
    }
    auto const                         ids = task_ids();
    std::unordered_set<uint32_t> const live(ids.begin(), ids.end());
    for (auto it = _rings.begin(); it != _rings.end();) {
        if (!live.contains(it->first)) {
            drain_ring(*it->second, sink);
            it = _rings.erase(it);
        } else {
            ++it;
        }
    }
    std::erase_if(_refused, [&](uint32_t tid) { return !live.contains(tid); });
    for (uint32_t const tid : ids) {
        if (!_rings.contains(tid) && !_refused.contains(tid) && !_excluded.contains(tid)) {
            open_thread(tid);
        }
    }
}

void Sampler::drain(Sink const &sink) {
    for (auto &[tid, ring] : _rings) {
        drain_ring(*ring, sink);
    }
}

void Sampler::drain_ring(Ring &ring, Sink const &sink) {
    // Before the ring is read: a thread that had its core back by now has written so.
    uint64_t const now  = steady_ns();
    auto          *meta = static_cast<perf_event_mmap_page *>(ring.base);
    auto          *data = static_cast<unsigned char *>(ring.base) + meta->data_offset;
    auto           size = meta->data_size;
    // The kernel writes up to data_head, then the reader frees up to data_tail: the acquire pairs
    // with the kernel's store of data_head, the release keeps the reads before the tail moves.
    uint64_t const head = __atomic_load_n(&meta->data_head, __ATOMIC_ACQUIRE);
    uint64_t       tail = meta->data_tail;
    // A record can wrap past the ring's end, so each is copied out whole before it is read.
    auto const copy_out = [&](uint64_t at, void *into, std::size_t n) {
        auto const offset = static_cast<std::size_t>(at % size);
        auto const first  = std::min<std::size_t>(n, size - offset);
        std::memcpy(into, data + offset, first);
        std::memcpy(static_cast<unsigned char *>(into) + first, data, n - first);
    };
    while (tail < head) {
        perf_event_header header{};
        copy_out(tail, &header, sizeof(header));
        if (header.size < sizeof(header) || header.size > head - tail) {
            tail = head; // the ring is not what it should be: skip what it holds rather than misread it
            break;
        }
        _record.resize(header.size);
        copy_out(tail, _record.data(), header.size);
        Sample   sample{};
        uint64_t event = 0;
        switch (parse_record(_record.data(), _record.size(), sample, event, _lost)) {
        case Record::Sample:
            if (ring.places_fd < 0 || event != ring.places_id) {
                sink(sample);
                break;
            }
            // Its own address is the kernel's: where the thread is in the program is the chain's first.
            sample.ip = sample.chain_size > 0 ? sample.chain[0] : 0;
            if (!_callchain) {
                sample.chain_size = 0;
            }
            ring.waits.place(sample);
            break;
        case Record::Blocked:
            ring.waits.left(sample.tid, sample.time_ns);
            break;
        case Record::Resumed:
            if (Sample wait; ring.waits.resumed(sample.time_ns, wait)) {
                sink(wait);
            }
            break;
        case Record::Preempted:
        case Record::Lost:
            ring.waits.forget();
            break;
        case Record::Other:
        case Record::Malformed:
            break;
        }
        tail += header.size;
    }
    __atomic_store_n(&meta->data_tail, tail, __ATOMIC_RELEASE);

    // A wait under way is handed over for what it has lasted: its zone may be closed by the time it
    // is over and the next pass reads that.
    if (!ring.waits.waiting()) {
        return;
    }
    if (!ring.waits.looked_at()) {
        Doing const found = doing(ring.tid);
        if (found.what == Doing::What::Ended) {
            ring.waits.forget();
            return;
        }
        // What was read is this wait's only if the thread has not had its core since.
        if (found.what == Doing::What::Running || __atomic_load_n(&meta->data_head, __ATOMIC_ACQUIRE) != head) {
            return;
        }
        ring.waits.in_call(found.call, found.ip);
    }
    if (Sample wait; ring.waits.so_far(now, wait)) {
        sink(wait);
    }
}

auto Sampler::event() const -> std::string {
    return _hardware ? "cycles" : "cpu-clock";
}

auto Sampler::threads() const -> std::size_t {
    return _rings.size();
}

auto Sampler::refused() const -> uint64_t {
    return _refused_count;
}

auto Sampler::lost() const -> uint64_t {
    return _lost;
}

#elif defined(__APPLE__)

namespace {

/// Set in a dylib's header when dyld loaded it from the shared cache (mach-o/loader.h's
/// MH_DYLIB_IN_CACHE, which older SDKs lack).
constexpr uint32_t kDylibInCache = 0x8000'0000;

/// N_OSO, a debug-map entry naming an object file whose DWARF the linker left behind.
constexpr uint8_t kStabObjectFile = 0x66;

struct Module {
    std::string                                  path;
    std::string                                  uuid;     ///< LC_UUID in hexadecimal, empty if none
    char const                                  *arch{""}; ///< the slice that was loaded, as atos names it
    uintptr_t                                    slide{0}; ///< runtime address less file address
    uintptr_t                                    header{0};
    bool                                         shared_cache{false};
    bool                                         debug_map{false}; ///< has N_OSO entries
    std::vector<std::pair<uintptr_t, uintptr_t>> ranges;
};

/// Whether an image's symbol table, as mapped, holds a debug map. Read from
/// memory: __LINKEDIT is mapped, so no file is opened and a universal file needs no slice picked.
auto has_debug_map(uintptr_t slide, symtab_command const &symtab, segment_command_64 const &linkedit) -> bool {
    auto const base    = static_cast<uintptr_t>(linkedit.vmaddr) + slide - static_cast<uintptr_t>(linkedit.fileoff);
    auto const symbols = reinterpret_cast<nlist_64 const *>(base + symtab.symoff);
    for (uint32_t i = 0; i < symtab.nsyms; ++i) {
        if (symbols[i].n_type == kStabObjectFile) {
            return true;
        }
    }
    return false;
}

/// The name atos has for the slice @p header is of; empty for one it does not know. A library in the
/// shared cache is laid out differently for each, and arm64 programs run its arm64e slice.
auto arch_name(mach_header_64 const &header) -> char const * {
    auto const subtype = header.cpusubtype & ~static_cast<cpu_subtype_t>(CPU_SUBTYPE_MASK);
    if (header.cputype == CPU_TYPE_ARM64) {
        return subtype == CPU_SUBTYPE_ARM64E ? "arm64e" : "arm64";
    }
    if (header.cputype == CPU_TYPE_X86_64) {
        return subtype == CPU_SUBTYPE_X86_64_H ? "x86_64h" : "x86_64";
    }
    return "";
}

/// The images dyld has loaded now, with their executable segments.
auto loaded_modules(bool want_debug_map) -> std::vector<Module> {
    std::vector<Module> modules;
    uint32_t const      count = _dyld_image_count();
    for (uint32_t i = 0; i < count; ++i) {
        auto const *header = reinterpret_cast<mach_header_64 const *>(_dyld_get_image_header(i));
        char const *name   = _dyld_get_image_name(i);
        if (header == nullptr || name == nullptr || header->magic != MH_MAGIC_64) {
            continue;
        }
        Module                    module{.path         = name,
                                         .arch         = arch_name(*header),
                                         .slide        = static_cast<uintptr_t>(_dyld_get_image_vmaddr_slide(i)),
                                         .header       = reinterpret_cast<uintptr_t>(header),
                                         .shared_cache = (header->flags & kDylibInCache) != 0};
        symtab_command const     *symtab   = nullptr;
        segment_command_64 const *linkedit = nullptr;
        auto const               *command  = reinterpret_cast<load_command const *>(header + 1);
        for (uint32_t c = 0; c < header->ncmds; ++c) {
            if (command->cmd == LC_SEGMENT_64) {
                auto const *segment = reinterpret_cast<segment_command_64 const *>(command);
                if ((segment->initprot & VM_PROT_EXECUTE) != 0 && segment->vmsize > 0) {
                    auto const start = static_cast<uintptr_t>(segment->vmaddr) + module.slide;
                    module.ranges.emplace_back(start, start + segment->vmsize);
                }
                if (std::strncmp(segment->segname, SEG_LINKEDIT, sizeof(segment->segname)) == 0) {
                    linkedit = segment;
                }
            } else if (command->cmd == LC_UUID) {
                for (uint8_t const byte : reinterpret_cast<uuid_command const *>(command)->uuid) {
                    module.uuid += fmt::format("{:02x}", byte);
                }
            } else if (command->cmd == LC_SYMTAB) {
                symtab = reinterpret_cast<symtab_command const *>(command);
            }
            command = reinterpret_cast<load_command const *>(reinterpret_cast<char const *>(command) + command->cmdsize);
        }
        // The shared cache's images keep no debug map; their symbol tables are the cache's.
        if (want_debug_map && !module.shared_cache && symtab != nullptr && linkedit != nullptr) {
            module.debug_map = has_debug_map(module.slide, *symtab, *linkedit);
        }
        if (!module.ranges.empty()) {
            modules.push_back(std::move(module));
        }
    }
    return modules;
}

/// Whether @p path has a dSYM bundle beside it, where llvm-symbolizer and atos look for one.
auto has_dsym(std::string const &path) -> bool {
    struct stat st{};
    return stat((path + ".dSYM").c_str(), &st) == 0 && S_ISDIR(st.st_mode);
}

auto sysctl_string(char const *name) -> std::string {
    std::size_t size = 0;
    if (sysctlbyname(name, nullptr, &size, nullptr, 0) != 0 || size == 0) {
        return {};
    }
    std::string value(size, '\0');
    if (sysctlbyname(name, value.data(), &size, nullptr, 0) != 0) {
        return {};
    }
    value.resize(std::strlen(value.c_str()));
    return value;
}

} // namespace

void CodeIndex::list_modules() {
    _ranges.clear();
    for (auto const &module : loaded_modules(true)) {
        // Line information is in a dSYM, or in the object files the debug map names.
        bool const lines = !module.shared_cache && (module.debug_map || has_dsym(module.path));
        for (auto const &[start, end] : module.ranges) {
            _ranges.push_back({.start = start, .end = end, .lines = lines});
        }
    }
    std::ranges::sort(_ranges, {}, &Range::start);
    _listed_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
}

auto CodeIndex::has_lines(uint64_t address) -> bool {
    auto const find = [&] {
        auto it = std::ranges::upper_bound(_ranges, address, {}, &Range::start);
        return it == _ranges.begin() || address >= std::prev(it)->end ? nullptr : &*std::prev(it);
    };
    Range const *range = find();
    if (range == nullptr) {
        // A library loaded since the modules were listed: list them again, at most once a second.
        auto const now = std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
        if (_listed_ns == 0 || now - _listed_ns >= 1'000'000'000) {
            list_modules();
            range = find();
        }
    }
    return range != nullptr && range->lines;
}

auto module_map_json() -> std::string {
    // As on Linux, with the Mach-O UUID for the build id; "image" is where the image's header is
    // mapped, which atos needs (less the slide) to read an image in the dyld shared cache, whose
    // file on disk, if any, is not what ran.
    std::string out = "[";
    for (auto const &module : loaded_modules(false)) {
        out += fmt::format(
            R"({}{{"path": "{}", "build_id": "{}", "arch": "{}", "size": 0, "mtime_ns": 0, "base": "0x{:x}", "image": "0x{:x}", )"
            R"("shared_cache": {}, "ranges": [)",
            out.size() > 1 ? ", " : "", detail::json_escape(module.path), module.uuid, module.arch, module.slide, module.header,
            module.shared_cache ? "true" : "false");
        for (std::size_t i = 0; i < module.ranges.size(); ++i) {
            out += fmt::format(R"({}["0x{:x}", "0x{:x}"])", i > 0 ? ", " : "", module.ranges[i].first, module.ranges[i].second);
        }
        out += "]}";
    }
    return out + "]";
}

auto machine_json() -> std::string {
    std::string model     = sysctl_string("machdep.cpu.brand_string");
    char        host[256] = {}; // NOLINT(modernize-avoid-c-arrays)
    gethostname(host, sizeof(host) - 1);
    return fmt::format(R"({{"host": "{}", "cpu": "{}", "sockets": 1, "cpus": {}}})", detail::json_escape(host),
                       detail::json_escape(model.empty() ? "unknown" : model), sysconf(_SC_NPROCESSORS_CONF));
}

auto CodeIndex::waits_in(Sample const & /*sample*/) -> std::optional<uint64_t> {
    return std::nullopt;
}

auto call_name(int32_t call) -> std::string {
    return fmt::format("syscall {}", call);
}

struct Sampler::Ring {};

namespace {

/// Samples the ring between the sampler thread and @ref Sampler::drain holds: at the default rate,
/// 64 threads fill it in about 130 ms, and the consumer drains every 10 ms or sooner.
constexpr std::size_t kSlots = 8192;

/// How often the sampler lists the process's threads, besides at each rescan.
constexpr auto kListEvery = std::chrono::milliseconds(100);

/// User-space addresses on macOS stop below 2^47; the bits above hold a return address's pointer
/// authentication code in arm64e code, which system libraries are even in an arm64 process.
constexpr uint64_t kAddressMask = 0x0000'7fff'ffff'ffffULL;

/// One thread to sample: its port, which keeps the thread's name valid until the next listing even
/// if it ends, its id, and its stack, which bounds the frame walk.
struct Target {
    thread_act_t port{MACH_PORT_NULL};
    uint32_t     tid{0};
    uint64_t     stack_low{0};
    uint64_t     stack_high{0};
    struct Wait *wait{nullptr}; ///< its entry in Sampler::Thread::waits
};

auto mach_ticks_for(std::chrono::nanoseconds ns) -> uint64_t {
    static mach_timebase_info_data_t const base = [] {
        mach_timebase_info_data_t b{};
        mach_timebase_info(&b);
        return b;
    }();
    return static_cast<uint64_t>(ns.count()) * base.denom / base.numer;
}

/// What a thread is doing, without stopping it.
struct Look {
    bool     running{false}; ///< on a CPU or waiting for one
    bool     blocked{false}; ///< waiting for something else; neither when it is stopped or has ended
    uint64_t cpu_us{0};      ///< the CPU time it has used
};

auto look_at(thread_act_t port) -> Look {
    thread_basic_info_data_t info{};
    mach_msg_type_number_t   count = THREAD_BASIC_INFO_COUNT;
    if (thread_info(port, THREAD_BASIC_INFO, reinterpret_cast<thread_info_t>(&info), &count) != KERN_SUCCESS) {
        return {};
    }
    auto const us = [](time_value_t const &t) {
        return static_cast<uint64_t>(t.seconds) * 1'000'000 + static_cast<uint64_t>(t.microseconds);
    };
    return {.running = info.run_state == TH_STATE_RUNNING && (info.flags & TH_FLAGS_IDLE) == 0,
            .blocked = info.run_state == TH_STATE_WAITING || info.run_state == TH_STATE_UNINTERRUPTIBLE,
            .cpu_us  = us(info.user_time) + us(info.system_time)};
}

/// steady_clock's time now, which samples are stamped with.
auto steady_ns() -> uint64_t {
    return static_cast<uint64_t>(
        std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now().time_since_epoch()).count());
}

/// How long a blocked thread's stack is trusted. A thread can wake, do next to nothing and block
/// somewhere else with its CPU time unchanged; reading the stack again this often bounds how much of
/// a long wait is then credited to the wrong place.
constexpr uint64_t kRereadNs = 100'000'000;

/// Ended waits held for @ref Sampler::drain; past these they are lost, as samples past a full ring.
constexpr std::size_t kMaxEnded = 8192;

/// A thread that was blocked when last looked at.
struct Wait {
    Sample   sample{};   ///< where it waits; its blocked count is of looks not yet drained
    uint64_t cpu_us{0};  ///< its CPU time then: a thread that has run has used more, nearly always
    uint64_t read_ns{0}; ///< when its stack was read
    bool     blocked{false};
};

/// Reads the stack of a suspended thread through the kernel, a piece at a time. A thread that is ending
/// has its stack freed a moment before it is gone, and can be suspended in between: a plain read would
/// end the program there. Allocates and locks nothing.
class StackReader {
  public:
    StackReader(uint64_t low, uint64_t high) : _low(low), _high(high) {}

    /// The two words at @p address, or null outside the stack or where it is no longer mapped.
    auto words(uint64_t address) -> uint64_t const * {
        constexpr uint64_t kSize = 2 * sizeof(uint64_t);
        if (address < _low || address >= _high || _high - address < kSize || (address & 7) != 0) {
            return nullptr;
        }
        if (address < _start || address + kSize > _start + _size) {
            mach_vm_size_t const want = std::min<uint64_t>(sizeof(_piece), _high - address);
            mach_vm_size_t       got  = 0;
            _start                    = address;
            _size                     = 0;
            if (mach_vm_read_overwrite(mach_task_self(), address, want, reinterpret_cast<mach_vm_address_t>(_piece.data()), &got) !=
                    KERN_SUCCESS ||
                got != want) {
                return nullptr;
            }
            _size = got;
        }
        return _piece.data() + (address - _start) / sizeof(uint64_t);
    }

  private:
    uint64_t                  _low;
    uint64_t                  _high;
    uint64_t                  _start{0};
    uint64_t                  _size{0};
    std::array<uint64_t, 512> _piece; // NOLINT(cppcoreguidelines-pro-type-member-init): read before use
};

/// Where the thread @p port is stopped, written to @p sample: the instruction address and, when
/// @p callchain, the return addresses of the frames whose frame pointers lie within its stack. Runs
/// while the thread is suspended, so it reads only that stack and the code it is stopped in, and
/// allocates and locks nothing.
///
/// A thread stopped in a system call is in the library's stub for it, which has no frame, so the
/// frames alone would leave out the stub's caller. Right after the system call instruction its
/// return address is still where the call put it: in the link register, or on top of the stack on
/// x86-64.
auto read_thread(Target const &target, bool callchain, Sample &sample) -> bool {
    StackReader stack(target.stack_low, target.stack_high);
#    if defined(__arm64__)
    arm_thread_state64_t   state{};
    mach_msg_type_number_t count = ARM_THREAD_STATE64_COUNT;
    if (thread_get_state(target.port, ARM_THREAD_STATE64, reinterpret_cast<thread_state_t>(&state), &count) != KERN_SUCCESS) {
        return false;
    }
    uint64_t const pc = arm_thread_state64_get_pc(state) & kAddressMask;
    uint64_t       fp = arm_thread_state64_get_fp(state);
    // At a page's first instruction the one before it may not be mapped.
    bool const     in_call = (pc & 0xfff) != 0 && (pc & 3) == 0 && *reinterpret_cast<uint32_t const *>(pc - 4) == 0xd4001001; // svc #0x80
    uint64_t const stub_caller = in_call ? arm_thread_state64_get_lr(state) & kAddressMask : 0;
#    elif defined(__x86_64__)
    x86_thread_state64_t   state{};
    mach_msg_type_number_t count = x86_THREAD_STATE64_COUNT;
    if (thread_get_state(target.port, x86_THREAD_STATE64, reinterpret_cast<thread_state_t>(&state), &count) != KERN_SUCCESS) {
        return false;
    }
    uint64_t const pc = state.__rip;
    uint64_t       fp = state.__rbp;
    // At a page's first two bytes the instruction before may not be mapped.
    auto const    *before      = reinterpret_cast<unsigned char const *>(pc);
    bool const     in_call     = (pc & 0xfff) >= 2 && before[-2] == 0x0f && before[-1] == 0x05; // syscall
    auto const    *top         = in_call ? stack.words(state.__rsp) : nullptr;
    uint64_t const stub_caller = top != nullptr ? *top : 0;
#    else
#        error "the macOS sampler knows arm64 and x86_64 registers"
#    endif
    sample.ip         = pc;
    sample.chain_size = 0;
    sample.blocked    = 0;
    if (!callchain) {
        return true;
    }
    sample.chain[sample.chain_size++] = pc;
    if (stub_caller != 0) {
        sample.chain[sample.chain_size++] = stub_caller;
    }
    // Each frame holds the caller's frame pointer, then the return address; frames go up the stack.
    while (sample.chain_size < kMaxChain) {
        auto const *frame = stack.words(fp);
        if (frame == nullptr) {
            break;
        }
        uint64_t const next = frame[0];
        uint64_t const ret  = frame[1] & kAddressMask;
        if (ret == 0) {
            break;
        }
        sample.chain[sample.chain_size++] = ret;
        if (next <= fp) {
            break;
        }
        fp = next;
    }
    return true;
}

} // namespace

struct Sampler::Thread {
    uint64_t period_ticks{0}; ///< mach_absolute_time ticks between passes
    bool     callchain{true};
    bool     sample_blocked{true};

    std::atomic<bool> stop{false};
    std::atomic<bool> list_now{false};
    /// True from before a sample's time is read until the sample is in the ring, or a look at a
    /// blocked thread is counted: @ref drain waits it out, so what was seen before a pass began is
    /// never read after the pass.
    std::atomic<bool>     busy{false};
    std::atomic<uint64_t> lost{0};
    std::atomic<uint64_t> threads{0};

    /// Read by the sampler only when it lists threads, never while one is suspended.
    std::mutex                   excluded_mutex;
    std::unordered_set<uint32_t> excluded;
    std::string                  why_not; ///< the sampler's last refusal, under excluded_mutex

    std::unique_ptr<Sample[]> slots{new Sample[kSlots]};
    std::atomic<uint64_t>     head{0}; ///< written by the sampler
    std::atomic<uint64_t>     tail{0}; ///< written by drain

    /// Waits under way, by thread, and ended ones, for @ref drain. Never locked while a thread is
    /// suspended: that thread may hold it.
    std::mutex                         waits_mutex;
    std::unordered_map<uint32_t, Wait> waits;
    std::vector<Sample>                ended;
    std::vector<Sample>                draining; ///< drain's own, swapped with ended

    /// Whether the thread got real-time priority, once it has tried; told through started.
    std::mutex              started_mutex;
    std::condition_variable started_cv;
    bool                    started{false};
    std::string             start_error;

    std::thread thread;

    void run();
    void list(std::vector<Target> &targets, thread_act_t self);
    auto real_time() const -> kern_return_t;
    auto take_sample(Target const &target, Sample &sample) const -> bool;
    void visit_running(Target const &target);
    void visit_blocked(Target const &target, Look const &look);
    /// Put what @p wait has counted with the ended ones. Under @ref waits_mutex.
    void end_wait(Wait &wait);
};

auto Sampler::Thread::take_sample(Target const &target, Sample &sample) const -> bool {
    if (thread_suspend(target.port) != KERN_SUCCESS) {
        return false; // ended since the listing
    }
    // Nothing between suspend and resume may allocate, lock or log: the thread may hold the lock it
    // would take.
    sample.time_ns = steady_ns();
    sample.tid     = target.tid;
    bool const ok  = read_thread(target, callchain, sample);
    thread_resume(target.port);
    return ok;
}

void Sampler::Thread::end_wait(Wait &wait) {
    if (wait.sample.blocked == 0) {
        return;
    }
    if (ended.size() < kMaxEnded) {
        ended.push_back(wait.sample);
    } else {
        lost.fetch_add(wait.sample.blocked, std::memory_order_relaxed);
    }
    wait.sample.blocked = 0;
}

void Sampler::Thread::visit_running(Target const &target) {
    if (target.wait != nullptr && target.wait->blocked) {
        std::scoped_lock const lock(waits_mutex);
        end_wait(*target.wait);
        target.wait->blocked = false;
    }
    uint64_t const at = head.load(std::memory_order_relaxed);
    if (at - tail.load(std::memory_order_acquire) >= kSlots) {
        lost.fetch_add(1, std::memory_order_relaxed);
        return;
    }
    if (take_sample(target, slots[at % kSlots])) {
        head.store(at + 1, std::memory_order_release);
    }
}

void Sampler::Thread::visit_blocked(Target const &target, Look const &look) {
    Wait          &wait = *target.wait;
    uint64_t const now  = steady_ns();
    if (wait.blocked && wait.cpu_us == look.cpu_us && now - wait.read_ns < kRereadNs) {
        std::scoped_lock const lock(waits_mutex);
        ++wait.sample.blocked;
        wait.sample.time_ns = now;
        return;
    }
    Sample     sample; // NOLINT(cppcoreguidelines-pro-type-member-init): take_sample fills it
    bool const ok = take_sample(target, sample);

    std::scoped_lock const lock(waits_mutex);
    end_wait(wait);
    wait.blocked = ok;
    if (ok) {
        sample.blocked = 1;
        wait.sample    = sample;
        wait.cpu_us    = look.cpu_us;
        wait.read_ns   = sample.time_ns;
    }
}

auto Sampler::Thread::real_time() const -> kern_return_t {
    // Real time, or the scheduler preempts the sampler while it holds a thread suspended, and that
    // thread then stalls for milliseconds: a pass gets a fifth of the period, within half of it.
    thread_time_constraint_policy_data_t policy{.period      = static_cast<uint32_t>(period_ticks),
                                                .computation = static_cast<uint32_t>(period_ticks / 5),
                                                .constraint  = static_cast<uint32_t>(period_ticks / 2),
                                                .preemptible = 1};
    thread_act_t const                   self = mach_thread_self();
    kern_return_t const kr = thread_policy_set(self, THREAD_TIME_CONSTRAINT_POLICY, reinterpret_cast<thread_policy_t>(&policy),
                                               THREAD_TIME_CONSTRAINT_POLICY_COUNT);
    mach_port_deallocate(mach_task_self(), self);
    return kr;
}

void Sampler::Thread::list(std::vector<Target> &targets, thread_act_t self) {
    for (auto const &target : targets) {
        mach_port_deallocate(mach_task_self(), target.port);
    }
    targets.clear();
    thread_act_array_t     ports = nullptr;
    mach_msg_type_number_t count = 0;
    if (kern_return_t const kr = task_threads(mach_task_self(), &ports, &count); kr != KERN_SUCCESS) {
        std::scoped_lock const lock(excluded_mutex);
        why_not = fmt::format("task_threads failed: {}", mach_error_string(kr));
        return;
    }
    std::scoped_lock const lock(excluded_mutex);
    for (mach_msg_type_number_t i = 0; i < count; ++i) {
        thread_identifier_info_data_t id{};
        mach_msg_type_number_t        id_count = THREAD_IDENTIFIER_INFO_COUNT;
        bool const known = thread_info(ports[i], THREAD_IDENTIFIER_INFO, reinterpret_cast<thread_info_t>(&id), &id_count) == KERN_SUCCESS;
        auto const tid   = static_cast<uint32_t>(id.thread_id);
        if (ports[i] == self || !known || excluded.contains(tid)) {
            mach_port_deallocate(mach_task_self(), ports[i]);
            continue;
        }
        Target target{.port = ports[i], .tid = tid};
        if (pthread_t const thread = pthread_from_mach_thread_np(ports[i]); thread != nullptr) {
            target.stack_high = reinterpret_cast<uint64_t>(pthread_get_stackaddr_np(thread));
            target.stack_low  = target.stack_high - pthread_get_stacksize_np(thread);
        }
        targets.push_back(target);
    }
    if (sample_blocked) {
        std::scoped_lock const waits_lock(waits_mutex);
        for (auto &target : targets) {
            target.wait = &waits[target.tid]; // the map's elements stay where they are as it grows
        }
        if (waits.size() > targets.size()) { // threads that have ended
            std::unordered_set<uint32_t> listed;
            for (auto const &target : targets) {
                listed.insert(target.tid);
            }
            std::erase_if(waits, [&](auto &entry) {
                if (listed.contains(entry.first)) {
                    return false;
                }
                end_wait(entry.second);
                return true;
            });
        }
    }
    vm_deallocate(mach_task_self(), reinterpret_cast<vm_address_t>(ports), count * sizeof(thread_act_t));
    threads.store(targets.size(), std::memory_order_relaxed);
}

void Sampler::Thread::run() {
    kern_return_t const kr = real_time();
    {
        std::scoped_lock const lock(started_mutex);
        if (kr != KERN_SUCCESS) {
            start_error = fmt::format("the sampler thread could not run at real-time priority ({}), and at any other a sampled "
                                      "thread can stall for milliseconds",
                                      mach_error_string(kr));
        }
        started = true;
    }
    started_cv.notify_all();
    if (kr != KERN_SUCCESS) {
        return;
    }

    thread_act_t const  self = mach_thread_self();
    std::vector<Target> targets;
    auto                listed = std::chrono::steady_clock::time_point{};
    uint64_t            next   = mach_absolute_time();
    while (!stop.load(std::memory_order_relaxed)) {
        // Listing allocates and locks, so it happens here, with no thread suspended.
        if (auto const now = std::chrono::steady_clock::now(); list_now.exchange(false) || now - listed >= kListEvery) {
            list(targets, self);
            listed = now;
        }
        for (auto const &target : targets) {
            busy.store(true, std::memory_order_seq_cst);
            Look const look = look_at(target.port);
            if (look.running) {
                visit_running(target);
            } else if (look.blocked && target.wait != nullptr) {
                visit_blocked(target, look);
            }
            busy.store(false, std::memory_order_release);
        }
        // A pass that overran its period starts the next at once, without catching up.
        next += period_ticks;
        if (uint64_t const now = mach_absolute_time(); next < now) {
            next = now;
        }
        mach_wait_until(next);
    }
    for (auto const &target : targets) {
        mach_port_deallocate(mach_task_self(), target.port);
    }
    mach_port_deallocate(mach_task_self(), self);
}

Sampler::Sampler() = default;

Sampler::~Sampler() {
    if (_thread != nullptr) {
        _thread->stop.store(true, std::memory_order_relaxed);
        _thread->thread.join();
    }
}

auto Sampler::start(uint64_t rate_hz, bool callchain, bool blocked) -> bool {
    _thread.reset();
    _why_not.clear();
    _rate      = rate_hz;
    _callchain = callchain;
    _blocked   = blocked;
    _running   = false;
    if (rate_hz == 0) {
        _why_not = "sampling_rate must be at least 1";
        return false;
    }
    if (rate_hz > 10000) {
        _why_not = fmt::format("sampling_rate {} is above 10000, the most the macOS sampler takes", rate_hz);
        return false;
    }
    auto thread            = std::make_unique<Thread>();
    thread->period_ticks   = mach_ticks_for(std::chrono::nanoseconds(1'000'000'000 / rate_hz));
    thread->callchain      = callchain;
    thread->sample_blocked = blocked;
    thread->excluded       = _excluded;
    Thread *raw            = thread.get();
    thread->thread         = std::thread([raw] { raw->run(); });
    {
        std::unique_lock lock(raw->started_mutex);
        raw->started_cv.wait(lock, [raw] { return raw->started; });
        if (!raw->start_error.empty()) {
            _why_not = raw->start_error;
            lock.unlock();
            raw->thread.join();
            return false;
        }
    }
    _thread  = std::move(thread);
    _running = true;
    return true;
}

void Sampler::stop(Sink const &sink) {
    if (_thread != nullptr) {
        _thread->stop.store(true, std::memory_order_relaxed);
        _thread->thread.join();
        drain(sink);
        _thread.reset();
    }
    _running = false;
}

void Sampler::exclude(uint32_t tid) {
    _excluded.insert(tid);
    if (_thread != nullptr) {
        {
            std::scoped_lock const lock(_thread->excluded_mutex);
            _thread->excluded.insert(tid);
        }
        _thread->list_now.store(true, std::memory_order_relaxed);
    }
}

void Sampler::rescan(Sink const &sink) {
    if (_thread != nullptr) {
        _thread->list_now.store(true, std::memory_order_relaxed);
        drain(sink);
    }
}

void Sampler::drain(Sink const &sink) {
    if (_thread == nullptr) {
        return;
    }
    Thread &thread = *_thread;
    // A visit lasts microseconds, at real-time priority: wait for one under way to land.
    while (thread.busy.load(std::memory_order_seq_cst)) {
        std::this_thread::yield();
    }
    uint64_t const head = thread.head.load(std::memory_order_acquire);
    uint64_t       tail = thread.tail.load(std::memory_order_relaxed);
    for (; tail < head; ++tail) {
        sink(thread.slots[tail % kSlots]);
    }
    thread.tail.store(tail, std::memory_order_release);
    {
        // Waits under way too, for what they have counted so far: a wait that ends after this pass has
        // read its thread's events would otherwise be credited to the zone open after it. Samples are
        // handed over outside the lock, which the sampler takes at every blocked thread.
        std::scoped_lock const lock(thread.waits_mutex);
        std::swap(thread.ended, thread.draining);
        for (auto &[tid, wait] : thread.waits) {
            if (wait.sample.blocked != 0) {
                thread.draining.push_back(wait.sample);
                wait.sample.blocked = 0;
            }
        }
    }
    for (Sample const &sample : thread.draining) {
        sink(sample);
    }
    thread.draining.clear();
    std::scoped_lock const lock(thread.excluded_mutex);
    if (!thread.why_not.empty()) {
        _why_not = thread.why_not;
    }
}

auto Sampler::event() const -> std::string {
    return "suspend";
}

auto Sampler::threads() const -> std::size_t {
    return _thread != nullptr ? _thread->threads.load(std::memory_order_relaxed) : 0;
}

auto Sampler::refused() const -> uint64_t {
    return 0; // a thread that cannot be suspended has ended
}

auto Sampler::lost() const -> uint64_t {
    return _thread != nullptr ? _thread->lost.load(std::memory_order_relaxed) : 0;
}

#else

auto CodeIndex::has_lines(uint64_t /*address*/) -> bool {
    return false;
}

void CodeIndex::list_modules() {
}

auto CodeIndex::waits_in(Sample const & /*sample*/) -> std::optional<uint64_t> {
    return std::nullopt;
}

auto call_name(int32_t call) -> std::string {
    return fmt::format("syscall {}", call);
}

auto module_map_json() -> std::string {
    return "[]";
}

auto machine_json() -> std::string {
    return "{}";
}

struct Sampler::Ring {};
struct Sampler::Thread {};

Sampler::Sampler() = default;

Sampler::~Sampler() = default;

auto Sampler::start(uint64_t rate_hz, bool callchain, bool /*blocked*/) -> bool {
    _rate      = rate_hz;
    _callchain = callchain;
    _why_not   = "sampling is built for Linux and macOS only";
    return false;
}

void Sampler::stop(Sink const & /*sink*/) {
    _running = false;
}

void Sampler::exclude(uint32_t tid) {
    _excluded.insert(tid);
}

void Sampler::rescan(Sink const & /*sink*/) {
}

void Sampler::drain(Sink const & /*sink*/) {
}

auto Sampler::event() const -> std::string {
    return "none";
}

auto Sampler::threads() const -> std::size_t {
    return 0;
}

auto Sampler::refused() const -> uint64_t {
    return 0;
}

auto Sampler::lost() const -> uint64_t {
    return 0;
}

#endif

} // namespace sampling

WAGGLE_NAMESPACE_END
