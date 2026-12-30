// A small Virtio 1.x MMIO transport for unmodified x86-64 Linux. One
// synchronous split queue per disk. No guest-directed host file operations.
#define _GNU_SOURCE
#include "machine.h"
#include <linux/virtio_blk.h>
#include <linux/virtio_config.h>
#include <linux/virtio_ids.h>
#include <linux/virtio_mmio.h>
#include <linux/virtio_ring.h>
#include <pthread.h>
#include <errno.h>
#include <string.h>

pthread_mutex_t bb_device_lock = PTHREAD_MUTEX_INITIALIZER;

#define SEGMENT_MAX (128 * 1024u)
#define SEGMENTS 128u

struct backend {
    uint8_t *bytes;
    uint64_t size;
    const char *serial;
    int writable;
};

static struct backend disk(struct machine *m, unsigned i) {
    if (m->system) {
        static const char *names[] = {"bbsystem", "bbdrive1", "bbdrive2", "bbdrive3"};
        _Static_assert(BB_VIRT_DEVICES == 4, "update disk identifiers");
        if (i >= m->drive_count) return (struct backend){0};
        return (struct backend){m->drive[i].data, m->drive[i].size, names[i], 1};
    }
    if (i == 0) return (struct backend){m->disk, m->files.image.size, "bbroot", 0};
    if (i == 1) return (struct backend){m->project, m->files.project.size, "bbproject", 0};
    if (i == BB_CONTROL)
        return (struct backend){(uint8_t *)m->box, BB_MAIL_SIZE, "bbchannel", 1};
    return (struct backend){m->drive[0].data, m->files.volume.size, "bbdata", 1};
}

// Device DMA is confined to guest RAM, excluding the 3-4 GiB MMIO gap.
// Validate every range once and use only the captured scalar values.
uint8_t *bb_address(struct machine *m, uint64_t gpa, size_t length) {
    uint64_t offset;
    if (gpa < LOW_RAM) {
        if (length > LOW_RAM - gpa) return NULL;
        offset = gpa;
    } else {
        if (gpa < BB_HIGH_RAM) return NULL;
        offset = gpa - (BB_HIGH_RAM - LOW_RAM);
    }
    if (!length || offset >= m->size || length > m->size - offset) return NULL;
    return m->ram + offset;
}

// KVM_GET_DIRTY_LOG only accounts for CPU writes. Preserve the union
// with all userspace DMA, including status bytes and used ring indices.
void bb_changed(struct machine *m, uint8_t *p, size_t length) {
    if ((!m->mark && m->base < 0 && !m->rolling) || !length) return;
    size_t off = p - m->ram;
    for (size_t i = off / 4096; i <= (off + length - 1) / 4096; i++)
        m->dirty[i / 64] |= 1ull << (i % 64);
}

struct segment {
    uint8_t *p;
    uint32_t length;
};

