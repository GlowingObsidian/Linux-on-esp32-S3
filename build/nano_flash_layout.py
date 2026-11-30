#!/usr/bin/env python3
"""Derive the Nano's Linux flash layout from the ESP-IDF partition CSV."""
import argparse
import csv
from pathlib import Path
import re
import struct

PARTITION_CSV = (Path(__file__).resolve().parent.parent / "new-files" / "esp-hosted" /
                 "network_adapter" / "partition_table.esp32s3.16m8r")
FLASH_BYTES = 0x1000000
ERASE_BYTES = 0x10000
FLASH_BASE = 0x42000000


def read_layout(table=PARTITION_CSV):
    protected = {}
    with table.open(newline="") as stream:
        for row in csv.reader(stream):
            if not row or not row[0].strip() or row[0].lstrip().startswith("#"):
                continue
            name = row[0].strip()
            if (len(row) < 5 or not re.fullmatch(r"[a-zA-Z0-9_-]{1,16}", name)
                    or name in protected or name in ("etc", "home")):
                raise ValueError(f"{table}: invalid or duplicate partition {name}")
            start, size = (int(field.strip(), 0) for field in row[3:5])
            if (start < 0x10000 or size <= 0 or (start | size) % 0x1000
                    or start + size > FLASH_BYTES):
                raise ValueError(f"{table}: invalid flash range for {name}")
            protected[name] = (start, size)

    for name in ("factory", "linux", "rootfs"):
        if name not in protected:
            raise ValueError(f"{table}: missing {name} partition")
    etc_start = sum(protected["factory"])
    home_start = sum(protected["rootfs"])
    writable = {
        "etc": (etc_start, protected["linux"][0] - etc_start),
        "home": (home_start, FLASH_BYTES - home_start),
    }
    for name, (start, size) in writable.items():
        if size <= 0 or (start | size) % ERASE_BYTES:
            raise ValueError(f"{table}: {name} must span whole 64 KiB erase blocks")

    end = 0x10000
    for name, (start, size) in sorted((protected | writable).items(), key=lambda item: item[1][0]):
        if start < end:
            raise ValueError(f"{table}: {name} overlaps an earlier partition")
        end = start + size
    return protected, writable


def check_idf_table(path, protected):
    entries = {}
    for magic, _, _, start, size, label, _ in struct.iter_unpack("<HBBII16sI", path.read_bytes()):
        if magic != 0x50AA:
            break
        name = label.split(b"\0", 1)[0].decode("ascii")
        if name in entries:
            raise ValueError(f"{path}: duplicate partition {name}")
        entries[name] = (start, size)
    if entries != protected:
        raise ValueError(f"{path}: partition ranges differ from {PARTITION_CSV.name}")


def write_if_changed(path, contents):
    if not path.exists() or path.read_text() != contents:
        path.write_text(contents)


def configure_kernel(kernel):
    protected, writable = read_layout()
    header = kernel / "drivers/mtd/devices/esp32s3-flash-nor.h"
    source = header.read_text()
    for part, (start, size) in writable.items():
        for suffix, value in (("BASE", start), ("BYTES", size)):
            macro = f"#define FN_{part.upper()}_{suffix} "
            source, count = re.subn(rf"^{macro}0x[0-9a-fA-F]+U$", f"{macro}0x{value:08x}U",
                                    source, flags=re.M)
            if count != 1:
                raise ValueError(f"{header}: expected one definition of {macro.split()[1]}")

    nodes = []
    for name, (start, size) in sorted(protected.items(), key=lambda item: item[1][0]):
        nodes += [
            f"\t\tpartition@{start:x} {{",
            f'\t\t\tlabel = "{name}";',
            f"\t\t\treg = <0x{start:08x} 0x{size:08x}>;",
            "\t\t\tread-only;",
            "\t\t};",
        ]
    dtsi = [
        f"/* Generated from {PARTITION_CSV.name} */",
        "&{/soc/flash@42000000} {",
        "\t/delete-node/ partitions;",
        "\tpartitions {",
        '\t\tcompatible = "fixed-partitions";',
        "\t\t#address-cells = <1>;",
        "\t\t#size-cells = <1>;",
        *nodes,
        "\t};", "};", "",
    ]
    load = f"0x{FLASH_BASE + protected['linux'][0]:08x}"
    if f"CONFIG_KERNEL_LOAD_ADDRESS={load}" not in (kernel / ".config").read_text().splitlines():
        raise ValueError(f"kernel load address must match the Linux partition at {load}")
    write_if_changed(header, source)
    write_if_changed(kernel / "arch/xtensa/boot/dts/nano-flash-partitions.dtsi", "\n".join(dtsi))
    for name, (start, size) in (protected | writable).items():
        print(f"{name:8} 0x{start:06x}–0x{start + size - 1:06x} ({size} bytes)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kernel", type=Path)
    try:
        configure_kernel(parser.parse_args().kernel)
    except (ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")
