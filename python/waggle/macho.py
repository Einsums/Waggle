# Copyright (c) The Einsums Developers. All rights reserved.
# Licensed under the MIT License. See LICENSE.txt in the project root for license information.

"""The little of a Mach-O file that symbolizing samples needs, as :mod:`waggle.elf` gives for ELF:
its UUID, which tells the file that ran from a rebuilt one, and its function symbols, which give a
function's extent for disassembly. 64-bit files, thin or universal; anything else reads as having
neither.

A universal file holds one image per architecture, each with its own UUID: the UUIDs are all
returned, and the functions are those of the image the session's UUID names, else of this machine's
architecture.
"""

from __future__ import annotations

import platform
import struct
from functools import lru_cache
from pathlib import Path

from .elf import Function

_MH_MAGIC_64 = 0xFEEDFACF
_FAT_MAGIC, _FAT_MAGIC_64 = 0xCAFEBABE, 0xCAFEBABF
_LC_SEGMENT_64, _LC_SYMTAB, _LC_UUID = 0x19, 0x2, 0x1B
_N_STAB, _N_TYPE, _N_SECT = 0xE0, 0x0E, 0x0E
_S_ATTR_PURE_INSTRUCTIONS = 0x8000_0000
_CPU_TYPES = {"arm64": 0x0100_000C, "aarch64": 0x0100_000C, "x86_64": 0x0100_0007, "amd64": 0x0100_0007}


def is_macho(path: str | Path) -> bool:
    """Whether @p path is a Mach-O file, thin or universal."""
    try:
        with open(path, "rb") as f:
            head = f.read(4)
    except OSError:
        return False
    return len(head) == 4 and (struct.unpack("<I", head)[0] == _MH_MAGIC_64 or struct.unpack(">I", head)[0] in (_FAT_MAGIC, _FAT_MAGIC_64))


def _images(data: bytes) -> list[tuple[int, int]]:
    """(offset, cputype) of each 64-bit image in @p data: one for a thin file, one per slice of a universal one."""
    if len(data) < 8:
        return []
    if struct.unpack_from("<I", data)[0] == _MH_MAGIC_64:
        return [(0, struct.unpack_from("<i", data, 4)[0] & 0xFFFF_FFFF)]
    magic, count = struct.unpack_from(">II", data)
    if magic not in (_FAT_MAGIC, _FAT_MAGIC_64):
        return []
    out = []
    entry = 32 if magic == _FAT_MAGIC_64 else 20
    for i in range(count):
        at = 8 + i * entry
        if at + entry > len(data):
            break
        if magic == _FAT_MAGIC_64:
            cputype, _sub, offset, _size, _align, _reserved = struct.unpack_from(">IIQQII", data, at)
        else:
            cputype, _sub, offset, _size, _align = struct.unpack_from(">IIIII", data, at)
        if offset + 32 <= len(data) and struct.unpack_from("<I", data, offset)[0] == _MH_MAGIC_64:
            out.append((offset, cputype))
    return out


def _commands(data: bytes, image: int):
    """(cmd, offset) of each load command of the image at @p image."""
    ncmds, = struct.unpack_from("<I", data, image + 16)
    at = image + 32
    for _ in range(ncmds):
        if at + 8 > len(data):
            return
        cmd, size = struct.unpack_from("<II", data, at)
        yield cmd, at
        if size < 8:
            return
        at += size


def _uuid(data: bytes, image: int) -> str:
    for cmd, at in _commands(data, image):
        if cmd == _LC_UUID:
            return data[at + 8 : at + 24].hex()
    return ""


@lru_cache(maxsize=64)
def _read(path: str, stamp: tuple[int, int]) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError:
        return b""


def _data(path: str | Path) -> bytes:
    try:
        st = Path(path).stat()
    except OSError:
        return b""
    return _read(str(path), (st.st_size, st.st_mtime_ns))


def uuids(path: str | Path) -> set[str]:
    """The UUID of each image in the file, in lowercase hexadecimal as the collector records them."""
    data = _data(path)
    return {u for offset, _cpu in _images(data) if (u := _uuid(data, offset))}


def _image(data: bytes, uuid: str) -> int | None:
    images = _images(data)
    for offset, _cpu in images:
        if uuid and _uuid(data, offset) == uuid:
            return offset
    host = _CPU_TYPES.get(platform.machine().lower())
    for offset, cpu in images:
        if cpu == host:
            return offset
    return images[0][0] if images else None


def _functions(data: bytes, image: int) -> tuple[Function, ...]:
    # The sections holding machine code, by their 1-based number across the image's segments.
    code: dict[int, tuple[int, int]] = {}
    number = 0
    symtab = None
    for cmd, at in _commands(data, image):
        if cmd == _LC_SEGMENT_64:
            nsects, = struct.unpack_from("<I", data, at + 64)
            for s in range(nsects):
                number += 1
                sect = at + 72 + s * 80
                addr, size = struct.unpack_from("<QQ", data, sect + 32)
                flags, = struct.unpack_from("<I", data, sect + 64)
                if flags & _S_ATTR_PURE_INSTRUCTIONS:
                    code[number] = (addr, addr + size)
        elif cmd == _LC_SYMTAB:
            symtab = struct.unpack_from("<IIII", data, at + 8)
    if symtab is None:
        return ()
    symoff, nsyms, stroff, _strsize = symtab
    starts: dict[int, tuple[int, str]] = {}
    for i in range(nsyms):
        at = image + symoff + i * 16
        if at + 16 > len(data):
            break
        strx, kind, sect, _desc, value = struct.unpack_from("<IBBHQ", data, at)
        if kind & _N_STAB or kind & _N_TYPE != _N_SECT or sect not in code:
            continue
        name_at = image + stroff + strx
        name = data[name_at : data.index(b"\x00", name_at)].decode(errors="replace")
        # Of several names for one address, the first is kept; the linker's leading underscore goes.
        starts.setdefault(value, (sect, name[1:] if name.startswith("_") else name))
    # Mach-O symbols carry no size: each function runs to the next symbol in its section, or the section's end.
    ordered = sorted(starts.items())
    out = []
    for i, (start, (sect, name)) in enumerate(ordered):
        end = code[sect][1]
        if i + 1 < len(ordered) and ordered[i + 1][1][0] == sect:
            end = min(end, ordered[i + 1][0])
        if end > start:
            out.append(Function(start, end - start, name))
    return tuple(out)


@lru_cache(maxsize=64)
def _functions_of(path: str, uuid: str, stamp: tuple[int, int]) -> tuple[Function, ...]:
    data = _read(path, stamp)
    image = _image(data, uuid)
    return () if image is None else _functions(data, image)


def functions(path: str | Path, uuid: str = "") -> tuple[Function, ...]:
    """The function symbols of the image @p uuid names (else this machine's), by start."""
    try:
        st = Path(path).stat()
    except OSError:
        return ()
    return _functions_of(str(path), uuid, (st.st_size, st.st_mtime_ns))


def function_at(path: str | Path, address: int, uuid: str = "") -> Function | None:
    """The function covering @p address in the image's address space, if any."""
    for f in functions(path, uuid):
        if f.start <= address < f.start + f.size:
            return f
    return None
