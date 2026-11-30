#!/usr/bin/env python3
"""Check that firmware sections and, optionally, the IDF heap avoid Linux SRAM."""
import argparse
from pathlib import Path
import json
import struct
import sys

def elf(path):
    b = Path(path).read_bytes()
    assert b[:6] == b'\x7fELF\x01\x01'
    off = struct.unpack_from('<I', b, 28)[0]
    size, count = struct.unpack_from('<HH', b, 42)
    loads = [struct.unpack_from('<8I', b, off + size*i) for i in range(count)]
    off = struct.unpack_from('<I', b, 32)[0]
    size, count, names_idx = struct.unpack_from('<HHH', b, 46)
    rows = [struct.unpack_from('<10I', b, off + size*i) for i in range(count)]
    names = rows[names_idx]
    names = b[names[4]:names[4]+names[5]]
    sections = [(names[r[0]:names.index(0, r[0])].decode(), r) for r in rows]
    return b, loads, sections

def physical(lo, hi):
    for a, z, delta in [(0x40378000, 0x403e0000, 0x6f0000),
                        (0x3fc88000, 0x3fd00000, 0)]:
        start, end = max(lo, a), min(hi, z)
        if start < end:
            yield start-delta, end-delta

def idf_heap_reservations(firmware):
    data, loads, sections = firmware
    _, symtab = next(section for section in sections if section[1][1] == 2)
    _, strings = sections[symtab[6]]
    wanted = {b'soc_reserved_memory_region_start', b'soc_reserved_memory_region_end'}
    symbols = {}
    for offset in range(symtab[4], symtab[4] + symtab[5], symtab[9]):
        name_offset, value = struct.unpack_from('<II', data, offset)
        name_start = strings[4] + name_offset
        name = data[name_start:data.index(0, name_start)]
        if name in wanted:
            symbols[name] = value
    assert symbols.keys() == wanted, 'Missing linked IDF heap reservations'
    start = symbols[b'soc_reserved_memory_region_start']
    end = symbols[b'soc_reserved_memory_region_end']
    assert start < end and (end - start) % 8 == 0, 'Invalid IDF heap reservation table'
    for kind, offset, addr, _, filesz, *_ in loads:
        if kind == 1 and addr <= start < end <= addr + filesz:
            table = data[offset + start - addr:offset + end - addr]
            break
    else:
        raise AssertionError('IDF heap reservation table has no load segment')
    ranges = []
    for lo, hi in sorted(struct.iter_unpack('<II', table)):
        assert lo <= hi and (lo | hi) % 4 == 0, 'Invalid IDF heap reservation'
        if lo == hi:
            continue
        if ranges and lo <= ranges[-1][1]:
            assert lo == ranges[-1][1], 'Overlapping IDF heap reservations'
            ranges[-1] = (ranges[-1][0], hi)
        else:
            ranges.append((lo, hi))
    return ranges


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('kernel')
parser.add_argument('firmware')
parser.add_argument('--check-heap', action='store_true')
args = parser.parse_args()
kernel, firmware = map(elf, (args.kernel, args.firmware))
# Include the guard even when it is represented by a zero-file-size segment.
owners = [(0x3fc89000, 0x3fc8a000, 'Linux vectors/atomic guard')]
for typ, _, addr, _, _, memsz, flags, _ in kernel[1]:
    if typ == 1 and 0x40378000 <= addr < 0x403e0000:
        owners.extend((a, z, 'Linux IRAM') for a, z in physical(addr, addr+memsz))
if args.check_heap:
    owners.extend([
        (0x3fca0000, 0x3fcb0000, 'Linux Wi-Fi IRAM reservation'),
        (0x3fcc7000, 0x3fcca000, 'Linux flash guard'),
        (0x3fccc700, 0x3fcdc700, 'Linux Wi-Fi data SRAM'),
    ])
conflicts = []
for section, row in firmware[2]:
    _, typ, flags, addr, _, memsz, *_ = row
    # Dummy sections reserve aliases without containing live code/data.
    if not flags & 2 or typ not in (1, 8) or '.dummy' in section:
        continue
    for a, z in physical(addr, addr+memsz):
        for lo, hi, name in owners:
            if a < hi and z > lo:
                conflicts.append(dict(owner=name, section=section, firmware_start=hex(addr),
                                      overlap=[hex(max(a, lo)), hex(min(z, hi))]))
if args.check_heap:
    reserved = idf_heap_reservations(firmware)
    for lo, hi, name in owners:
        if not any(start <= lo and hi <= end for start, end in reserved):
            conflicts.append(dict(owner=name, idf_heap_not_reserved=[hex(lo), hex(hi)]))
print(json.dumps(dict(passed=not conflicts, conflicts=conflicts), indent=2))
sys.exit(bool(conflicts))
