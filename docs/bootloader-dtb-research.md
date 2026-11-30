# External DTB and U-Boot feasibility

U-Boot research and the ESP-IDF handoff implementation.

The current board's full merged tree is archived at
`build-output/wifi-smp-audit/wlan0-user-control/current-device-tree.dts`.
It was decompiled from the exact flashed DTB, not reconstructed from includes.

## Findings

Upstream U-Boot was inspected at
`83b1ec64ede9998566e6a82b22848c20a33f4aff`. Its Xtensa target menu contains
XTFPGA and QEMU Xtensa Virt. That provides architecture support but no existing
ESP32-S3 target in that menu. A basic S3 U-Boot needs a board/SoC port and boot
packaging, flash/PSRAM/cache/clock/console setup, correct Xtensa core overlay,
and the Linux handoff/vector reservation contract. It is not a defconfig swap.

Its `arch/xtensa/lib/bootm.c` already emits BP_TAG_FDT, and the configured
Linux kernel's `arch/xtensa/kernel/setup.c:parse_tag_fdt` parses that tag.
Thus an external DTB can be supplied using an existing Xtensa boot protocol.
This feature does not inherently require U-Boot.

## External DTB handoff

The factory app reads an optional raw DTB at flash offset `0x009000`. The
slot ends at `0x00CFFF` and holds up to 16 KiB. It lies between the
partition table sector and the factory slot. Kernel builds using
`build/build-wifi-kernel.sh` export the matching `board.dtb`.

The factory app reads the slot before stopping IDF timers and changing
the flash and PSRAM mappings. It checks the version 17-compatible FDT
header, block boundaries, memory reservation terminator, and structure
tokens. The internal DRAM buffer stays addressable across the remap.
The app adds `BP_TAG_FDT` to its boot-tag list. Xtensa Linux reads the tag
with `CONFIG_PARSE_BOOTPARAM=y` and copies the supplied tree in
`setup_arch()` before SMP startup. An erased slot, a failed flash read,
or a malformed blob leaves Linux using its embedded DTB.

### Nano and recovery trees

`build/build-nano-dtb-kernel.sh PREPARED_KERNEL_DIR ARTIFACT_DIR` builds
the two trees from a prepared 16 MiB flash and 8 MiB PSRAM kernel tree.
Use a disposable copy of the prepared kernel because the build changes
its built-in DTB selection. The resulting `xipImage` embeds the existing
N16R8 recovery tree and the build exports it as `recovery.dtb`. The
recovery tree provides the console, PSRAM, CPU and flash layout for this
profile. It disables the Nano I²C wiring and omits the Nano LEDs.

The separate `board.dtb` is a full Nano tree. It carries the Nano pin
configuration and reports Arduino, Arduino Nano ESP32, Espressif Systems,
ESP32-S3, Cadence/Tensilica and Xtensa LX7. A known per-board serial can
be added to a copy with `fdtput -t s board.dtb / serial-number "$serial"`
before packaging or writing the DTB. The shared artifact leaves it absent.

`build/package-flash-profiles.py` includes `board.dtb` in the raw slot
when the profile includes `recovery.dtb`. It checks that the recovery
tree is embedded and the firmware contains DTB handoff support.

For board acceptance, read `/sys/firmware/devicetree/base/model`. The
external tree reports `Arduino Nano ESP32` and the built-in recovery tree
reports `Espressif ESP32-S3 N16R8`. Confirm the latter with an empty slot
and a malformed blob. Verify the actual flash layout and save prior
contents before writing anything to the slot.

The actual removed firmware excerpt visibly loaded `/etc/cmdline`. Older
repository prose also mentions `/etc/board.dtb`; verify its exact original
reader/entry path before claiming that code can simply be switched back on.
The early tiny-JFFS2 reader's compression limitations matter if it supplies
the DTB: a compressed JFFS2 node cannot be treated as raw FDT data.

## Required validation

- Check FDT magic, bounded totalsize, version/structure and storage read errors.
- Reserve a DTB buffer outside live kernel data/stack/XIP ranges; validate its
  lifetime across data relocation, memblock initialization and tree unflattening.
- Preserve the boot memory map, Linux flash entry, vectors, CPU startup and
  required peripheral ownership. An external tree can still describe them wrong.
- Verify missing/corrupt DTB fallback, bootargs override behavior and ability
  to recover without a working writable filesystem.
- Any changed handoff ELF requires rechecking `space_for_vectors`, kernel
  CONFIG_VECTORS_ADDR and every occupied SRAM/I-bus alias. Do not flash a
  newly linked firmware alongside the old kernel without those checks.

`build/test-firmware-handoff.py` exercises the tag layout and fallback using
the actual handoff source with mocked flash reads and memory mappings.

## Primary sources

- https://docs.u-boot.org/en/stable/arch/xtensa.html
- https://github.com/u-boot/u-boot/blob/83b1ec64ede9998566e6a82b22848c20a33f4aff/arch/xtensa/Kconfig
- https://github.com/u-boot/u-boot/blob/83b1ec64ede9998566e6a82b22848c20a33f4aff/arch/xtensa/lib/bootm.c

Pinned upstream source snapshots are in `build-output/flash-rw-research/uboot/`.
