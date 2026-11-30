#!/usr/bin/env python3
"""Verify generated firmware profiles and merge their full factory images."""
import argparse
import hashlib
from pathlib import Path
import re
import struct
import subprocess
import sys

from nano_flash_layout import FLASH_BYTES, check_idf_table, read_layout

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('artifacts', type=Path)
parser.add_argument('--esptool', default='esptool')
parser.add_argument('--profile', choices=('esp32s3-dio80', 'nano-qio120'),
                    help='package only the selected profile')
args = parser.parse_args()
directories = args.artifacts
release = directories / 'release'
release.mkdir(exist_ok=True)

profiles = (
    ('esp32s3-dio80', 'DIO', 80, 'esp32s3-n16r8-dio-80mhz-factory.bin'),
    ('nano-qio120', 'QIO', 120, 'arduino-nano-esp32-qio-120mhz-factory.bin'),
)
dtb_offset = 0x9000
dtb_capacity = 0x4000
protected, writable = read_layout()
limits = {
    0: ('bootloader.bin', 0x8000),
    0x8000: ('partition-table.bin', dtb_offset),
}
layout = protected | writable
for partition, file in (('factory', 'firmware.bin'), ('etc', 'etc.jffs2'),
                        ('linux', 'xipImage'), ('rootfs', 'rootfs.cramfs'),
                        ('home', 'home.jffs2')):
    start, size = layout[partition]
    limits[start] = (file, start + size)
checksums = []
for profile, mode, speed, name in profiles:
    if args.profile and profile != args.profile:
        continue
    folder = directories / profile
    cfg = (folder / 'sdkconfig.h').read_text()
    for key in (f'ESPTOOLPY_FLASHMODE_{mode}', f'ESPTOOLPY_FLASHFREQ_{speed}M',
                f'SPIRAM_SPEED_{speed}M', 'SPIRAM_MODE_OCT', 'ESPTOOLPY_FLASHSIZE_16MB'):
        assert re.search(rf'^#define CONFIG_{key} 1$', cfg, re.M), (profile, key)
    if speed == 120:
        assert re.search(r'^#define CONFIG_SPI_FLASH_HPM_ENABLE 1$', cfg, re.M), profile
    header_mode = 'DOUT' if speed == 120 else 'DIO'
    for image in ('bootloader.bin', 'firmware.bin'):
        info = subprocess.check_output([args.esptool, 'image-info', str(folder / image)], text=True)
        assert 'Flash freq: 80m' in info and 'Flash size: 16MB' in info, (profile, image)
        assert f'Flash mode: {header_mode}' in info, (profile, image, 'expected the ROM-compatible header')
    kernel = (folder / 'xipImage').read_bytes()
    board_dtb = (folder / 'board.dtb').read_bytes()
    recovery = folder / 'recovery.dtb'
    uses_external_dtb = recovery.is_file()
    check_ownership = [sys.executable, str(Path(__file__).with_name('verify-firmware-linux-ownership.py')),
                       str(folder / 'vmlinux'), str(folder / 'firmware.elf')]
    if uses_external_dtb:
        check_ownership.append('--check-heap')
    subprocess.run(check_ownership, check=True)
    if uses_external_dtb:
        assert recovery.read_bytes() in kernel and board_dtb not in kernel, (profile, 'DTB pairing')
        assert b'\0boot_dtb\0' in (folder / 'firmware.elf').read_bytes(), (profile, 'firmware DTB support')
        assert 40 <= len(board_dtb) <= dtb_capacity, (profile, 'external DTB size')
        assert struct.unpack_from('>II', board_dtb) == (0xd00dfeed, len(board_dtb)), (profile, 'external DTB header')
    else:
        assert board_dtb in kernel, (profile, 'embedded DTB')
    check_idf_table(folder / 'partition-table.bin', protected)
    full = bytearray(b'\xff' * FLASH_BYTES)
    for start, (file, end) in limits.items():
        data = (folder / file).read_bytes()
        assert 0 < len(data) <= end - start, (profile, file)
        full[start:start + len(data)] = data
    if uses_external_dtb:
        full[dtb_offset:dtb_offset + len(board_dtb)] = board_dtb
    (release / name).write_bytes(full)
    checksums.append(f'{hashlib.sha256(full).hexdigest()}  {name}')
    print(f'PASS {profile}, generated timing, flash geometry, DTB pairing and SRAM ownership')
(release / 'SHA256SUMS').write_text('\n'.join(checksums) + '\n')
