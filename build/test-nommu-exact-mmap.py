#!/usr/bin/env python3
"""Exercise the no-MMU allocation fallback from a patched mm/page_alloc.c."""

from pathlib import Path
import subprocess
import sys
import tempfile


source = Path(sys.argv[1]).read_text()
entry = source.index("void *alloc_nommu_mmap_noprof(")
marker = "#ifdef CONFIG_NOMMU_EXACT_MMAP\n"
start = source.rindex(marker, 0, entry) + len(marker)
end = source.index("\n#endif", entry)
allocator = source[start:end]
features = "#define TEST_CACHE_RECLAIM 1\n" if "nommu_mmap_evict_range" in allocator else ""

shim = r"""
#include <assert.h>
#include <limits.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>

typedef unsigned int gfp_t;
#define PAGE_SHIFT 12
#define PAGE_SIZE (1UL << PAGE_SHIFT)
#define SZ_16M (16UL << 20)
#define ZONE_NORMAL 0
#define PAGE_ALLOC_COSTLY_ORDER 3
#define MAX_PAGE_ORDER 10
#define __GFP_NOWARN 1
#define __GFP_DIRECT_RECLAIM 2
#define __GFP_FS 4
#define GFP_RECLAIM_FILE (__GFP_DIRECT_RECLAIM | __GFP_FS)
#define FPI_NONE 0
#define PAGES 64
#define DIV_ROUND_UP(n, d) (((n) + (d) - 1) / (d))
#define unlikely(x) (x)
#define min(a, b) ((a) < (b) ? (a) : (b))
#define ilog2(n) (8 * sizeof(unsigned long) - 1 - __builtin_clzl(n))

struct list_head { struct list_head *next, *prev; };
struct page {
    struct list_head buddy_list;
    unsigned int order;
    unsigned int private;
    int mt;
    bool buddy;
    enum { BUSY, FREE, CLAIMED, LIVE, FILE_CACHE, DEFERRED } state;
    bool dirty, writeback, locked, pinned, unevictable, compound, swapbacked;
    bool dirty_on_lock, evicted;
    unsigned int references;
};
struct zone { unsigned long zone_start_pfn, spanned_pages, free, min; bool lock; };
static struct { struct zone node_zones[1]; } node;
static struct zone *zone = &node.node_zones[0];
static struct page pages[PAGES];
static unsigned char ram[PAGES][PAGE_SIZE];
static const gfp_t gfp_allowed_mask = ~0U;
static gfp_t last_gfp;
static unsigned long charged;
static unsigned int scans;
static int corrupt_pfn;
static bool ordinary_succeeds;

#define NODE_DATA(n) (&node)
#define zone_end_pfn(z) ((z)->zone_start_pfn + (z)->spanned_pages)
#define pfn_to_page(pfn) (&pages[pfn])
#define page_to_pfn(page) ((unsigned long)((page) - pages))
#define page_zone(page) (zone)
#define PageBuddy(page) ((page)->buddy)
#define buddy_order(page) ((page)->order)
#define get_pageblock_migratetype(page) ((page)->mt)
#define migratetype_is_mergeable(mt) ((mt) == 0)
#define min_wmark_pages(z) ((z)->min)
#define page_address(page) ((void *)ram[page_to_pfn(page)])
#define current_gfp_context(gfp) (gfp)
#define gfp_migratetype(gfp) 0
#define page_private(page) ((page)->private)
#define set_page_private(page, n) ((page)->private = (n))
#define trace_mm_page_alloc(page, order, gfp, mt) assert(!zone->lock)
#define __count_zid_vm_events(event, zid, nr) (charged += (nr))
#define spin_lock_irqsave(l, flags) do { assert(!*(l)); *(l) = true; (flags) = 0; } while (0)
#define spin_unlock_irqrestore(l, flags) do { assert(*(l) && !(flags)); *(l) = false; } while (0)
#define LIST_HEAD(h) struct list_head h = { &(h), &(h) }
#define list_for_each_entry_safe(p, n, h, member)                                \
    for ((p) = (struct page *)(h)->next, (n) = (struct page *)(p)->member.next;  \
         &(p)->member != (h);                                                   \
         (p) = (n), (n) = (struct page *)(n)->member.next)

static void list_add_tail(struct list_head *item, struct list_head *head)
{
    item->prev = head->prev;
    item->next = head;
    head->prev->next = item;
    head->prev = item;
}

static void list_del_init(struct list_head *item)
{
    item->next->prev = item->prev;
    item->prev->next = item->next;
    item->next = item->prev = item;
}

static unsigned int get_order(size_t size)
{
    const unsigned long nr = DIV_ROUND_UP(size, PAGE_SIZE);
    unsigned int order = 0;
    while ((1UL << order) < nr)
        order++;
    return order;
}

static void *alloc_pages_exact_noprof(size_t size, gfp_t flags)
{
    assert(size && !zone->lock);
    last_gfp = flags;
    return ordinary_succeeds ? ram[0] : NULL;
}

static bool pfn_valid(unsigned long pfn)
{
    scans++;
    return pfn < PAGES;
}

static bool zone_watermark_ok(struct zone *z, int order, unsigned long mark,
                              int zid, int flags)
{
    assert(z == zone && z->lock && !order && !zid && !flags);
    return z->free > mark;
}

static void add_free(unsigned long start, unsigned int order, int mt)
{
    assert(start % (1UL << order) == 0 && start + (1UL << order) <= PAGES);
    for (unsigned int i = 0; i < (1U << order); i++) {
        assert(pages[start + i].state == BUSY || pages[start + i].state == CLAIMED);
        pages[start + i].state = FREE;
        pages[start + i].mt = mt;
    }
    pages[start].buddy = true;
    pages[start].order = order;
    zone->free += 1UL << order;
}

static void page_del_and_expand(struct zone *z, struct page *page,
                                unsigned int low, unsigned int high, int mt)
{
    assert(z == zone && z->lock && page->buddy && page->order == high);
    assert(page->mt == mt && mt == 0 && low <= high);
    page->buddy = false;
    z->free -= 1UL << high;
    for (unsigned int i = 0; i < (1U << high); i++) {
        assert(page[i].state == FREE);
        page[i].state = CLAIMED;
    }
    while (high > low) {
        high--;
        add_free(page_to_pfn(page) + (1UL << high), high, mt);
    }
}

static bool check_new_pages(struct page *page, unsigned int order)
{
    assert(zone->lock && page->state == CLAIMED);
    return corrupt_pfn >= 0 && (unsigned long)corrupt_pfn >= page_to_pfn(page)
        && (unsigned long)corrupt_pfn < page_to_pfn(page) + (1UL << order);
}

static void prep_new_page(struct page *page, unsigned int order, gfp_t gfp, int flags)
{
    assert(!zone->lock && !(gfp & ~GFP_RECLAIM_FILE) && !flags);
    for (unsigned int i = 0; i < (1U << order); i++)
        assert(page[i].state == CLAIMED && !page[i].buddy);
    page->private = 0;
}

static void set_page_refcounted(struct page *page)
{
    assert(!zone->lock && page->state == CLAIMED);
    page->state = LIVE;
}

static void split_page(struct page *page, unsigned int order)
{
    assert(page->state == LIVE);
    for (unsigned int i = 1; i < (1U << order); i++)
        set_page_refcounted(page + i);
}

static void __free_one_page(struct page *page, unsigned long pfn, struct zone *z,
                            unsigned int order, int mt, int flags)
{
    assert(z == zone && z->lock && !flags && page == pfn_to_page(pfn));
    add_free(pfn, order, mt);
}

#ifdef TEST_CACHE_RECLAIM
#define PF_MEMALLOC 1
#define SWAP_CLUSTER_MAX 32
#define IS_ALIGNED(n, a) (!((n) & ((a) - 1)))
#define buddy_order_unsafe(page) buddy_order(page)
#define gfp_has_flags(mask, required) (((mask) & (required)) == (required))

struct folio { struct page page; };
struct address_space { int unused; };
static struct address_space file_mapping;
static struct { unsigned int flags; } task;
static bool reclaim_held;
typedef long atomic_long_t;

#define current (&task)
#define PageCompound(p) ((p)->compound)
#define folio_test_lru(f) ((f)->page.state == FILE_CACHE)
#define folio_is_file_lru(f) (!(f)->page.swapbacked)
#define folio_test_unevictable(f) ((f)->page.unevictable)
#define folio_test_dirty(f) ((f)->page.dirty)
#define folio_test_writeback(f) ((f)->page.writeback)
#define atomic_long_add(n, counter) (*(counter) += (n))
#define cond_resched() assert(!zone->lock && !reclaim_held)
#define fatal_signal_pending(task) false

static void fs_reclaim_acquire(gfp_t gfp)
{
    assert(gfp_has_flags(gfp, GFP_RECLAIM_FILE) && !zone->lock && !reclaim_held);
    reclaim_held = true;
}

static unsigned int memalloc_noreclaim_save(void)
{
    unsigned int flags = current->flags;
    assert(reclaim_held);
    current->flags |= PF_MEMALLOC;
    return flags;
}

static void memalloc_noreclaim_restore(unsigned int flags)
{
    current->flags = flags;
}

static void fs_reclaim_release(gfp_t gfp)
{
    assert(gfp_has_flags(gfp, GFP_RECLAIM_FILE) && reclaim_held);
    assert(!(current->flags & PF_MEMALLOC));
    reclaim_held = false;
}

static struct folio *folio_get_nontail_page(struct page *page)
{
    assert(!zone->lock && reclaim_held && page->state == FILE_CACHE);
    page->references++;
    return (struct folio *)page;
}

static bool folio_trylock(struct folio *folio)
{
    if (folio->page.locked)
        return false;
    folio->page.locked = true;
    if (folio->page.dirty_on_lock)
        folio->page.dirty = true;
    return true;
}

static void folio_unlock(struct folio *folio)
{
    assert(folio->page.locked);
    folio->page.locked = false;
}

static struct address_space *folio_mapping(struct folio *folio)
{
    assert(folio->page.state == FILE_CACHE && folio->page.locked);
    return &file_mapping;
}

static long mapping_evict_folio(struct address_space *mapping, struct folio *folio)
{
    struct page *page = &folio->page;
    assert(mapping == &file_mapping && page->locked && page->references == 1);
    assert(!zone->lock && reclaim_held && (current->flags & PF_MEMALLOC));
    assert(!page->dirty && !page->writeback && !page->unevictable);
    if (page->pinned)
        return 0;
    page->evicted = true;
    return 1;
}

static void folio_put(struct folio *folio)
{
    struct page *page = &folio->page;
    assert(page->references == 1 && !zone->lock);
    page->references--;
    if (page->evicted)
        page->state = DEFERRED;
}

static void lru_add_drain(void)
{
    assert(!zone->lock && !reclaim_held);
}

static void drain_all_pages(struct zone *drained)
{
    assert(drained == zone && !zone->lock && !reclaim_held);
    for (unsigned int pfn = 0; pfn < PAGES; pfn++) {
        if (pages[pfn].state == DEFERRED) {
            pages[pfn].state = BUSY;
            add_free(pfn, 0, 0);
        }
    }
}
#endif
"""

