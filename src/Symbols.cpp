//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

#include "Symbols.hpp"

#include <fmt/format.h>

#include <algorithm>
#include <cstdint>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#include "Sources.hpp"

#ifdef _WIN32
#    ifndef NOMINMAX
#        define NOMINMAX
#    endif
#    include <windows.h>
#else
#    include <cstdlib>
#    include <cxxabi.h>
#    include <dlfcn.h>
#endif

#ifdef __APPLE__
#    include <iterator>
#    include <mach-o/dyld.h>
#    include <mach-o/loader.h>
#    include <optional>
#endif

#ifdef __linux__
#    include <cstring>
#    include <elf.h>
#    include <fcntl.h>
#    include <fstream>
#    include <link.h>
#    include <map>
#    include <memory>
#    include <mutex>
#    include <sys/auxv.h>
#    include <sys/mman.h>
#    include <sys/stat.h>
#    include <unistd.h>
#endif

WAGGLE_NAMESPACE_BEGIN

namespace {

auto module_and_offset(std::string_view module, void const *address, void const *base) -> std::string {
    module = module.substr(module.find_last_of("\\/") + 1);
    return fmt::format("{}+{:#x}", module.empty() ? "?" : module, static_cast<char const *>(address) - static_cast<char const *>(base));
}

#ifndef _WIN32
auto demangle(char const *mangled) -> std::string {
    int         status    = 0;
    char       *demangled = abi::__cxa_demangle(mangled, nullptr, nullptr, &status);
    std::string name      = status == 0 && demangled != nullptr ? demangled : mangled;
    std::free(demangled); // NOLINT(cppcoreguidelines-no-malloc)
    return name;
}

auto readable(char const *mangled) -> std::string {
    return short_function_name(demangle(mangled));
}
#endif

#ifdef __linux__
/// One module's functions, by address relative to where it is loaded.
class ElfFunctions {
  public:
    explicit ElfFunctions(char const *path) {
        int const fd = open(path, O_RDONLY | O_CLOEXEC);
        if (fd < 0) {
            return;
        }
        struct stat st{};
        void       *map = MAP_FAILED;
        if (fstat(fd, &st) == 0 && st.st_size > static_cast<off_t>(sizeof(ElfW(Ehdr)))) {
            map = mmap(nullptr, static_cast<size_t>(st.st_size), PROT_READ, MAP_PRIVATE, fd, 0);
        }
        close(fd);
        if (map == MAP_FAILED) {
            return;
        }
        read(static_cast<unsigned char const *>(map), static_cast<size_t>(st.st_size));
        munmap(map, static_cast<size_t>(st.st_size));
    }

    struct Function {
        uintptr_t   start;
        uintptr_t   size;
        std::string name; ///< mangled
    };

    /// The function at @p offset; null if none covers it.
    [[nodiscard]] auto at(uintptr_t offset) const -> Function const * {
        auto it =
            std::upper_bound(_functions.begin(), _functions.end(), offset, [](uintptr_t o, Function const &f) { return o < f.start; });
        if (it == _functions.begin()) {
            return nullptr;
        }
        --it;
        return offset < it->start + it->size ? &*it : nullptr;
    }

    /// Whether symbol values are addresses (a fixed-position executable) rather than offsets.
    [[nodiscard]] auto absolute() const -> bool { return _absolute; }

  private:
    std::vector<Function> _functions;
    bool                  _absolute{false};

