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
static int map_blanks(struct machine *m) {
    size_t total = 0;
    unsigned maps = 0;
    m->blank = malloc(MAX_BLANKS * sizeof *m->blank);
    if (!m->blank) return -1;
    for (unsigned i = 0; i < m->regions; i++) {
        const struct ram_span *s = &m->region[i];
        off_t at = RAM_OFFSET + s->offset, end = at + s->size;
        while (!s->sparse && at < end && m->blanks < MAX_BLANKS) {
            off_t first = lseek(m->base, at, SEEK_HOLE);
            if (first < at || first >= end) break;
            off_t past = lseek(m->base, first, SEEK_DATA);
            if (past < 0 && errno == ENXIO) past = end;
            if (past <= first) break;
            if (past > end) past = end;
            at = past;
            if ((first | past) & 4095) continue;
            size_t offset = first - RAM_OFFSET, size = past - first;
            if (size >= MIN_BLANK_MAP && maps < MAX_BLANK_MAPS) {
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
    if (m->base >= 0 && m->template_base && !m->system && !m->compat) return map_blanks(m);
    return 0;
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