tests = r"""
static void setup(void)
{
    memset(pages, 0, sizeof(pages));
    *zone = (struct zone){.spanned_pages = PAGES};
    charged = scans = 0;
    corrupt_pfn = -1;
    ordinary_succeeds = false;
#ifdef TEST_CACHE_RECLAIM
    current->flags = 0;
    nommu_mmap_exact_pages = nommu_mmap_reclaimed_pages = 0;
    assert(!reclaim_held);
#endif
}

int main(void)
{
    setup();
    ordinary_succeeds = true;
    assert(alloc_nommu_mmap_noprof(9 * PAGE_SIZE, 0) == ram[0]);
    assert(scans == 0 && charged == 0 && last_gfp == __GFP_NOWARN);
    assert(alloc_nommu_mmap_noprof(8 * PAGE_SIZE, 0) == ram[0]);
    assert(scans == 0 && last_gfp == 0);
    puts("PASS: ordinary success and small mappings keep the standard allocator");

    setup();
    add_free(8, 3, 0);
    add_free(16, 2, 0);
    assert(alloc_nommu_mmap_noprof(9 * PAGE_SIZE, 0) == ram[8]);
    for (int pfn = 8; pfn <= 16; pfn++)
        assert(pages[pfn].state == LIVE);
    assert(charged == 9 && zone->free == 3 && !zone->lock);
    assert(pages[17].buddy && pages[17].order == 0);
    assert(pages[18].buddy && pages[18].order == 1);
    puts("PASS: 36 KiB mapping spans two blocks and leaves the unneeded pages free");

    setup();
    add_free(16, 4, 0);
    add_free(32, 4, 0);
    add_free(48, 0, 0);
    assert(alloc_nommu_mmap_noprof(32 * PAGE_SIZE, 0) == ram[16]);
    assert(charged == 32 && zone->free == 1);
    puts("PASS: a larger mapping can cross its normal power-of-two boundary");

    setup();
    add_free(8, 3, 0);
    add_free(18, 1, 0);
    assert(!alloc_nommu_mmap_noprof(9 * PAGE_SIZE, 0));
    assert(zone->free == 10 && charged == 0 && !zone->lock);
    add_free(16, 1, 1);
    assert(!alloc_nommu_mmap_noprof(9 * PAGE_SIZE, 0));
    assert(zone->free == 12 && charged == 0 && !zone->lock);
    puts("PASS: gaps and reserved migration types interrupt a free run");

    setup();
    add_free(8, 3, 0);
    add_free(16, 2, 0);
    zone->min = 4;
    assert(!alloc_nommu_mmap_noprof(9 * PAGE_SIZE, 0));
    assert(zone->free == 12 && charged == 0 && !zone->lock);
    zone->min = 0;
    corrupt_pfn = 16;
    assert(!alloc_nommu_mmap_noprof(9 * PAGE_SIZE, 0));
    assert(zone->free == 11 && charged == 0 && !zone->lock);
    assert(pages[8].buddy && pages[8].order == 3 && pages[16].state == CLAIMED);
    puts("PASS: watermarks are respected and page-check failure rolls back earlier claims");

    setup();
    add_free(8, 3, 0);
    add_free(32, 2, 0);
    pages[16].state = FILE_CACHE;
#ifdef TEST_CACHE_RECLAIM
    assert(!alloc_nommu_mmap_noprof(9 * PAGE_SIZE, 0));
    assert(!alloc_nommu_mmap_noprof(9 * PAGE_SIZE, __GFP_DIRECT_RECLAIM));
    current->flags = PF_MEMALLOC;
    assert(!alloc_nommu_mmap_noprof(9 * PAGE_SIZE, GFP_RECLAIM_FILE));
    current->flags = 0;
    assert(pages[16].state == FILE_CACHE && !nommu_mmap_reclaimed_pages);
    assert(alloc_nommu_mmap_noprof(9 * PAGE_SIZE, GFP_RECLAIM_FILE) == ram[8]);
    assert(nommu_mmap_exact_pages == 9 && nommu_mmap_reclaimed_pages == 1);
    assert(zone->free == 4 && pages[7].state == BUSY && pages[17].state == BUSY);
    for (int pfn = 8; pfn <= 16; pfn++)
        assert(pages[pfn].state == LIVE);
    puts("PASS: 36 KiB allocation recovers an intervening clean file page");

    for (unsigned int variant = 0; variant < 8; variant++) {
        setup();
        add_free(8, 3, 0);
        add_free(32, 2, 0);
        pages[16] = (struct page) {
            .state = FILE_CACHE, .dirty = variant == 0, .writeback = variant == 1,
            .unevictable = variant == 2, .pinned = variant == 3,
            .swapbacked = variant == 4, .dirty_on_lock = variant == 5,
            .locked = variant == 6, .compound = variant == 7,
        };
        assert(!alloc_nommu_mmap_noprof(9 * PAGE_SIZE, GFP_RECLAIM_FILE));
        assert(pages[16].state == FILE_CACHE && !pages[16].references);
        assert(!nommu_mmap_reclaimed_pages && !nommu_mmap_exact_pages);
    }
    puts("PASS: dirty, writeback, protected, pinned and busy pages are preserved");

    setup();
    add_free(8, 3, 0);
    add_free(32, 2, 0);
    pages[16].state = DEFERRED;
    assert(alloc_nommu_mmap_noprof(9 * PAGE_SIZE, GFP_RECLAIM_FILE) == ram[8]);
    assert(nommu_mmap_exact_pages == 9 && !nommu_mmap_reclaimed_pages);
    puts("PASS: per-CPU pages can complete a range before cache eviction");

    setup();
    add_free(0, 3, 0);
    add_free(16, 3, 0);
    pages[8] = (struct page){.state = FILE_CACHE, .pinned = true};
    pages[24].state = FILE_CACHE;
    assert(alloc_nommu_mmap_noprof(9 * PAGE_SIZE, GFP_RECLAIM_FILE) == ram[16]);
    assert(pages[8].state == FILE_CACHE && nommu_mmap_reclaimed_pages == 1);
    puts("PASS: an unavailable candidate can be followed by a successful range");

    setup();
    add_free(48, 4, 0);
    for (unsigned int pfn = 0; pfn < 33; pfn++)
        pages[pfn].state = FILE_CACHE;
    assert(!alloc_nommu_mmap_noprof(33 * PAGE_SIZE, GFP_RECLAIM_FILE));
    assert(!nommu_mmap_reclaimed_pages);

    setup();
    for (unsigned int pfn = 0; pfn < PAGES; pfn += 16) {
        add_free(pfn, 3, 0);
        pages[pfn + 8] = (struct page){.state = FILE_CACHE, .pinned = pfn < 48};
    }
    assert(!alloc_nommu_mmap_noprof(9 * PAGE_SIZE, GFP_RECLAIM_FILE));
    assert(!nommu_mmap_reclaimed_pages && pages[56].state == FILE_CACHE);
    puts("PASS: candidate retries and the eviction budget are bounded");
#else
    assert(!alloc_nommu_mmap_noprof(9 * PAGE_SIZE, GFP_RECLAIM_FILE));
    assert(pages[16].state == FILE_CACHE && zone->free == 12);
    puts("CONTROL: a clean file page still blocks the 36 KiB allocation");
#endif
    return 0;
}
"""

with tempfile.TemporaryDirectory(prefix="nommu-exact-mmap-") as tmp:
    executable = str(Path(tmp) / "test")
    subprocess.run(
        ["cc", "-std=gnu17", "-Wall", "-Wextra", "-Werror",
         "-fsanitize=address,undefined", "-g", "-x", "c", "-", "-o", executable],
        input=features + shim + allocator + tests, text=True, check=True,
    )
    subprocess.run([executable], check=True)
