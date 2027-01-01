// Allocate independent KVM slots for large, initially empty RAM ranges.
// The backed regions retain ordinary copy-on-write and KVM write logging.
// Anonymous regions use the host's resident and swapped page tables. This
// permits 2 MiB mappings even when a checkpoint is active.
#define _GNU_SOURCE
#include "machine.h"
#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#define BLOCK (2 * MIB)
_Static_assert(BB_LOW_MIB % 2 == 0, "aligned MMIO hole");
static size_t round_down(size_t p) { return p & ~(size_t)(BLOCK - 1); }
static size_t round_up(size_t p) { return round_down(p + BLOCK - 1); }

static void region(struct machine *m, size_t start, size_t end, int sparse) {
    if (start >= end) return;
    unsigned id = !start ? 0 : start == LOW_RAM ? HIGH_SLOT : 6 + m->regions;
    m->region[m->regions++] = (struct ram_span){start, end - start, id, sparse};
    if (sparse) m->sparse += end - start;
}

// A file hole known to contain zeroes may be replaced by an anonymous
// mapping. Never infer a hole from residency, compression or an I/O error.
// Limit the number of extent lookups for highly fragmented checkpoints.
static void hole(struct machine *m, size_t first, size_t past, size_t *a, size_t *b) {
    off_t end = RAM_OFFSET + past;
    off_t at = RAM_OFFSET + first;
    for (unsigned i = 0; i < 2048 && at < end; i++) {
        off_t h = lseek(m->base, at, SEEK_HOLE);
        if (h < at || h >= end) break;
        off_t d = lseek(m->base, h, SEEK_DATA);
        if (d < 0 && errno == ENXIO) d = end;
        if (d <= h) break;
        if (d > end) d = end;
        size_t left = round_up(h - RAM_OFFSET);
        size_t right = round_down(d - RAM_OFFSET);
        if (right > left && right - left > *b - *a) {
            *a = left;
            *b = right;
        }
        at = d;
    }
}

static int split(struct machine *m, size_t first, size_t end, int large) {
    size_t a = 0, b = 0;
    const char *opt = getenv("BLOODBOX_SPARSE_RAM");
    if (end - first >= 16 * MIB && bb_can_scan() && (!opt || *opt != '0') &&
        (m->size >= 96 * MIB || (opt && *opt == '1'))) {
        if (m->base >= 0) hole(m, first, end, &a, &b);
        else if (end - first >= 64 * MIB) {
            // Keep the kernel and allocator metadata in the tracked areas.
            a = first + 24 * MIB;
            b = round_down(end - 4 * MIB);
        }
    }
    if (b <= a || b - a < 8 * MIB) {
        region(m, first, end, 0);
        return 0;
    }
    if (m->base >= 0 && mmap(m->ram + a, b - a, PROT_READ | PROT_WRITE,
                MAP_ANONYMOUS | MAP_PRIVATE | MAP_FIXED, -1, 0) == MAP_FAILED) return -1;
    madvise(m->ram + a, b - a, large ? MADV_HUGEPAGE : MADV_NOHUGEPAGE);
    region(m, first, a, 0);
    region(m, a, b, 1);
    region(m, b, end, 0);
    return 0;
}

static uint8_t *aligned_mapping(size_t bytes, int fd, int mode) {
    // Match virtual and physical 2 MiB alignment, including file mappings.
    // The reservation is private and fixed mappings stay within its bounds.
    size_t reserve = bytes + BLOCK;
    uint8_t *raw = mmap(NULL, reserve, PROT_NONE, MAP_ANONYMOUS | MAP_PRIVATE, -1, 0);
    if (raw == MAP_FAILED) return MAP_FAILED;
    size_t pad = round_up((uintptr_t)raw) - (uintptr_t)raw;
    uint8_t *aligned = raw + pad;
    if (mmap(aligned, bytes, PROT_READ | PROT_WRITE,
             MAP_FIXED | mode | (fd < 0 ? MAP_ANONYMOUS : 0), fd,
             fd < 0 ? 0 : RAM_OFFSET) == MAP_FAILED) {
        munmap(raw, reserve);
        return MAP_FAILED;
    }
    if (pad) munmap(raw, pad);
    munmap(aligned + bytes, BLOCK - pad);
    return aligned;
}