// Capture and check the whole chain before modifying any data. Ring
// memory can change concurrently on another vCPU, even after validation.
static int transfer(struct machine *m, struct backend d, uint8_t *table,
                    unsigned count, uint16_t head, uint32_t *written) {
    struct virtio_blk_outhdr request = {0};
    struct segment sg[SEGMENTS];
    uint8_t *status = NULL;
    size_t total = 0;
    unsigned nr = 0;
    uint16_t pos = head;
    for (unsigned i = 0; i < count; i++) {
        struct vring_desc desc;
        if (pos >= count) return -1;
        memcpy(&desc, table + pos * sizeof desc, sizeof desc);
        if (desc.flags & ~(VRING_DESC_F_NEXT | VRING_DESC_F_WRITE)) return -1;
        uint8_t *p = bb_address(m, desc.addr, desc.len);
        if (!p) return -1;
        if (i == 0) {
            if (desc.flags != VRING_DESC_F_NEXT || desc.len != sizeof request) return -1;
            memcpy(&request, p, sizeof request);
        } else if (!(desc.flags & VRING_DESC_F_NEXT)) {
            if (!(desc.flags & VRING_DESC_F_WRITE) || desc.len != 1) return -1;
            status = p;
            break;
        } else {
            if (nr == SEGMENTS || desc.len > SEGMENT_MAX ||
                !!(desc.flags & VRING_DESC_F_WRITE) != (request.type != VIRTIO_BLK_T_OUT))
                return -1;
            sg[nr++] = (struct segment){p, desc.len};
            total += desc.len;
        }
        pos = desc.next;
    }
    if (!status) return -1;
    int yield = 0;
    uint8_t code = VIRTIO_BLK_S_OK;
    *written = 1;
    switch (request.type) {
    case VIRTIO_BLK_T_GET_ID: {
        char serial[VIRTIO_BLK_ID_BYTES] = {0};
        size_t used = 0;
        memcpy(serial, d.serial, strlen(d.serial));
        for (unsigned i = 0; i < nr && used < sizeof serial; i++) {
            size_t n = sg[i].length;
            if (n > sizeof serial - used) n = sizeof serial - used;
            memcpy(sg[i].p, serial + used, n);
            bb_changed(m, sg[i].p, n);
            used += n;
        }
        *written += used;
        break;
    }
    case VIRTIO_BLK_T_IN:
    case VIRTIO_BLK_T_OUT: {
        int write = request.type == VIRTIO_BLK_T_OUT;
        if ((write && !d.writable) || total % 512 ||
            request.sector > d.size / 512 || total > d.size - request.sector * 512) {
            code = VIRTIO_BLK_S_IOERR;
            break;
        }
        if (d.bytes == (uint8_t *)m->box && write) {
            if (request.sector < BB_REPLY_OFFSET / 512) return -1;
            if (request.sector == BB_REPLY_OFFSET / 512) {
                if (total != 512) return -1;
                yield = 1;
            }
        }
        uint8_t *cursor = d.bytes + request.sector * 512;
        for (unsigned i = 0; i < nr; i++) {
            if (write) memcpy(cursor, sg[i].p, sg[i].length);
            else {
                memcpy(sg[i].p, cursor, sg[i].length);
                bb_changed(m, sg[i].p, sg[i].length);
                *written += sg[i].length;
            }
            cursor += sg[i].length;
        }
        break;
    }
    default:
        code = VIRTIO_BLK_S_UNSUPP;
    }
    *status = code;
    bb_changed(m, status, 1);
    return yield;
}

static int publish(struct machine *m, unsigned i, struct bb_virtio *v, uint8_t *used) {
    __atomic_store_n((uint16_t *)(used + 2), v->last_used, __ATOMIC_RELEASE);
    bb_changed(m, used + 2, 2);
    v->interrupt |= VIRTIO_MMIO_INT_VRING;
    return bb_pulse(m->vm, bb_irq(i));
}

int bb_pulse(int vm, unsigned irq) {
    struct kvm_irq_level line = {.irq = irq};
    for (int level = 1; level >= 0; level--) {
        line.level = level;
        int rc;
        do rc = ioctl(vm, KVM_IRQ_LINE, &line); while (rc < 0 && errno == EINTR);
        if (rc < 0) return -1;
    }
    return 0;
}

// The response header is the last block written by PID 1. Hold that
// completion until the next command is ready. This is also the checkpoint
// boundary. The guest cannot advance into a read while the VMM is stopped.
int bb_mmio_resume(struct machine *m) {
    if (m->system) return 0;
    struct bb_virtio *v = m->devices + BB_CONTROL;
    if (!v->pending) return 0;
    if (!v->ready || (v->used & 3)) return -1;
    uint8_t *used = bb_address(m, v->used, 4);
    if (!used) return -1;
    v->pending = 0;
    return publish(m, BB_CONTROL, v, used);
}

int bb_map_ring(struct machine *m, struct bb_virtio *v, struct bb_ring *r) {
    unsigned n = v->size;
    if (!v->ready || n < 2 || n > BB_QUEUE_MAX || (n & (n-1)) ||
        (v->desc & 15) || (v->avail & 1) || (v->used & 3)) return -1;
    r->table = bb_address(m, v->desc, n * sizeof(struct vring_desc));
    r->avail = bb_address(m, v->avail, 4 + 2 * n);
    r->used = bb_address(m, v->used, 4 + sizeof(struct vring_used_elem) * n);
    if (!r->table || !r->avail || !r->used) return -1;
    r->end = __atomic_load_n((uint16_t *)(r->avail + 2), __ATOMIC_ACQUIRE);
    return (uint16_t)(r->end - v->last_avail) > n ? -1 : 0;
}

