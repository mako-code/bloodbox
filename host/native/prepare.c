// Prepare translations or private copies of guest memory before it is used.
#define _GNU_SOURCE
#include "machine.h"
#include <errno.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <unistd.h>

// Batch stage-2 read faults. Hints are optional and preserve CoW. An older
// KVM, a signal or a partial completion can always fall back to demand paging.
uint64_t bb_prefetch(struct machine *m, unsigned id, uint64_t gpa, uint64_t size) {
#ifdef KVM_PRE_FAULT_MEMORY
    if (!m->prefetch) return 0;
    struct kvm_pre_fault_memory p = {.gpa = gpa, .size = size};
    while (p.size) {
        uint64_t left = p.size;
        if (ioctl(m->cpu[id].fd, KVM_PRE_FAULT_MEMORY, &p) || p.size >= left)
            return size - left;
    }
    return size;
#else
    (void)m; (void)id; (void)gpa; (void)size;
    return 0;
#endif
}

// An opt-in path for write-heavy SMP resumes. A private fault during
// KVM_RUN can invalidate translations across every running vCPU. Prepare
// the same bytes here, while all of them are stopped. Keep the existing
// KVM dirty logs. The copy itself does not change contents. A later
// free-page report, however, may zero pages from the backing file.
static int prepare_span(struct machine *m, size_t offset, size_t bytes, unsigned workers) {
    const size_t block = 2 * MIB;
    if (!m->private_blocks) {
        m->private_blocks = calloc((m->size + 64*block-1)/(64*block), sizeof(uint64_t));
        if (!m->private_blocks) return -4;
    }
    bb_flag_pages(m->private_blocks, offset/block, (offset + bytes + block-1)/block);
    m->reconcile_private = 1;
    while (bytes) {
        size_t n = bytes < 128 * MIB ? bytes : 128 * MIB;
        size_t pad = offset % block;
        if (pad || n < block) {
            if (n > block - pad) n = block - pad;
            if (madvise(m->ram + offset, n, MADV_POPULATE_WRITE)) {
                volatile uint8_t *p = m->ram + offset;
                for (size_t i = 0; i < n; i += 4096) p[i] = p[i];
            }
        } else {
            n &= ~(block-1);
            uint8_t *copy = bb_aligned_ram(n, -1);
            if (copy == MAP_FAILED) return -4;
            madvise(copy, n, bb_page_policy() < 0 ? MADV_NOHUGEPAGE : MADV_HUGEPAGE);
            // Use the live mapping. Re-reading the file here would lose
            // changes made since restore, including pending Virtio state.
            bb_parallel_copy(m, copy, offset, n, workers);
            if (mremap(copy, n, n, MREMAP_MAYMOVE | MREMAP_FIXED, m->ram + offset) == MAP_FAILED) {
                // A failed fixed move can leave a hole in the destination.
                munmap(copy, n);
                bb_stop();
                return -5;
            }
        }
        offset += n;
        bytes -= n;
    }
    return 0;
}

struct memory_preparation {
    uint32_t prefetched_kib, private_kib, skipped_kib;
};

// Optional head start for a known, large allocation. The requested range
// counts RAM MiB, skipping the x86 MMIO gap. Never touch a checkpoint,
// shared kernel text or a running vCPU. No guest data changes.
int bb_populate_memory(uint32_t first_mib, uint32_t mib, uint32_t workers,
                       struct memory_preparation *done) {
    struct machine *m = bb_active();
    if (!m || m->base >= 0 || m->origin >= 0 || m->code_end || m->mark || !mib || !workers || workers > MAX_CPUS ||
        (uint64_t)first_mib + mib > m->size / MIB) return -1;
    if (!m->prefetch || m->tracing) return -2;
    *done = (struct memory_preparation){0};
    size_t off = (size_t)first_mib * MIB, end = off + (size_t)mib * MIB;
    while (off < end) {
        size_t bytes = end - off;
        if (bytes > 128 * MIB) bytes = 128 * MIB;
        if (off < LOW_RAM && off + bytes > LOW_RAM) bytes = LOW_RAM - off;
        uint64_t done_bytes = bb_parallel_populate(m, off, bytes, workers);
        if (done_bytes == UINT64_MAX) return -4;
        done->prefetched_kib += done_bytes / 1024;
        off += bytes;
    }
    return 0;
}

