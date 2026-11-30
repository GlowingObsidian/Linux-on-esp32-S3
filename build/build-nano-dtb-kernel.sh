#!/usr/bin/env bash
# Build a prepared 16 MiB flash / 8 MiB PSRAM Nano kernel with two full trees.
set -euo pipefail

display=0
if [[ ${1:-} == --st7789 ]]; then
    display=1
    shift
fi
if [[ $# != 2 ]]; then
    echo "Usage: $0 [--st7789] PREPARED_KERNEL_DIR ARTIFACT_DIR" >&2
    exit 2
fi

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
kernel=$(cd -- "$1" && pwd)
artifacts=$2
cache=${ESP32_BUILD_CACHE:-/work/refs/esp32-linux-build/build}
prefix=$cache/crosstool-NG/builds/xtensa-esp32s3-linux-uclibcfdpic/bin/xtensa-esp32s3-linux-uclibcfdpic-
components=$cache/esp-hosted/esp_hosted_ng/esp/esp_driver/esp-idf/components
dts=$kernel/arch/xtensa/boot/dts
native=arduino-nano-esp32-external
recovery=esp32s3-n16r8-dio
nor_guard=$repo/new-files/board/espressif/esp32s3/patches/linux/0152-mtd-esp32s3-check-native-NOR-against-live-flash-partitions.patch

test -f "$dts/arduino-nano-esp32-wifi-iram.dts"
grep -qx 'CONFIG_MTD_ESP32S3_NOR=y' "$kernel/.config"
if ! patch -d "$kernel" --batch --force -R --dry-run -p1 < "$nor_guard" > /dev/null; then
    patch -d "$kernel" --batch --forward -p1 < "$nor_guard"
fi
python3 "$repo/build/nano_flash_layout.py" "$kernel"

export XTENSA_GNU_CONFIG=$cache/xtensa-dynconfig/esp32s3.so
export KBUILD_BUILD_USER=builder KBUILD_BUILD_HOST=esp32-repro KBUILD_BUILD_VERSION=1
mkdir -p "$artifacts"
cp "$repo/experiments/flash-guard/$native.dts" "$repo/experiments/flash-guard/$recovery.dts" \
    "$dts/"
config=("$kernel/scripts/config" --file "$kernel/.config" --keep-case)
"${config[@]}" --enable PARSE_BOOTPARAM \
    --set-str BUILTIN_DTB_NAME "$recovery"
if (( display )); then
    native=arduino-nano-esp32-st7789
    cp "$repo/experiments/flash-guard/$native.dts" "$dts/"
    python3 "$repo/build/apply-kernel-stack.py" "$kernel" \
        "$repo/new-files/board/espressif/esp32s3/patches/linux/0154-spi-esp32s3-prime-gdma-tx-before-starting-spi.patch" \
        "$repo/new-files/board/espressif/esp32s3/patches/linux/0155-spi-esp32s3-avoid-scheduler-delays-in-gdma-handshakes.patch" \
        "$repo/new-files/board/espressif/esp32s3/patches/linux/0156-spi-esp32s3-drain-late-irqs-only-on-dma-failure.patch" \
        "$repo/new-files/board/espressif/esp32s3/patches/linux/0157-kernfs-allow-dropping-unused-sysfs-dentries.patch" \
        "$repo/new-files/board/espressif/esp32s3/patches/linux/0158-spi-esp32s3-chain-tx-only-gdma-descriptors.patch" \
        "$repo/new-files/board/espressif/esp32s3/patches/linux/0159-spi-esp32s3-add-opt-in-PSRAM-GDMA-TX.patch" \
        "$repo/new-files/board/espressif/esp32s3/patches/linux/0160-spi-esp32s3-keep-Nano-panel-TX-in-PSRAM.patch" \
        "$repo/new-files/board/espressif/esp32s3/patches/linux/0161-esp32s3-serialize-psram-dma-and-cache-off-nor.patch" \
        "$repo/new-files/board/espressif/esp32s3/patches/linux/0162-xtensa-esp32s3-work-around-CACHE-126-on-writeback.patch"
    display_symbols=(SPI_ESP32 VT VT_CONSOLE FB FB_DEVICE FRAMEBUFFER_CONSOLE
                     STAGING FB_TFT FB_TFT_ST7789V BACKLIGHT_CLASS_DEVICE FONTS FONT_6x11)
    for symbol in "${display_symbols[@]}"; do
        "${config[@]}" --enable "$symbol"
    done
    "${config[@]}" --disable CONSOLE_TRANSLATIONS --disable FONT_8x8 \
        --disable FONT_8x16 --disable FONT_6x8 --disable LOGO --disable ESP32_GDMA
    # This flash-root profile uses cramfs and JFFS2. Omit ext4 to fit fbcon
    # plus fbtft inside the existing Linux partition.
    "${config[@]}" --disable EXT4_FS
fi
make -C "$kernel" ARCH=xtensa CROSS_COMPILE="$prefix" olddefconfig
grep -qx 'CONFIG_PARSE_BOOTPARAM=y' "$kernel/.config"
if (( display )); then
    for symbol in "${display_symbols[@]}"; do
        if ! grep -qx "CONFIG_$symbol=y" "$kernel/.config"; then
            echo "Display requires CONFIG_$symbol=y" >&2
            exit 1
        fi
    done
fi
make -C "$kernel" -j"${JOBS:-6}" ARCH=xtensa CROSS_COMPILE="$prefix" \
    ESP32_IDF_COMPONENTS="$components" xipImage "$native.dtb"

python3 - "$repo/build" "$kernel/arch/xtensa/boot/xipImage" <<'PY'
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from nano_flash_layout import read_layout

image_size = Path(sys.argv[2]).stat().st_size
limit = read_layout()[0]["linux"][1]
if image_size > limit:
    sys.exit(f"xipImage is {image_size} bytes and exceeds the Linux partition ({limit} bytes)")
PY

cp "$kernel/arch/xtensa/boot/xipImage" "$kernel/vmlinux" "$kernel/System.map" "$artifacts/"
cp "$kernel/.config" "$artifacts/kernel.config"
cp "$dts/$native.dtb" "$artifacts/board.dtb"
cp "$dts/$recovery.dtb" "$artifacts/recovery.dtb"
"${prefix}objdump" -d --disassemble=esp32s3_nor_entry "$artifacts/vmlinux" > "$artifacts/nor-template.dis"
python3 "$repo/build/test-flash-nor.py" "$artifacts"
if (( display )); then
    "${prefix}objdump" -d --disassemble=esp32_dcache_writeback_frozen \
        "$artifacts/vmlinux" > "$artifacts/dcache-writeback.dis"
    python3 "$repo/build/verify-esp32-dcache-writeback.py" "$artifacts"
    "${prefix}gcc" -Os -mfdpic -mauto-litpools -fPIC -ffunction-sections -fdata-sections \
        -std=gnu17 -Wall -Wextra -Werror -Wl,--gc-sections,-z,stack-size=65536 \
        "$repo/new-files/board/espressif/esp32s3/fbtest/fbdemo.c" -o "$artifacts/fbdemo"
fi