static int larger(const void *a, const void *b) {
    size_t x = ((const struct ram_run *)a)->size, y = ((const struct ram_run *)b)->size;
    return x < y ? 1 : x > y ? -1 : 0;
}

// A template omits free guest pages. Record these holes, since the guest
// will reuse the memory. The first write to a hole in the file mapping
// allocates a page in the shared template and then copies it. Map private
// zeroed memory over the larger holes instead, which reads the same. Slots,
// their dirty logs and rewinds to the file stay as they are. The largest
// runs come first in the list, so that the shortest are used up first.
#define MAX_BLANKS 8192
#define MAX_BLANK_MAPS 512
#define MIN_BLANK_MAP (64 * 1024)
#define MAX_BLANK_BYTES (32 * MIB)
int bb_find_blanks(struct machine *m) {
    size_t total = 0;
    unsigned maps = 0;
    m->blank = malloc(MAX_BLANKS * sizeof *m->blank);
    if (!m->blank) return -1;
    for (unsigned i = 0; i < m->regions; i++) {
        const struct ram_span *s = &m->region[i];
        off_t at = RAM_OFFSET + s->offset, end = at + s->size;
        while (!s->sparse && at < end && m->blanks < MAX_BLANKS) {
            off_t first, past;
            if (m->extents) {
                size_t i = (at - RAM_OFFSET) / 4096, limit = (end - RAM_OFFSET) / 4096;
                while (i < limit && m->extents[i/64] >> (i%64) & 1) i++;
                if (i == limit) break;
                first = RAM_OFFSET + i * 4096;
                while (i < limit && !(m->extents[i/64] >> (i%64) & 1)) i++;
                past = RAM_OFFSET + i * 4096;
            } else {
                first = lseek(m->base, at, SEEK_HOLE);
                if (first < at || first >= end) break;
                past = lseek(m->base, first, SEEK_DATA);
                if (past < 0 && errno == ENXIO) past = end;
                if (past <= first) break;
                if (past > end) past = end;
            }
            at = past;
            if ((first | past) & 4095) continue;
            size_t offset = first - RAM_OFFSET, size = past - first;
            if (m->base >= 0 && size >= MIN_BLANK_MAP && maps < MAX_BLANK_MAPS) {
                if (mmap(m->ram + offset, size, PROT_READ | PROT_WRITE,
                         MAP_ANONYMOUS | MAP_PRIVATE | MAP_FIXED, -1, 0) == MAP_FAILED) return -1;
                madvise(m->ram + offset, size, MADV_NOHUGEPAGE);
                maps++;
            }
            m->blank[m->blanks++] = (struct ram_run){offset, size};
        }
    }
    qsort(m->blank, m->blanks, sizeof *m->blank, larger);
    unsigned skip = m->blanks;
    while (skip && total + m->blank[skip-1].size <= MAX_BLANK_BYTES) total += m->blank[--skip].size;
    memmove(m->blank, m->blank + skip, (m->blanks - skip) * sizeof *m->blank);
    m->blanks -= skip;
    return 0;
}

uint8_t *bb_aligned_ram(size_t bytes, int fd) {
    return aligned_mapping(bytes, fd, MAP_PRIVATE);
}

int bb_map_ram(struct machine *m, int large) {
    if (m->seed_ram) {
        // Every guest RAM byte already sits at its final checkpoint
        // offset. Leave holes sparse, including above the x86 MMIO gap.
        if (ftruncate(m->seed_ram, RAM_OFFSET + m->size)) return -1;
        m->ram = aligned_mapping(m->size, m->seed_ram, MAP_SHARED);
        if (m->ram == MAP_FAILED) return -1;
        madvise(m->ram, m->size, MADV_NOHUGEPAGE);
        m->huge = 0;
        region(m, 0, m->size < LOW_RAM ? m->size : LOW_RAM, 0);
        if (m->size > LOW_RAM) region(m, LOW_RAM, m->size, 0);
        return 0;
    }
    m->ram = bb_aligned_ram(m->size, m->base);
    if (m->ram == MAP_FAILED) return -1;
    madvise(m->ram, m->size, m->huge ? MADV_HUGEPAGE : MADV_NOHUGEPAGE);
    if (split(m, 0, m->size < LOW_RAM ? m->size : LOW_RAM, large)) return -1;
    if (m->size > LOW_RAM && split(m, LOW_RAM, m->size, large)) return -1;
    if (m->base >= 0 && m->template_base && !m->system && !m->compat) return bb_find_blanks(m);
    return 0;
}