int bb_ring_publish(struct machine *m, struct bb_virtio *v,
                    const struct bb_ring *ring, unsigned irq) {
    __atomic_store_n((uint16_t *)(ring->used + 2), v->last_used, __ATOMIC_RELEASE);
    bb_changed(m, ring->used + 2, 2);
    // The guest reenables notifications and then rechecks used.idx.
    // Order our publication before sampling its interrupt-suppression flag.
    __atomic_thread_fence(__ATOMIC_SEQ_CST);
    if (__atomic_load_n((uint16_t *)ring->avail, __ATOMIC_ACQUIRE) & VRING_AVAIL_F_NO_INTERRUPT)
        return 0;
    v->interrupt |= VIRTIO_MMIO_INT_VRING;
    return bb_pulse(m->vm, irq);
}

void bb_ring_used(struct machine *m, struct bb_virtio *v, const struct bb_ring *r,
                  uint16_t head, uint32_t bytes) {
    struct vring_used_elem element = {.id = head, .len = bytes};
    uint8_t *slot = r->used + 4 + (v->last_used % v->size) * sizeof element;
    memcpy(slot, &element, sizeof element);
    bb_changed(m, slot, sizeof element);
    v->last_avail++;
    v->last_used++;
}

static int drain(struct machine *m, unsigned i, struct bb_virtio *v, struct backend d) {
    struct bb_ring ring;
    unsigned n = v->size;
    if (v->pending || !(v->status & VIRTIO_CONFIG_S_DRIVER_OK) ||
        (v->status & VIRTIO_CONFIG_S_FAILED) || bb_map_ring(m, v, &ring)) return -1;
    uint16_t end = ring.end;
    if (end == v->last_avail) return 0;
    // One finite batch, even if a driver keeps posting work.
    while (v->last_avail != end) {
        uint16_t head;
        uint32_t bytes;
        memcpy(&head, ring.avail + 4 + (v->last_avail % n) * 2, 2);
        int result = transfer(m, d, ring.table, n, head, &bytes);
        if (result < 0) return -1;
        bb_ring_used(m, v, &ring, head, bytes);
        if (result) {
            if (i != BB_CONTROL || v->last_avail != end) return -1;
            v->pending = 1;
            return 1;
        }
    }
    return publish(m, i, v, ring.used);
}

static uint32_t features(struct backend d) {
    // The volume is a disposable, write-through RAM/disk clone. Explicit
    // save_volume or snapshot is its only durable publication boundary.
    return (1u << VIRTIO_BLK_F_SIZE_MAX) | (1u << VIRTIO_BLK_F_SEG_MAX) |
           (d.writable ? 0 : (1u << VIRTIO_BLK_F_RO));
}

static void set_queue(struct bb_virtio *v, unsigned off, uint32_t val) {
    if (off == VIRTIO_MMIO_QUEUE_READY) { v->ready = val & 1; return; }
    if (v->ready) return;
    switch (off) {
    case VIRTIO_MMIO_QUEUE_NUM: v->size = val; break;
#define SET_ADDRESS(NAME, field) \
    case VIRTIO_MMIO_QUEUE_##NAME##_LOW: \
        v->field = (v->field & ~0xffffffffull) | val; break; \
    case VIRTIO_MMIO_QUEUE_##NAME##_HIGH: \
        v->field = (v->field & 0xffffffffull) | ((uint64_t)val << 32); break
    SET_ADDRESS(DESC, desc);
    SET_ADDRESS(AVAIL, avail);
    SET_ADDRESS(USED, used);
#undef SET_ADDRESS
    }
}

// MMIO transport common to block, Ethernet and memory balloon devices.
// Queue zero stores the device-wide registers. All callers hold the lock.
#define MODERN (1u << (VIRTIO_F_VERSION_1 - 32))
uint32_t bb_device_read(const struct bb_virtio *v, unsigned count, uint32_t type,
                        uint32_t offered, unsigned off) {
    switch (off) {
    case VIRTIO_MMIO_MAGIC_VALUE: return 0x74726976;
    case VIRTIO_MMIO_VERSION: return 2;
    case VIRTIO_MMIO_DEVICE_ID: return type;
    case VIRTIO_MMIO_VENDOR_ID: return 0x42424f58;
    case VIRTIO_MMIO_DEVICE_FEATURES:
        return v->features_sel == 0 ? offered : v->features_sel == 1 ? MODERN : 0;
    case VIRTIO_MMIO_QUEUE_NUM_MAX: return v->queue < count ? BB_QUEUE_MAX : 0;
    case VIRTIO_MMIO_QUEUE_READY: return v->queue < count ? v[v->queue].ready : 0;
    case VIRTIO_MMIO_INTERRUPT_STATUS: {
        uint32_t status = 0;
        for (unsigned i = 0; i < count; i++) status |= v[i].interrupt;
        return status;
    }
    case VIRTIO_MMIO_STATUS: return v->status;
    case VIRTIO_MMIO_SHM_LEN_LOW:
    case VIRTIO_MMIO_SHM_LEN_HIGH: return UINT32_MAX;
    default: return 0;
    }
}

