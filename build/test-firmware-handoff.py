#!/usr/bin/env python3
"""Run the real handoff C flow against a lazy IDF mmap/munmap model.

Hardware registers, IDF services and the final Xtensa jump are mocked. The
handoff body and init_linux_mmap are taken from the supplied actual sources.
This proves the ordering regression, not electrical/cache timing on silicon.
"""
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile


def function(source, name):
    match = re.search(r"^.*\b" + name + r"\([^;{}]*\)\s*\{", source, re.M)
    if not match:
        raise ValueError(name)
    start = source.index("{", match.start())
    depth = 1
    end = start + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[match.start():end]


PREFIX = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <setjmp.h>
#define CONFIG_IDF_TARGET_ESP32S3 1
#define CONFIG_LINUX_PSRAM_8M 1
#define CONFIG_LINUX_COMMAND_LINE 1
#define IRAM_ATTR
#define SOC_SYSTIMER_ALARM_NUM 3
#define ESP_PARTITION_TYPE_ANY 0
#define ESP_PARTITION_SUBTYPE_ANY 0
#define BP_TAG_FIRST 0x7b0b
#define BP_TAG_LAST 0x7e0b
#define BP_TAG_FDT 0x1006
#define CMDLINE_MAX 260
struct bp_tag { uint16_t id, size; uint32_t data[]; };
#define N_TAGS (3 + CMDLINE_MAX / sizeof(struct bp_tag))
static char space_for_vectors[4096];
static uint32_t mmu[512];
#define DR_REG_MMU_TABLE ((uintptr_t)mmu)
static uint32_t first_free_mmu = ~0U;
static bool missing, jumped;
static bool irqs_masked;
static bool icache_on = true, dcache_on = true, table_cached, psram_dirty = true;
static unsigned cache_writebacks, cache_disables;
static unsigned psram_backing;
static void Cache_WriteBack_All(void) {
    assert(icache_on && dcache_on);
    psram_backing = 0x13579bdf;
    psram_dirty = false;
    cache_writebacks++;
}
static unsigned Cache_Disable_ICache(void) {
    assert(icache_on && !psram_dirty);
    icache_on = false; cache_disables++; return 5;
}
static unsigned Cache_Disable_DCache(void) {
    assert(!icache_on && dcache_on && !psram_dirty);
    dcache_on = false; table_cached = false; cache_disables++; return 9;
}
static void Cache_Enable_DCache(unsigned flag) {
    assert(!icache_on && !dcache_on && flag == 9);
    for (unsigned i = 3; i < 256; ++i) assert(mmu[i] == i);
    dcache_on = true;
}
static void Cache_Enable_ICache(unsigned flag) {
    assert(!icache_on && dcache_on && flag == 5);
    icache_on = true;
}
static unsigned timer_enable[3], timer_irq[3], timer_pending[3];
static int SYSTIMER, TIMERG0, TIMERG1;
enum { WDT_MWDT0, WDT_MWDT1 };
typedef struct { int inst; void *mwdt_dev; } wdt_hal_context_t;
#define wdt_hal_write_protect_disable(x) ((void)(x))
#define wdt_hal_disable(x) ((void)(x))
#define wdt_hal_write_protect_enable(x) ((void)(x))
static void esp_timer_deinit(void) { timer_enable[2] = timer_irq[2] = 0; }
static void systimer_ll_enable_alarm(void *d, unsigned a, bool e) { (void)d; timer_enable[a] = e; }
static void systimer_ll_enable_alarm_int(void *d, unsigned a, bool e) { (void)d; timer_irq[a] = e; }
static void systimer_ll_clear_alarm_int(void *d, unsigned a) { (void)d; timer_pending[a] = 0; }
static void mock_mask_irq(void) { irqs_masked = true; }
static void mock_restore_irq(void) { irqs_masked = false; }
static jmp_buf abort_env;
static void test_abort(void) { longjmp(abort_env, 1); }
#define abort test_abort
static int mock_locked_printf(const char *fmt, ...) {
    (void)fmt;
    if (irqs_masked) test_abort(); /* IDF rejects recursive stdio locks in ISR context. */
    return 0;
}
static int esp_rom_printf(const char *fmt, ...) {
    (void)fmt;
    assert(icache_on && dcache_on);
    return 0; /* ROM output does not use FreeRTOS/newlib locks. */
}
#define printf mock_locked_printf
typedef struct { unsigned address; } esp_partition_t;
typedef void *esp_partition_iterator_t;
static const esp_partition_t linux_partition = { .address = 0x140000 };
static esp_partition_iterator_t esp_partition_find(int type, int subtype, const char *name) {
    (void)type; (void)subtype; assert(!strcmp(name, "linux"));
    if (missing) return NULL;
    /* IDF's existing allocator does not know init_linux_mmap changed its
     * free page: load_partitions maps a table page and unmaps it afterward. */
    mmu[0x83] = 0;
    table_cached = true;
    mmu[0x83] = 0x4000;
    return (void *)&linux_partition;
}
static const esp_partition_t *esp_partition_get(esp_partition_iterator_t it) { return it; }
#if EXPECT_DTB_SUPPORT
#define ESP_OK 0
struct fdt_header {
    uint32_t magic, totalsize, off_dt_struct, off_dt_strings, off_mem_rsvmap;
    uint32_t version, last_comp_version, boot_cpuid_phys, size_dt_strings, size_dt_struct;
};
static uint8_t flash_dtb[0x4000];
static bool expect_external, fail_read;
static void *dtb_read_buffer;
static int esp_flash_read(void *chip, void *buffer, uint32_t offset, uint32_t size) {
    assert(!chip && !irqs_masked && icache_on && dcache_on);
    assert(offset == 0x9000 && size == sizeof(flash_dtb));
    assert((uintptr_t)buffer % 8 == 0);
    if (fail_read) return 1;
    memcpy(buffer, flash_dtb, size);
    dtb_read_buffer = buffer;
    return ESP_OK;
}
#endif
static void mock_jump(const void *linux, struct bp_tag *tags) {
    assert(icache_on && dcache_on);
    assert((uintptr_t)linux == 0x42140000);
    assert(tags[0].id == BP_TAG_FIRST);
#if EXPECT_DTB_SUPPORT
    if (expect_external) {
        assert(dtb_read_buffer && tags[1].id == BP_TAG_FDT && tags[1].size == sizeof(uint32_t));
        uint32_t address;
        memcpy(&address, &tags[2], sizeof(address));
        assert(address == (uint32_t)(uintptr_t)dtb_read_buffer && tags[3].id == BP_TAG_LAST);
        assert(!memcmp(dtb_read_buffer, flash_dtb, sizeof(flash_dtb)));
    } else {
        assert(tags[1].id == BP_TAG_LAST && tags[1].size == 0);
    }
#else
    assert(tags[N_TAGS - 1].id == BP_TAG_LAST);
#endif
    jumped = true;
}
'''

MAIN = r'''
int main(int argc, char **argv) {
#if EXPECT_DTB_SUPPORT
    assert(argc == 3);
    FILE *fixture = fopen(argv[1], "rb");
    assert(fixture);
    memset(flash_dtb, 0xff, sizeof(flash_dtb));
    fread(flash_dtb, 1, sizeof(flash_dtb), fixture);
    assert(!ferror(fixture));
    fclose(fixture);
    expect_external = !strcmp(argv[2], "external");
    fail_read = !strcmp(argv[2], "read-error");
#else
    assert(argc == 1);
    (void)argv;
#endif
    for (unsigned i = 0; i < 512; ++i) mmu[i] = 0x4000;
    mmu[0] = 2; mmu[1] = 3; mmu[2] = 1;
    /* IDF reserves its three firmware pages, then the Nano's eight MiB of
     * PSRAM. Its first dynamic flash slot is therefore entry 0x83. */
    for (unsigned i = 3; i < 0x83; ++i) mmu[i] = 0x8000 + i - 3;
    for (unsigned a = 0; a < 3; ++a) timer_enable[a] = timer_irq[a] = timer_pending[a] = 1;
    if (setjmp(abort_env)) {
        assert(EXPECT_BOOT_ABORT && !jumped && irqs_masked && icache_on && dcache_on);
        return 0;
    }
    map_flash_and_go();
    assert(!EXPECT_BOOT_ABORT);
    assert(jumped);
    for (unsigned i = 3; i < 256; ++i)
        assert(mmu[i] == ((EXPECT_BAD && i == 0x83) ? 0x4000 : i));
    for (unsigned i = 0x100; i < 0x180; ++i) assert(mmu[i] == 0x4000);
    for (unsigned i = 0x180; i < 0x200; ++i) assert(mmu[i] == 0x8000 + (i & 0x7f));
    assert(table_cached == !EXPECT_CACHE_FIX);
    if (EXPECT_CACHE_FIX) {
        assert(!psram_dirty && psram_backing == 0x13579bdf);
        assert(cache_writebacks == 1 && cache_disables == 2);
    }
    if (!EXPECT_BAD) {
        for (unsigned a = 0; a < 3; ++a)
            assert(!timer_enable[a] && !timer_irq[a] && !timer_pending[a]);
        missing = true; jumped = false;
        mmu[0x83] = 0x4000;
        if (!setjmp(abort_env)) { map_flash_and_go(); return 3; }
        assert(!jumped && mmu[0x83] == 0x4000);
        if (EXPECT_CACHE_FIX) {
            missing = false;
            irqs_masked = false;
            unsigned before_writebacks = cache_writebacks;
            mmu[0x20] = 0x20; /* A flash page after the PSRAM/free prefix. */
            if (!setjmp(abort_env)) { map_flash_and_go(); return 4; }
            assert(!jumped && mmu[3] == 3 && mmu[0x83] == 0x4000);
            assert(cache_writebacks == before_writebacks && icache_on && dcache_on);
        }
    }
    return 0;
}
'''


def dtb_cases():
    words = struct.Struct('>10I')
    tree = struct.pack('>5I', 1, 0, 3, 5, 0) + b'Nano\0\0\0\0' + struct.pack('>2I', 2, 9)
    names = b'model\0'
    valid = (words.pack(0xd00dfeed, 56 + len(tree) + len(names), 56, 56 + len(tree),
                        40, 17, 16, 0, len(names), len(tree))
             + bytes(16) + tree + names)
    yield 'external', valid, 'external'
    yield 'empty', b'', 'fallback'
    yield 'read-error', valid, 'read-error'
    yield 'truncated', valid[:-1], 'fallback'
    for name, offset, value in (
            ('wrong-magic', 0, 0),
            ('oversize', 4, 0x4001),
            ('overlap', 12, 56),
            ('unterminated-reservations', 40, 1),
            ('invalid-token', 56, 8),
            ('property-outside-node', 56, 3),
            ('oversize-property', 68, 0xffffffff),
            ('unknown-property-name', 72, len(names)),
            ('missing-end', 88, 4)):
        blob = bytearray(valid)
        struct.pack_into('>I', blob, offset, value)
        yield name, blob, 'fallback'


before, after, ll_before, ll_after, bad_console, ll_bad_console = (Path(arg).read_text() for arg in sys.argv[1:])
with tempfile.TemporaryDirectory(prefix="handoff-model-") as tmp:
    for label, source, ll, expected, cache_fix, boot_abort in (
            ("before", before, ll_before, 1, 0, 0),
            ("bad-console", bad_console, ll_bad_console, 0, 1, 1),
            ("after", after, ll_after, 0, 1, 0)):
        body = function(source, "map_flash_and_go")
        masking = 'mock_restore_irq();' if 'wsr a2, ps' in body else 'mock_mask_irq();'
        body = re.sub(r'__asm__\s+__volatile__\s*\(.*?\);', masking, body, flags=re.S)
        body = re.sub(r'asm\s+volatile\s*\(.*?\);', 'mock_jump(linux, tag); return;', body, flags=re.S)
        model = PREFIX + function(source, "find_partition") + "\n"
        dtb_support = 'static bool load_boot_dtb(void)' in source
        if dtb_support:
            start = source.index('#define BOOT_DTB_OFFSET ')
            model += source[start:source.index('\n#endif', start)] + '\n'
        mmap_body = function(ll, "init_linux_mmap")
        mmap_body = re.sub(r'__asm__\s+__volatile__\s*\(.*?\);', '(void)0;', mmap_body, flags=re.S)
        model += mmap_body + "\n" + body + "\n" + MAIN
        cfile = Path(tmp) / f"{label}.c"
        exe = Path(tmp) / label
        cfile.write_text(model)
        subprocess.run(["cc", "-std=gnu17", "-O2", f"-DEXPECT_BAD={expected}",
                        f"-DEXPECT_CACHE_FIX={cache_fix}",
                        f"-DEXPECT_BOOT_ABORT={boot_abort}",
                        f"-DEXPECT_DTB_SUPPORT={int(dtb_support)}",
                        *(["-fsanitize=address,undefined", "-fno-sanitize-recover=all"] if dtb_support else []),
                        str(cfile), "-o", str(exe)], check=True)
        if dtb_support:
            for name, blob, expected_result in dtb_cases():
                fixture = Path(tmp) / (name + '.dtb')
                fixture.write_bytes(blob)
                subprocess.run([str(exe), str(fixture), expected_result], check=True, stdout=subprocess.DEVNULL)
        else:
            subprocess.run([str(exe)], check=True, stdout=subprocess.DEVNULL)
print("PASS: reproduced original invalid entry 0x83 and the exact masked-IRQ stdio abort; ROM output reaches Linux with every mapping/cache mode preserved, dirty-data writeback, stopped alarms and fail-closed preflight")
if 'static bool load_boot_dtb(void)' in after:
    print('PASS: passed the validated DTB in BP_TAG_FDT and used the built-in DTB on failed flash reads, empty slots, and malformed blobs')