// Find the pages of the running VM that can differ from zero: the extents
// of the checkpoint and all private pages. Fail if some of them would have
// to be read from storage. A template is always in memory. Private pages
// exist twice during the copy. Stay within the RAM size of the guest, which
// may be all that a memory limit allows.
static int used_pages(struct machine *m, const uint64_t *own, uint8_t *map) {
    size_t pages = m->size / 4096, needed = 0;
    uint8_t *cached = NULL;
    int rc = 0;
    if (!m->template_base && (!(cached = malloc(pages)) || mincore(m->ram, m->size, cached))) rc = -1;
    for (size_t i = 0; !rc && i < pages; i++) {
        int mine = own[i/64] >> (i%64) & 1, saved = m->extents[i/64] >> (i%64) & 1;
        if (saved && !mine && cached && !(cached[i] & 1)) rc = -1;
        map[i] = mine ? 2 : saved;
        needed += mine ? 2 : saved;
    }
    free(cached);
    return needed > pages ? -1 : rc;
}

// A huge page for a few KiB of data wastes most of its memory.
enum density { EMPTY, THIN, FULL };
static enum density density(const uint8_t *map, size_t at, size_t n) {
    size_t used = 0;
    for (size_t j = 0; j < n / 4096; j++) used += map[at / 4096 + j] != 0;
    return !used ? EMPTY : used < 128 ? THIN : FULL;
}

#define AHEAD_FIRST 16 // pages

// The threads of bb_spread fill one block each.
struct filling {
    struct machine *m;
    uint8_t *to, *map;
};

static int own_block(void *arg, size_t index) {
    const struct filling *f = arg;
    size_t i = index * BLOCK / 4096, end = i + BLOCK / 4096;
    if (end > f->m->size / 4096) end = f->m->size / 4096;
    while (i < end) {
        size_t first = i, off = first * 4096;
        while (i < end && f->map[i] == f->map[first]) i++;
        size_t n = (i - first) * 4096;
        if (f->map[first] == 2) memcpy(f->to + off, f->m->ram + off, n);
        else if (f->map[first] && pread(f->m->base, f->to + off, n, RAM_OFFSET + off) != (ssize_t)n) return -1;
    }
    return 0;
}

