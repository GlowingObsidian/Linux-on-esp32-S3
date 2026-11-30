#!/usr/bin/env python3
"""Check the linked CACHE-126 routine stays in IRAM and uses only EXTMEM."""
import argparse
from pathlib import Path
import re

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('artifacts', type=Path)
args = parser.parse_args()

symbols = {}
for line in (args.artifacts / 'System.map').read_text().splitlines():
    address, _, name = line.split(maxsplit=2)
    symbols[name] = int(address, 16)

name = 'esp32_dcache_writeback_frozen'
start = symbols[name]
assert 0x40379000 <= symbols['_exception_text_start'] <= start
assert start < symbols['_exception_text_end'] <= 0x40379ffc

instructions = []
for line in (args.artifacts / 'dcache-writeback.dis').read_text().splitlines():
    decoded = re.match(r'^\s*([0-9a-f]+):\s+[0-9a-f]+\s+(\S+)(?:\s+(.*))?$', line)
    if decoded:
        address, op, operands = decoded.groups()
        instructions.append((int(address, 16), op.removesuffix('.n'), operands or ''))

assert instructions and instructions[0][0] == start
assert instructions[0][1] == 'entry' and instructions[-1][1] == 'retw'
assert instructions[-1][0] < symbols['_exception_text_end']
assert all(op in {'and', 'bbci', 'bbsi', 'l32i', 'memw', 'movi', 'or', 's32i'}
           for _, op, _ in instructions[1:-1])

mmio = []
for address, op, operands in instructions:
    if op in {'l32i', 's32i'}:
        register, base, offset = (part.strip() for part in operands.split(','))
        assert base == 'a2', f'{address:#x} uses {base} instead of EXTMEM'
        mmio.append((op, register, int(offset, 0)))
    if op in {'bbci', 'bbsi'}:
        target = int(operands.split(',')[-1].split()[0], 16)
        assert start < target < address, 'polling branch escaped the IRAM routine'
assert mmio == [
    ('s32i', 'a3', 0x2c), ('s32i', 'a4', 0x30),
    ('l32i', 'a3', 0x150), ('s32i', 'a4', 0x150), ('l32i', 'a4', 0x150),
    ('l32i', 'a4', 0x28), ('s32i', 'a4', 0x28), ('l32i', 'a4', 0x28),
    ('s32i', 'a3', 0x150), ('l32i', 'a4', 0x150),
], 'unexpected EXTMEM access sequence'
print(f'PASS CACHE-126: {len(instructions)} instructions in IRAM at {start:#010x}, register-only freeze/writeback/thaw')
