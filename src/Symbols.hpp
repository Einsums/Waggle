//----------------------------------------------------------------------------------------------
// Copyright (c) The Einsums Developers. All rights reserved.
// Licensed under the MIT License. See LICENSE.txt in the project root for license information.
//----------------------------------------------------------------------------------------------

#pragma once

#include <Waggle/Config.hpp>

#include <cstdint>
#include <string>
#include <vector>

WAGGLE_NAMESPACE_BEGIN

/// The function a code address is in, demangled and without its arguments ("einsums::pack<double>"),
/// for naming zones nobody wrote. Where no name is known, the module and the offset into it
/// ("libfoo.so+0x1a2b"), which addr2line resolves later.
///
/// On Linux the module's own symbol table is read, as dladdr knows only the exported symbols and a
/// library built with hidden visibility exports few; it is read once per module and kept. macOS's
/// dladdr knows every symbol. Windows gives the module and offset.
WAGGLE_EXPORT auto function_at(void const *address) -> std::string;

/// A function's code in this process: from @ref start up to @ref end, and its whole name, demangled
/// with its return type and arguments, for the reader of a session to shorten as it does others.
struct FunctionExtent {
    uint64_t    start;
    uint64_t    end;
    std::string name;
};

/// The functions that hold @p addresses, by start, each once. An address whose function has no name
/// is left out rather than given its neighbor's: on macOS the shared cache keeps no symbol for a
/// framework's private functions, and dladdr then answers with the nearest one it has. So is one in
/// a file replaced since it was loaded (Linux, where names are read from the file). Empty on Windows.
WAGGLE_EXPORT auto functions_holding(std::vector<uint64_t> addresses) -> std::vector<FunctionExtent>;

WAGGLE_NAMESPACE_END