// Replace the file mapping of a running VM by a private copy in huge pages.
// No other thread may touch guest RAM. KVM can then use 2 MiB translations, which it cannot do
// for shared 4 KiB pages or while it logs writes. The VM ends up like one
// that was copied at the start: a fresh machine with known contents, whose
// checkpoint serves only a rewind. Nothing has changed after a failure.
int bb_own_ram(struct machine *m) {
    uint8_t *copy = bb_aligned_ram(m->size, -1), *map = calloc(1, m->size / 4096);
    uint64_t *own = bb_private_pages(m->ram, m->size);
    int rc = -1;
    if (copy == MAP_FAILED || !map || !own || !m->extents || used_pages(m, own, map)) goto out;
    // Sparse regions are anonymous already and stay where they are.
    for (unsigned i = 0; i < m->regions; i++)
        if (m->region[i].sparse) memset(map + m->region[i].offset / 4096, 0, m->region[i].size / 4096);
    for (size_t at = 0; at < m->size; at += BLOCK) {
        size_t n = m->size - at < BLOCK ? m->size - at : BLOCK;
        if (madvise(copy + at, n, density(map, at, n) == THIN ? MADV_NOHUGEPAGE : MADV_HUGEPAGE)) goto out;
    }
    struct filling fill = {m, copy, map};
    if (bb_spread((m->size + BLOCK - 1) / BLOCK, own_block, &fill)) goto out;
    for (unsigned i = 0; i < m->regions; i++) {
        const struct ram_span *s = &m->region[i];
        // One mremap call may not cross mappings with different advice.
        for (size_t at = s->offset, past = s->offset + s->size; !s->sparse && at < past;) {
            size_t end = at;
            int thin = -1;
            while (end < past) {
                size_t n = past - end < BLOCK ? past - end : BLOCK;
                int kind = density(map, end, n) == THIN;
                if (thin >= 0 && kind != thin) break;
                thin = kind;
                end += n;
            }
            // A failed fixed move can leave a hole in guest memory.
            if (mremap(copy + at, end - at, end - at, MREMAP_MAYMOVE | MREMAP_FIXED,
                       m->ram + at) == MAP_FAILED) _exit(125);
            at = end;
        }
    }
    for (unsigned i = 0; i < m->regions; i++)
        if (m->region[i].sparse) munmap(copy + m->region[i].offset, m->region[i].size);
    copy = MAP_FAILED;
    m->origin = m->base;
    m->base = -1;
    m->huge = 1;
    m->previous[0] = 0;
    m->blanks = 0;
    m->owned = 1;
    m->reconcile_private = 0;
    free(m->private_blocks);
    m->private_blocks = NULL;
    memset(m->dirty, 0, m->size / (4096 * 8));
    if (bb_tracking(m, 0)) _exit(125);
    for (size_t at = 0; at < m->size; at += BLOCK) {
        size_t n = m->size - at < BLOCK ? m->size - at : BLOCK;
        uint64_t gpa = at < LOW_RAM ? at : at + BB_HIGH_RAM - LOW_RAM;
        int kind = density(map, at, n);
        if (kind == FULL) m->readahead_kib += bb_prefetch(m, 0, gpa, n) / 1024;
        for (size_t j = 0; kind == THIN && j < n / 4096;) {
            size_t first = j;
            while (j < n / 4096 && map[at / 4096 + j]) j++;
            if (j > first) m->readahead_kib += bb_prefetch(m, 0, gpa + first*4096, (j-first)*4096) / 1024;
            else j++;
        }
    }
    rc = 0;
out:
    if (copy != MAP_FAILED) munmap(copy, m->size);
    free(map);
    free(own);
    return rc;
}

// Look at one block. Return its resident pages that were missing last time.
static int new_pages(const struct machine *m, struct growth *g, uint64_t *now, uint64_t *added) {
    uint8_t map[BLOCK / 4096];
    if (mincore(m->ram + g->block * BLOCK, BLOCK, map)) return -1;
    uint64_t any = 0;
    for (unsigned i = 0; i < 8; i++) {
        now[i] = 0;
        for (unsigned j = 0; j < 64; j++) now[i] |= (uint64_t)(map[i * 64 + j] & 1) << j;
        any |= added[i] = now[i] & ~g->seen[i];
    }
    return any != 0;
}

void bb_note_growth(struct machine *m) {
    uint64_t added[8];
    for (unsigned i = 0; i < m->thins; i++) {
        m->thin[i].ahead = AHEAD_FIRST;
        if (new_pages(m, &m->thin[i], m->thin[i].seen, added) < 0) { m->thins = 0; return; }
    }
}

static int has(const uint64_t *bits, unsigned i) { return bits[i / 64] >> (i % 64) & 1; }

// A copied VM has small pages in blocks with little data. The guest takes new
// memory from the free pages in them, mostly in ascending order, and pays a
// nested fault for each. Before a command, prepare the pages that follow those
// it has added since the last one, and more of them if it needs that again.
void bb_follow_growth(struct machine *m) {
#ifdef MADV_POPULATE_WRITE
    for (unsigned i = 0; i < m->thins; i++) {
        struct growth *g = &m->thin[i];
        uint64_t now[8], added[8];
        int grown = new_pages(m, g, now, added);
        if (grown < 0) { m->thins = 0; return; }
        size_t off = g->block * BLOCK, gpa = off < LOW_RAM ? off : off + BB_HIGH_RAM - LOW_RAM;
        for (unsigned at = 1; grown && at < BLOCK / 4096; at++) {
            if (!has(added, at - 1) || has(now, at)) continue;
            unsigned end = at;
            while (end < BLOCK / 4096 && end < at + g->ahead && !has(now, end)) end++;
            if (madvise(m->ram + off + at * 4096, (end - at) * 4096, MADV_POPULATE_WRITE)) return;
            bb_prefetch(m, 0, gpa + at * 4096, (end - at) * 4096);
            for (unsigned j = at; j < end; j++) now[j / 64] |= 1ull << (j % 64);
            at = end;
        }
        if (grown && g->ahead < BLOCK / 4096) g->ahead *= 2;
        memcpy(g->seen, now, sizeof now);
    }
#else
    m->thins = 0;
#endif
}