    void read(unsigned char const *data, size_t size) {
        auto const *ehdr = reinterpret_cast<ElfW(Ehdr) const *>(data);
        if (std::memcmp(ehdr->e_ident, ELFMAG, SELFMAG) != 0 || ehdr->e_shoff == 0 ||
            ehdr->e_shoff + ehdr->e_shnum * sizeof(ElfW(Shdr)) > size) {
            return;
        }
        _absolute         = ehdr->e_type == ET_EXEC;
        auto const *shdrs = reinterpret_cast<ElfW(Shdr) const *>(data + ehdr->e_shoff);
        // The full symbol table when the file has one; the dynamic one when it was stripped.
        for (auto const wanted : {SHT_SYMTAB, SHT_DYNSYM}) {
            for (size_t i = 0; i < ehdr->e_shnum; ++i) {
                ElfW(Shdr) const &sh = shdrs[i];
                if (sh.sh_type != wanted || sh.sh_link >= ehdr->e_shnum || sh.sh_entsize != sizeof(ElfW(Sym))) {
                    continue;
                }
                ElfW(Shdr) const &strings = shdrs[sh.sh_link];
                if (sh.sh_offset + sh.sh_size > size || strings.sh_offset + strings.sh_size > size) {
                    continue;
                }
                auto const *syms = reinterpret_cast<ElfW(Sym) const *>(data + sh.sh_offset);
                auto const *text = reinterpret_cast<char const *>(data + strings.sh_offset);
                // ELF64_ST_TYPE is ELF32_ST_TYPE too: both take the low four bits.
                for (size_t k = 0; k < sh.sh_size / sizeof(ElfW(Sym)); ++k) {
                    ElfW(Sym) const &sym = syms[k];
                    if (ELF64_ST_TYPE(sym.st_info) == STT_FUNC && sym.st_value != 0 && sym.st_size != 0 && sym.st_name < strings.sh_size) {
                        _functions.push_back({.start = sym.st_value, .size = sym.st_size, .name = text + sym.st_name});
                    }
                }
            }
            if (!_functions.empty()) {
                break;
            }
        }
        std::sort(_functions.begin(), _functions.end(), [](Function const &a, Function const &b) { return a.start < b.start; });
    }
};

auto elf_functions(char const *path) -> ElfFunctions const & {
    // Never destroyed: a runtime's callbacks can still name a function while the process exits,
    // after function-local statics are gone. Modules are never forgotten either, so a reference
    // returned here stays good without the lock.
    static auto *const     mutex   = new std::mutex;
    static auto *const     modules = new std::map<std::string, std::unique_ptr<ElfFunctions const>>;
    std::scoped_lock const lock(*mutex);
    auto                  &entry = (*modules)[path];
    if (entry == nullptr) {
        entry = std::make_unique<ElfFunctions const>(path);
    }
    return *entry;
}

/// Where files are mapped whose path no longer leads to them, as after a rebuild while the program
/// ran: what is there now would name other functions.
auto replaced_code() -> std::vector<std::pair<uint64_t, uint64_t>> {
    std::vector<std::pair<uint64_t, uint64_t>> replaced;
    std::ifstream                              maps("/proc/self/maps");
    for (std::string line; std::getline(maps, line);) {
        if (line.ends_with(" (deleted)")) {
            // "start-end permissions offset device inode path"
            char          *end   = nullptr;
            uint64_t const start = std::strtoull(line.c_str(), &end, 16);
            if (*end == '-') {
                replaced.emplace_back(start, std::strtoull(end + 1, nullptr, 16));
            }
        }
    }
    return replaced;
}
#endif

#ifdef __APPLE__
/// One loaded image's code: the sections that hold its functions, and where each function starts,
/// which the linker lists for every image, those of the shared cache included.
class ImageFunctions {
  public:
    ImageFunctions(mach_header_64 const *header, uintptr_t slide) {
        segment_command_64 const    *linkedit = nullptr;
        linkedit_data_command const *starts   = nullptr;
        auto const                  *command  = reinterpret_cast<load_command const *>(header + 1);
        for (uint32_t c = 0; c < header->ncmds; ++c) {
            if (command->cmd == LC_SEGMENT_64) {
                auto const *segment = reinterpret_cast<segment_command_64 const *>(command);
                if (std::string_view(segment->segname) == SEG_LINKEDIT) {
                    linkedit = segment;
                }
                auto const *sections = reinterpret_cast<section_64 const *>(segment + 1);
                for (uint32_t i = 0; i < segment->nsects; ++i) {
                    auto const &section = sections[i];
                    // Stubs are code too, but jumps to other images' functions and none of their own.
                    if ((section.flags & S_ATTR_PURE_INSTRUCTIONS) != 0 && (section.flags & SECTION_TYPE) != S_SYMBOL_STUBS) {
                        _code.push_back({.start = section.addr + slide, .end = section.addr + slide + section.size});
                    }
                }
            } else if (command->cmd == LC_FUNCTION_STARTS) {
                starts = reinterpret_cast<linkedit_data_command const *>(command);
            }
            command = reinterpret_cast<load_command const *>(reinterpret_cast<char const *>(command) + command->cmdsize);
        }
        if (linkedit != nullptr && starts != nullptr) {
            _list = reinterpret_cast<uint8_t const *>(linkedit->vmaddr + slide - linkedit->fileoff + starts->dataoff);
            _size = starts->datasize;
        }
        _header = reinterpret_cast<uintptr_t>(header);
    }

    [[nodiscard]] auto holds(uintptr_t address) const -> bool { return section_of(address) != nullptr; }

    /// Where the function holding @p address starts and ends.
    [[nodiscard]] auto around(uintptr_t address) -> std::optional<std::pair<uintptr_t, uintptr_t>> {
        read();
        auto const *section = section_of(address);
        auto const  next    = std::ranges::upper_bound(_starts, address);
        if (section == nullptr || next == _starts.begin() || *std::prev(next) < section->start) {
            return std::nullopt;
        }
        return std::pair{*std::prev(next), next == _starts.end() ? section->end : std::min(*next, section->end)};
    }

  private:
    struct Range {
        uintptr_t start;
        uintptr_t end;
    };
    std::vector<Range>     _code;
    std::vector<uintptr_t> _starts;
    uint8_t const         *_list{nullptr};
    std::size_t            _size{0};
    uintptr_t              _header{0};

    [[nodiscard]] auto section_of(uintptr_t address) const -> Range const * {
        auto const it = std::ranges::find_if(_code, [&](Range const &r) { return address >= r.start && address < r.end; });
        return it == _code.end() ? nullptr : &*it;
    }