static int prepare_run(struct machine *m, uint64_t offset, size_t bytes, unsigned workers,
                       int writable, struct memory_preparation *done) {
    if (writable) {
        int rc = prepare_span(m, offset, bytes, workers);
        if (rc) return rc;
        done->private_kib += bytes / 1024;
    }
    if (offset >= LOW_RAM) offset += BB_HIGH_RAM - LOW_RAM;
    done->prefetched_kib += bb_parallel_prefetch(m, offset, bytes, workers) / 1024;
    return 0;
}

// Bound both private copies and read translations by the requested budget.
// File offsets stop at the RAM section, before drives and vCPU records.
int bb_prefetch_memory(uint32_t limit_mib, uint32_t workers, int writable, int resident_only,
                       struct memory_preparation *done) {
    struct machine *m = bb_active();
    // Copied RAM has the same layout. Its checkpoint still names the extents.
    int file = !m ? -1 : m->base >= 0 ? m->base : m->layer ? m->boot : m->origin;
    if (file < 0 || !limit_mib || limit_mib > MAX_MIB ||
        !workers || workers > MAX_CPUS) return -1;
    if (!m->prefetch || m->tracing) return -2;
    size_t left = (size_t)limit_mib * MIB;
    *done = (struct memory_preparation){0};
    unsigned walks = 0, runs = 0;
    for (unsigned i = 0; i < m->regions && left; i++) {
        const struct ram_span *span = &m->region[i];
        if (span->sparse) continue;
        off_t pos = RAM_OFFSET + span->offset, end = pos + span->size;
        while (pos < end && left && ++walks <= 65536) {
            off_t data = lseek(file, pos, SEEK_DATA);
            if (data < 0 && errno == ENXIO) break;
            if (data >= end) break;
            if (data < pos) return -3;
            off_t hole = lseek(file, data, SEEK_HOLE);
            if (hole <= data) return -3;
            if (hole > end) hole = end;
            data &= ~(off_t)4095;
            pos = (hole + 4095) & ~(off_t)4095;
            size_t bytes = pos - data;
            if (bytes > left) bytes = left;
            uint64_t offset = data - RAM_OFFSET;
            left -= bytes;
            // An unlinked template may have already left the page cache.
            // On slow storage, reading every compiler page can take much
            // longer than restoring on demand. Check before any faults.
            // Residency is a point-in-time hint, never a page pin.
            uint8_t resident[128*MIB / 4096];
            while (bytes) {
                size_t n = bytes <= 128*MIB ? bytes : 128*MIB - offset % (2*MIB);
                int probed = !mincore(m->ram + offset, n, resident);
                size_t pages = n/4096;
                if (!resident_only) {
                    // Parallel readers of distant ranges can defeat
                    // sequential file readahead. Submit cold ranges in
                    // order before the workers copy the live view.
                    if (probed) {
                        for (size_t j = 0; j < pages; j += 256) {
                            size_t end = pages-j < 256 ? pages : j+256;
                            size_t i = j;
                            while (i < end && (resident[i] & 1)) i++;
                            if (i < end)
                                madvise(m->ram + offset + i*4096, (end-i)*4096, MADV_WILLNEED);
                        }
                    }
                    int rc = prepare_run(m, offset, n, workers, writable, done);
                    if (rc) return rc;
                } else if (!probed) return -6;
                else for (size_t j = 0; j < pages;) {
                    if (!(resident[j] & 1)) {
                        done->skipped_kib += 4;
                        j++;
                        continue;
                    }
                    if (++runs > 65536) return 0;
                    size_t first = j++;
                    while (j < pages && (resident[j] & 1)) j++;
                    int rc = prepare_run(m, offset + first*4096, (j-first)*4096,
                                         workers, writable, done);
                    if (rc) return rc;
                }
                offset += n;
                bytes -= n;
            }
        }
    }
    return 0;
}