#ifdef MADV_POPULATE_WRITE
static int half_block(void *arg, size_t index) {
    const struct filling *f = arg;
    const size_t part = BLOCK / 8;
    const struct growth *g = &f->m->thin[index / 8];
    return g->half ? madvise(f->m->ram + g->block * BLOCK + index % 8 * part, part, MADV_POPULATE_WRITE) : 0;
}
#endif

// A longer command needs more than the next few pages. Never replace a mapped
// page here: a nested host then drops its translations of the entire guest.
void bb_fill_halves(struct machine *m) {
    m->partial_faults = 0;
#ifdef MADV_POPULATE_WRITE
    struct filling fill = {m, NULL, NULL};
    if (bb_spread(m->thins * 8, half_block, &fill)) return;
    for (unsigned i = 0; i < m->thins; i++) {
        size_t off = m->thin[i].block * BLOCK;
        if (m->thin[i].half) bb_prefetch(m, 0, off < LOW_RAM ? off : off + BB_HIGH_RAM - LOW_RAM, BLOCK);
    }
#endif
}

static int restore_block(void *arg, size_t index) {
    static const uint8_t zero[4096];
    const struct filling *f = arg;
    const struct machine *m = f->m;
    size_t i = index * BLOCK / 4096, end = i + BLOCK / 4096;
    if (end > m->size / 4096) end = m->size / 4096;
    while (i < end) {
        size_t first = i, off = first * 4096;
        while (i < end && m->extents[i/64] >> (i%64) & 1) i++;
        if (i > first) {
            size_t n = (i - first) * 4096;
            if (bb_read_saved(m, m->ram + off, off, n)) return -1;
            continue;
        }
        if (f->map[i] && memcmp(m->ram + off, zero, 4096)) memset(m->ram + off, 0, 4096);
        i++;
    }
    return 0;
}

// Undo every change since the checkpoint of such a VM, but keep its huge
// pages and their translations. Without a write log, copy all saved pages.
// New memory in the sparse regions is cleared, or released if it is large.
#define KEPT_BYTES (64 * MIB)
int bb_restore_owned(struct machine *m) {
    if (bb_check_layer(m)) return -1;
    size_t pages = m->size / 4096;
    uint8_t *map = malloc(pages);
    if (!map || bb_present(m, map, pages)) { free(map); return -1; }
    int rc = 0;
    size_t fresh = 0;
    for (unsigned i = 0; i < m->regions; i++) {
        const struct ram_span *s = &m->region[i];
        for (size_t j = 0; s->sparse && j < s->size / 4096; j++) fresh += map[s->offset / 4096 + j] != 0;
    }
    // The next attempt probably needs as much new memory again.
    for (unsigned i = 0; i < m->regions && fresh > KEPT_BYTES / 4096; i++) {
        const struct ram_span *s = &m->region[i];
        if (!s->sparse) continue;
        if (madvise(m->ram + s->offset, s->size, MADV_DONTNEED)) rc = -1;
        memset(map + s->offset / 4096, 0, s->size / 4096);
    }
    struct filling fill = {m, m->ram, map};
    if (!rc) rc = bb_spread((m->size + BLOCK - 1) / BLOCK, restore_block, &fill);
    free(map);
    return rc;
}

int bb_tracking(struct machine *m, int enabled) {
    for (unsigned i = 0; i < m->regions; i++) {
        const struct ram_span *s = &m->region[i];
        struct kvm_userspace_memory_region slot = {
            .slot = s->id,
            .guest_phys_addr = s->offset + (s->offset >= LOW_RAM ? BB_HIGH_RAM - LOW_RAM : 0),
            .userspace_addr = (uintptr_t)(m->ram + s->offset),
            .memory_size = s->size,
            // Mode 2 records all guest writes between durable checkpoints.
            .flags = enabled && (!s->sparse || enabled == 2) ? KVM_MEM_LOG_DIRTY_PAGES : 0
        };
        if (ioctl(m->vm, KVM_SET_USER_MEMORY_REGION, &slot)) return -1;
    }
    return 0;
}
