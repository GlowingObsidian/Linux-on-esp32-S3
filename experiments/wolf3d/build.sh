#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 ]]; then
    echo "Usage: $0 WOLF3D_LIB_CHECKOUT OUTPUT_BINARY" >&2
    exit 2
fi

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
engine=$(cd -- "$1" && pwd)
output=$2
cache=${ESP32_BUILD_CACHE:-/work/refs/esp32-linux-build/build}
toolchain=$cache/crosstool-NG/builds/xtensa-esp32s3-linux-uclibcfdpic/bin
prefix=$toolchain/xtensa-esp32s3-linux-uclibcfdpic-
export XTENSA_GNU_CONFIG=$cache/xtensa-dynconfig/esp32s3.so

sources=()
while IFS= read -r source; do
    sources+=("$engine/$source")
done < "$engine/cmake/WGCoreSources.txt"

"${prefix}gcc" -Os -mfdpic -mauto-litpools -fPIC -ffunction-sections -fdata-sections \
    -D_GNU_SOURCE -DWOLF3D_STATIC -DWG_OPL_ENABLE_SILENT=1 -DWG_NANO_NO_AUDIO=1 \
    -I"$engine/include" -I"$engine/src" "${sources[@]}" \
    "$engine/src/WG_OPL.c" "$engine/src/WG_OPL_SILENT.c" "$here/nano_host.c" "$here/capture.c" \
    -Wl,--gc-sections,-z,stack-size=61440 -lm -o "$output"
