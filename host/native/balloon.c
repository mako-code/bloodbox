// Virtio 1.x traditional memory balloon and Linux free page reporting.
// The device is optional. Guest pressure and deflation are cooperative,
// independent of the configured maximum RAM and the host's own limits.
#define _GNU_SOURCE
#include "machine.h"
#include <linux/virtio_balloon.h>
#include <linux/virtio_config.h>
#include <linux/virtio_ids.h>
#include <linux/virtio_mmio.h>
#include <linux/virtio_ring.h>
#include <string.h>
#include <sys/mman.h>

enum { INFLATE, DEFLATE, REPORT, QUEUES };
#define REPORTING (1u << VIRTIO_BALLOON_F_REPORTING)

static uint32_t features(const struct bb_balloon *b) {
    return (1u << VIRTIO_BALLOON_F_MUST_TELL_HOST) |
           (1u << VIRTIO_BALLOON_F_DEFLATE_ON_OOM) | (b->no_reports ? 0u : REPORTING);
}

int bb_balloon_ready(const struct machine *m) {
    if (!m || !m->compat) return 0;
    uint32_t status = m->balloon.queues->status;
    const unsigned ok = VIRTIO_CONFIG_S_DRIVER_OK | VIRTIO_CONFIG_S_FEATURES_OK;
    return (status & ok) == ok && !(status & VIRTIO_CONFIG_S_FAILED);
}

int bb_balloon_reports(const struct machine *m) {
    return bb_balloon_ready(m) && !m->balloon.no_reports &&
           (m->balloon.queues->features[0] & REPORTING) &&
           m->balloon.queues[REPORT].ready;
}

// Invoked by the controller only at a stopped execution boundary.
int bb_balloon_target(struct machine *m, unsigned mib) {
    if (!bb_balloon_ready(m) || m->uart.halted) return -1;
    unsigned floor = *m->bzimage ? 256 : 64;
    if (mib > m->size/MIB || m->size/MIB - mib < floor) return -2;
    struct bb_balloon *b = &m->balloon;
    if (b->target == mib*256 && b->actual == b->target) return 0;
    b->target = mib*256;
    b->generation++;
    b->queues->interrupt |= VIRTIO_MMIO_INT_CONFIG;
    return bb_pulse(m->vm, BB_BALLOON_IRQ);
}

static void discard(struct machine *m, uint8_t *start, size_t size) {
    // Never reveal old file-backed bytes. A file-backed guest can drop
    // only its proven-zero anonymous spans. Never change a mark or the
    // validation baseline of a rolling save outside its dirty log.
    if (m->mark || m->rolling || m->training || m->tracing) return;
    if (m->base < 0) {
        if (!madvise(start, size, m->seed_ram ? MADV_REMOVE : MADV_DONTNEED))
            m->balloon.advised += size/4096;
        return;
    }
    for (unsigned i = 0; i < m->regions; i++) {
        const struct ram_span *s = &m->region[i];
        if (!s->sparse) continue;
        uint8_t *first = m->ram + s->offset;
        uint8_t *past = first + s->size;
        if (first < start) first = start;
        if (past > start + size) past = start + size;
        if (past > first && !madvise(first, past - first, MADV_DONTNEED))
            m->balloon.advised += (past-first)/4096;
    }
}

// One Linux inflate/deflate buffer contains at most 256 little-endian PFNs.
// Accept larger batches too, and combine ascending or descending runs.
static int page_list(struct machine *m, const uint8_t *list, size_t n, int inflate) {
    uint8_t *start = NULL;
    size_t bytes = 0;
    for (size_t i = 0; i < n; i += 4) {
        uint32_t pfn;
        memcpy(&pfn, list + i, 4);
        uint8_t *p = bb_address(m, (uint64_t)pfn << VIRTIO_BALLOON_PFN_SHIFT, 4096);
        if (!p) return -1;
        if (!inflate) continue;
        if (bytes && p == start + bytes) bytes += 4096;
        else if (bytes && p + 4096 == start) { start = p; bytes += 4096; }
        else {
            if (bytes) discard(m, start, bytes);
            start = p;
            bytes = 4096;
        }
    }
    if (bytes) discard(m, start, bytes);
    return 0;
}