void bb_device_write(struct bb_virtio *v, unsigned count, uint32_t offered,
                     unsigned off, uint32_t val) {
    switch (off) {
    case VIRTIO_MMIO_STATUS:
        if (!val) { memset(v, 0, count * sizeof *v); return; }
        v->status = val;
        if ((v->features[0] & ~offered) || v->features[1] != MODERN)
            v->status &= ~VIRTIO_CONFIG_S_FEATURES_OK;
        break;
    case VIRTIO_MMIO_DEVICE_FEATURES_SEL: v->features_sel = val; break;
    case VIRTIO_MMIO_DRIVER_FEATURES_SEL: v->driver_sel = val; break;
    case VIRTIO_MMIO_DRIVER_FEATURES:
        if (v->driver_sel < 2) v->features[v->driver_sel] = val;
        break;
    case VIRTIO_MMIO_QUEUE_SEL: v->queue = val; break;
    case VIRTIO_MMIO_INTERRUPT_ACK:
        for (unsigned i = 0; i < count; i++) v[i].interrupt &= ~val;
        break;
    default:
        if (v->queue < count) set_queue(v + v->queue, off, val);
    }
}

// A VM can be running on several threads. Programming and servicing a
// device happen under this one lock. Checkpointing waits for all vCPUs.
int bb_mmio(struct machine *m, struct kvm_run *r) {
    uint64_t delta = r->mmio.phys_addr - BB_MMIO_BASE;
    if (m->hvc && r->mmio.phys_addr - BB_HVC_BASE < 4096) return bb_hvc_mmio(m, r);
    if (m->port.mode && r->mmio.phys_addr - BB_VPORT_BASE < 4096) return bb_port_mmio(m, r);
    if (m->side && r->mmio.phys_addr - BB_NET_BASE < 4096) return bb_net_mmio(m, r);
    if (m->compat && r->mmio.phys_addr - BB_BALLOON_BASE < 4096) return bb_balloon_mmio(m, r);
    if (!m->compat || delta >= 4096 * BB_VIRT_DEVICES) return 0;
    unsigned i = delta / 4096, off = delta % 4096;
    unsigned len = r->mmio.len;
    if (len > sizeof r->mmio.data || !len) return -1;
    struct backend d = disk(m, i);
    if (!d.bytes) return 0;
    struct bb_virtio *v = m->devices + i;
    if (off >= VIRTIO_MMIO_CONFIG) {
        if (!r->mmio.is_write) {
            struct virtio_blk_config cfg = {.capacity = d.size / 512,
                .size_max = SEGMENT_MAX, .seg_max = SEGMENTS};
            off -= VIRTIO_MMIO_CONFIG;
            memset(r->mmio.data, 0, len);
            if (off + len <= sizeof cfg) memcpy(r->mmio.data, (uint8_t *)&cfg + off, len);
        }
        return 0;
    }
    if (len != 4 || off % 4) return 0;
    uint32_t val;
    int rc = 0;
    pthread_mutex_lock(&bb_device_lock);
    if (r->mmio.is_write) {
        memcpy(&val, r->mmio.data, 4);
        if (off == VIRTIO_MMIO_QUEUE_NOTIFY) {
            if (!val) rc = drain(m, i, v, d);
        } else bb_device_write(v, 1, features(d), off, val);
    } else {
        val = bb_device_read(v, 1, VIRTIO_ID_BLOCK, features(d), off);
        memcpy(r->mmio.data, &val, 4);
    }
    pthread_mutex_unlock(&bb_device_lock);
    return rc;
}