    /// The list is of distances, each from the function before and the first from the header, seven
    /// bits a byte with the lowest first, and ends at a zero. Read when first asked for.
    void read() {
        uintptr_t at       = _header;
        uintptr_t distance = 0;
        unsigned  shift    = 0;
        for (std::size_t i = 0; i < _size; ++i) {
            distance |= static_cast<uintptr_t>(_list[i] & 0x7F) << shift;
            shift += 7;
            if ((_list[i] & 0x80) == 0) {
                if (distance == 0) {
                    break;
                }
                at += distance;
                _starts.push_back(at);
                distance = 0;
                shift    = 0;
            }
        }
        _size = 0;
    }
};
#endif

} // namespace

auto function_at(void const *address) -> std::string {
#ifdef _WIN32
    HMODULE module = nullptr;
    if (GetModuleHandleExA(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                           static_cast<LPCSTR>(address), &module) != 0) {
        char path[MAX_PATH]; // NOLINT(modernize-avoid-c-arrays)
        if (GetModuleFileNameA(module, path, MAX_PATH) > 0) {
            return module_and_offset(path, address, module);
        }
    }
    return fmt::format("{}", address);
#else
    Dl_info info{};
    if (dladdr(address, &info) == 0) {
        return fmt::format("{}", address);
    }
#    ifdef __linux__
    if (info.dli_fname != nullptr && info.dli_fbase != nullptr) {
        ElfFunctions const &functions = elf_functions(info.dli_fname);
        auto const          where     = reinterpret_cast<uintptr_t>(address);
        auto const          offset    = functions.absolute() ? where : where - reinterpret_cast<uintptr_t>(info.dli_fbase);
        if (auto const *function = functions.at(offset)) {
            return readable(function->name.c_str());
        }
    }
#    endif
    if (info.dli_sname != nullptr) {
        return readable(info.dli_sname);
    }
    return info.dli_fname != nullptr ? module_and_offset(info.dli_fname, address, info.dli_fbase) : fmt::format("{}", address);
#endif
}

auto functions_holding(std::vector<uint64_t> addresses) -> std::vector<FunctionExtent> {
    std::vector<FunctionExtent> found;
#ifndef _WIN32
    std::ranges::sort(addresses);
    uint64_t looked_to = 0; // the end of the last function looked at, named or not
#    ifdef __APPLE__
    std::vector<ImageFunctions> images;
    for (uint32_t i = 0; i < _dyld_image_count(); ++i) {
        auto const *header = reinterpret_cast<mach_header_64 const *>(_dyld_get_image_header(i));
        if (header != nullptr && header->magic == MH_MAGIC_64) {
            images.emplace_back(header, static_cast<uintptr_t>(_dyld_get_image_vmaddr_slide(i)));
        }
    }
    ImageFunctions *image = nullptr;
    for (uint64_t const address : addresses) {
        if (address < looked_to) {
            continue;
        }
        if (image == nullptr || !image->holds(address)) {
            auto const it = std::ranges::find_if(images, [&](ImageFunctions const &candidate) { return candidate.holds(address); });
            image         = it == images.end() ? nullptr : &*it;
        }
        auto const extent = image == nullptr ? std::nullopt : image->around(address);
        if (!extent) {
            continue;
        }
        looked_to = extent->second;
        Dl_info info{};
        // dladdr gives the nearest symbol at or before the address: this function's, or no answer.
        if (dladdr(reinterpret_cast<void const *>(extent->first), &info) != 0 && info.dli_sname != nullptr &&
            reinterpret_cast<uintptr_t>(info.dli_saddr) == extent->first) {
            if (std::string name = demangle(info.dli_sname); name != "<redacted>") {
                found.push_back({.start = extent->first, .end = extent->second, .name = std::move(name)});
            }
        }
    }
#    else
    auto const replaced = replaced_code();
    // The program's own name can be relative, or one the shell found on its path; this link leads to
    // the file that is running even when another has taken its place.
    Dl_info program{};
    dladdr(reinterpret_cast<void const *>(getauxval(AT_ENTRY)), &program);
    for (uint64_t const address : addresses) {
        Dl_info info{};
        if (address < looked_to || dladdr(reinterpret_cast<void const *>(address), &info) == 0 || info.dli_fname == nullptr ||
            info.dli_fbase == nullptr) {
            continue;
        }
        bool const is_program = info.dli_fbase == program.dli_fbase;
        if (!is_program && std::ranges::any_of(replaced, [&](auto const &r) { return address >= r.first && address < r.second; })) {
            continue;
        }
        ElfFunctions const &functions = elf_functions(is_program ? "/proc/self/exe" : info.dli_fname);
        uint64_t const      base      = functions.absolute() ? 0 : reinterpret_cast<uintptr_t>(info.dli_fbase);
        if (auto const *function = functions.at(address - base)) {
            looked_to = base + function->start + function->size;
            found.push_back({.start = base + function->start, .end = looked_to, .name = demangle(function->name.c_str())});
        }
    }
#    endif
#endif
    return found;
}

WAGGLE_NAMESPACE_END