static int drain(struct machine *m, unsigned q) {
    if (q >= QUEUES || !bb_balloon_ready(m) || (q == REPORT && !bb_balloon_reports(m)))
        return -1;
    struct bb_virtio *v = m->balloon.queues + q;
    struct bb_ring ring;
    if (bb_map_ring(m, v, &ring)) return -1;
    if (ring.end == v->last_avail) return 0;
    // Bound a single notification, including malformed repeated chains.
    size_t budget = q == REPORT ? 512 * MIB : 16384;
    while (v->last_avail != ring.end) {
        uint16_t head;
        memcpy(&head, ring.avail + 4 + (v->last_avail % v->size) * 2, 2);
        uint16_t index = head;
        for (unsigned i = 0;; i++) {
            struct vring_desc d;
            if (index >= v->size || i >= v->size) return -1;
            memcpy(&d, ring.table + index * sizeof d, sizeof d);
            if ((d.flags & ~(VRING_DESC_F_NEXT | VRING_DESC_F_WRITE)) ||
                !!(d.flags & VRING_DESC_F_WRITE) != (q == REPORT) ||
                !d.len || d.len > budget) return -1;
            uint8_t *p = bb_address(m, d.addr, d.len);
            if (!p) return -1;
            budget -= d.len;
            if (q == REPORT) {
                if ((d.addr | d.len) & 4095) return -1;
                m->balloon.reported += d.len/4096;
                discard(m, p, d.len);
            } else if (d.len % 4 || page_list(m, p, d.len, q == INFLATE)) return -1;
            if (!(d.flags & VRING_DESC_F_NEXT)) break;
            index = d.next;
        }
        bb_ring_used(m, v, &ring, head, 0);
    }
    __atomic_store_n((uint16_t *)(ring.used + 2), v->last_used, __ATOMIC_RELEASE);
    bb_changed(m, ring.used + 2, 2);
    __atomic_thread_fence(__ATOMIC_SEQ_CST);
    if (__atomic_load_n((uint16_t *)ring.avail, __ATOMIC_ACQUIRE) & VRING_AVAIL_F_NO_INTERRUPT)
        return 0;
    v->interrupt |= VIRTIO_MMIO_INT_VRING;
    return bb_pulse(m->vm, BB_BALLOON_IRQ);
}

int bb_balloon_mmio(struct machine *m, struct kvm_run *r) {
    unsigned off = r->mmio.phys_addr - BB_BALLOON_BASE;
    unsigned n = r->mmio.len;
    if (!n || n > sizeof r->mmio.data) return -1;
    uint32_t val = 0;
    struct bb_balloon *b = &m->balloon;
    int rc = 0;
    pthread_mutex_lock(&bb_device_lock);
    if (off >= VIRTIO_MMIO_CONFIG) {
        off -= VIRTIO_MMIO_CONFIG;
        if (!r->mmio.is_write) {
            struct virtio_balloon_config config = {.num_pages = b->target, .actual = b->actual};
            memset(r->mmio.data, 0, n);
            if (off + n <= sizeof config)
                memcpy(r->mmio.data, (uint8_t *)&config + off, n);
        } else if (off == offsetof(struct virtio_balloon_config, actual) && n == 4) {
            memcpy(&val, r->mmio.data, n);
            if (val > m->size/4096) rc = -1;
            else b->actual = val;
        }
    } else if (n == 4 && !(off & 3)) {
        if (r->mmio.is_write) {
            memcpy(&val, r->mmio.data, 4);
            if (off == VIRTIO_MMIO_QUEUE_NOTIFY) rc = drain(m, val);
            else {
                if (off == VIRTIO_MMIO_STATUS && !val) b->actual = 0;
                bb_device_write(b->queues, QUEUES, features(b), off, val);
            }
        } else {
            val = off == VIRTIO_MMIO_CONFIG_GENERATION ? b->generation :
                  bb_device_read(b->queues, QUEUES, VIRTIO_ID_BALLOON, features(b), off);
            memcpy(r->mmio.data, &val, 4);
        }
    } else if (!r->mmio.is_write) memset(r->mmio.data, 0, n);
    pthread_mutex_unlock(&bb_device_lock);
    return rc;
}
