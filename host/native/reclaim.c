// Return guest memory that is free or zero to the host.
#define _GNU_SOURCE
#include "machine.h"
#include <string.h>
#include <sys/mman.h>

// Merely unmapping part of a THP may leave the entire 2 MiB folio
// charged to the host. A cold hint on an edge being discarded lets
// Linux split a partly retained folio. No guest data depends on it.
static size_t release_pages(struct machine *m, size_t first, size_t past, size_t *last) {
    if (past - first < 8) return 0;
    // Discarding anonymous replacements zeros the bytes instead of
    // reverting to the backing file. Account for that host write before
    // madvise, even if the kernel discards only part of the range.
    if (m->private_blocks) {
        for (size_t i = first; i < past;) {
            size_t block = i / 512;
            size_t end = (block + 1) * 512;
            if (end > past) end = past;
            if (m->private_blocks[block/64] & (1ull << (block % 64)))
                bb_flag_pages(m->dirty, i, end);
            i = end;
        }
    }
    uint8_t *base = m->ram + first*4096;
    size_t n = (past - first)*4096;
#ifdef MADV_COLD
    if (m->huge) {
        if (first%512 && first/512 != *last) {
            madvise(base, 4096, MADV_COLD);
            *last = first / 512;
        }
        if (past%512 && past/512 != *last) {
            madvise(base + n - 4096, 4096, MADV_COLD);
            *last = past / 512;
        }
    }
#else
    (void)last;
#endif
    return madvise(base, n, m->seed_ram ? MADV_REMOVE : MADV_DONTNEED) ? 0 : n;
}

// A conventional guest has no Bloodbox free-list ioctl. In addition to
// asynchronous Virtio reports, an operator may reclaim runs we can prove
// contain only zeroes. A discarded file-backed page could expose old disk
// contents, so scan only anonymous spans. Never execute a vCPU here.
int bb_trim_zeros(void) {
    struct machine *m = bb_active();
    if (!m || !m->compat) return -1;
    if (m->mark) return -2;
    bb_end_series(m);
    uint8_t resident[4096];
    static const uint8_t zero[4096];
    size_t released = 0, last = SIZE_MAX;
    for (unsigned i = 0; i < m->regions; i++) {
        const struct ram_span *s = &m->region[i];
        if (m->base >= 0 && !s->sparse) continue;
        size_t end = (s->offset+s->size)/4096;
        size_t first = s->offset/4096;
        for (size_t j = first; j < end;) {
            size_t n = end-j > sizeof resident ? sizeof resident : end-j;
            if (mincore(m->ram + j*4096, n*4096, resident)) return -1;
            for (size_t k = 0; k < n; k++, j++) {
                if ((resident[k] & 1) && !memcmp(m->ram + j*4096, zero, 4096)) continue;
                released += release_pages(m, first, j, &last);
                first = j+1;
            }
        }
        released += release_pages(m, first, end, &last);
    }
    return (int)(released / 1024);
}

// Partial releases also invalidate stage-2 mappings of retained pages.
// On the next tool call, batch those faults on small, fresh guests.
// Do not pull discarded or swapped-out pages back in for this hint.
void bb_refresh_ram(struct machine *m) {
    m->refresh_ram = 0;
    if (!m->prefetch || !m->huge || m->size > 256*MIB || m->base >= 0) return;
    size_t pages = m->size / 4096;
    uint8_t map[256*MIB / 4096];
    if (mincore(m->ram, m->size, map)) return;
    size_t budget = 4096;
    for (size_t i = 0; i < pages && budget;) {
        while (i < pages && !(map[i] & 1)) i++;
        size_t first = i;
        while (i < pages && (map[i] & 1)) i++;
        // Full huge pages never lost their original translations.
        while (first < i && budget) {
            size_t past = (first | 511) + 1;
            if (past > i) past = i;
            if (past - first < 512) {
                size_t n = past - first;
                if (n > budget) n = budget;
                bb_prefetch(m, 0, first*4096, n*4096);
                budget -= n;
            }
            first = past;
        }
    }
}

// One bit per guest page frame, written by the guest's last free-page report.
const uint64_t *bb_free_map(const struct machine *m) {
    return (const void *)((const uint8_t *)m->box + BB_MAIL_SIZE - BB_REPORT_SIZE);
}

// The vCPU cannot allocate from the buddy lists while stopped at OUT.
// Only discard bounded ranges in this VM, never follow a guest pointer.
// Anonymous pages become zero and private snapshot pages revert to base.
// Neither case promises secure deletion. Linux clears user allocations.
void bb_discard_free(struct machine *m) {
    // The guest may free pages without writing them. Discarding such a
    // page would be an invisible host write relative to a live savepoint.
    if (m->mark || m->training) return;
    bb_end_series(m);
    // Drop host mappings of compressed input. The guest has its own page
    // cache, and the original files stay available on the next page fault.
    // DAX file pages back executable guest mappings directly. Keep those
    // translations hot. They are shared file pages reclaimable by Linux.
    if (!m->direct) madvise(m->disk, m->files.image.size, MADV_DONTNEED);
    if (m->project) madvise(m->project, m->files.project.size, MADV_DONTNEED);
    // A private template drive holds the only copy of the guest's changes.
    if (m->drive_count && m->drive[0].fd >= 0)
        madvise(m->drive[0].data, m->files.volume.size, MADV_DONTNEED);
    const uint64_t *bits = bb_free_map(m);
    const size_t pages = m->size / 4096;
    _Static_assert(((size_t)MAX_MIB + 1024) * MIB / 4096 <= 8 * BB_REPORT_SIZE, "bitmap too small");
    // On a fresh anonymous mapping, long runs of zeroes are also
    // discardable without changing a byte. Bound this extra scan to
    // the kernel's low-memory area irrespective of the VM's RAM size.
    // File-backed mappings must never reveal an older nonzero page here.
    static const uint8_t zero[4096];
    const size_t scan = m->base < 0 ? 24 * MIB / 4096 : 0;
    size_t start = 0, last = SIZE_MAX;
    for (size_t i = 0; i <= pages; i++) {
        size_t pfn = i < LOW_RAM / 4096 ? i : i + (BB_HIGH_RAM - LOW_RAM) / 4096;
        // The text cache may back even a zero page with different bytes.
        if (m->code_end && i == m->code_start / 4096) {
            release_pages(m, start, i, &last);
            start = m->code_end / 4096;
            i = start - 1;
            continue;
        }
        if (i < pages && (bits[pfn/64] & (1ull << (pfn%64)))) continue;
        if (i < scan && !memcmp(m->ram + i * 4096, zero, 4096)) continue;
        // Avoid excessive invalidations for tiny holes.
        release_pages(m, start, i, &last);
        start = i + 1;
    }
    m->refresh_ram = 1;
    m->torn = m->huge;
}
