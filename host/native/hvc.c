// Single-port Virtio console. Queue 0 carries input to the guest, queue 1
// carries output from it. Neither side can allocate host buffers on a kick.
#include "machine.h"
#include <linux/virtio_config.h>
#include <linux/virtio_ids.h>
#include <linux/virtio_mmio.h>
#include <linux/virtio_ring.h>
#include <string.h>

static uint32_t receive(struct machine *m, uint8_t *p, uint32_t size) {
    struct bb_uart *u = &m->uart;
    uint32_t n = u->count < size ? u->count : size;
    uint32_t first = BB_UART_IN - u->first;
    if (first > n) first = n;
    memcpy(p, u->rx + u->first, first);
    memcpy(p + first, u->rx, n - first);
    bb_changed(m, p, n);
    u->first = (u->first + n) % BB_UART_IN;
    u->count -= n;
    return n;
}

// A host read may stop partway through a chain. Keep the queue entry
// outstanding until every byte has reached the console. The byte cursor,
// queue indices and the unread suffix are all part of a checkpoint.
static int transfer(struct machine *m, struct bb_virtio *v, const struct bb_ring *ring,
                    int tx, uint16_t head) {
    struct bb_uart *u = &m->uart;
    uint16_t pos = head;
    uint32_t total = 0, written = 0;
    for (unsigned i = 0; i < v->size; i++) {
        struct vring_desc d;
        if (pos >= v->size) return -1;
        memcpy(&d, ring->table + pos * sizeof d, sizeof d);
        if ((d.flags & ~(VRING_DESC_F_NEXT | VRING_DESC_F_WRITE)) ||
            !!(d.flags & VRING_DESC_F_WRITE) == tx || d.len > UINT32_MAX - total) return -1;
        uint8_t *p = bb_address(m, d.addr, d.len);
        if (!p) return -1;
        if (!tx) {
            written += receive(m, p, d.len);
        } else if (v->pending < total + d.len) {
            uint32_t skip = v->pending > total ? v->pending - total : 0;
            uint32_t room = u->pending < m->console_limit ? m->console_limit - u->pending : 0;
            uint32_t n = d.len - skip;
            if (n > room) n = room;
            memcpy(u->tx + u->pending, p + skip, n);
            u->pending += n;
            if (skip + n < d.len) {
                v->pending = total + skip + n;
                return 1;
            }
        }
        total += d.len;
        if (!(d.flags & VRING_DESC_F_NEXT) || (!tx && !u->count)) {
            if (v->pending > total) return -1;
            v->pending = 0;
            bb_ring_used(m, v, ring, head, written);
            return 0;
        }
        pos = d.next;
    }
    return -1;
}

// Serialized with transport reprogramming and kicks from other vCPUs.
static int service(struct machine *m, unsigned tx) {
    struct bb_virtio *v = m->console_q + tx;
    uint32_t status = m->console_q[0].status;
    const unsigned ready = VIRTIO_CONFIG_S_DRIVER_OK | VIRTIO_CONFIG_S_FEATURES_OK;
    if ((status & ready) != ready || (status & VIRTIO_CONFIG_S_FAILED) ||
        !v->ready || (!tx && !m->uart.count)) return 0;
    if (tx && m->uart.pending >= m->console_limit) return 1;
    struct bb_ring ring;
    if (bb_map_ring(m, v, &ring)) return -1;
    uint16_t first = v->last_avail;
    int rc = 0;
    while (v->last_avail != ring.end && (tx || m->uart.count)) {
        uint16_t head;
        memcpy(&head, ring.avail + 4 + 2 * (v->last_avail % v->size), sizeof head);
        uint32_t before = m->uart.pending;
        rc = transfer(m, v, &ring, tx, head);
        if (rc < 0) return -1;
        if (tx && (rc || bb_console_ready(m, before))) { rc = 1; break; }
    }
    if (v->last_avail != first) {
        if (bb_ring_publish(m, v, &ring, BB_HVC_IRQ)) return -1;
        // The controller can fill another posted receive buffer without
        // running an idle guest to the end of the polling interval.
        if (!tx && m->console_feed) return 1;
    }
    return rc;
}

static int drain(struct machine *m) {
    int rc = service(m, 0);
    return rc ? rc : service(m, 1);
}

int bb_hvc_resume(struct machine *m) {
    // All vCPUs are stopped between host calls. A writer may already be
    // waiting for us to release a buffer and will not issue another kick.
    return drain(m);
}

int bb_hvc_mmio(struct machine *m, struct kvm_run *r) {
    unsigned off = r->mmio.phys_addr - BB_HVC_BASE;
    unsigned n = r->mmio.len;
    if (!n || n > sizeof r->mmio.data) return -1;
    if (n != 4 || off & 3 || off >= VIRTIO_MMIO_CONFIG) {
        if (!r->mmio.is_write) memset(r->mmio.data, 0, n);
        return 0;
    }
    uint32_t val;
    int rc = 0;
    pthread_mutex_lock(&bb_device_lock);
    if (!r->mmio.is_write) {
        val = bb_device_read(m->console_q, 2, VIRTIO_ID_CONSOLE, 0, off);
        memcpy(r->mmio.data, &val, 4);
    } else {
        memcpy(&val, r->mmio.data, 4);
        if (off == VIRTIO_MMIO_QUEUE_NOTIFY) {
            if (val < 2) rc = service(m, val);
        } else {
            bb_device_write(m->console_q, 2, 0, off, val);
            if (off == VIRTIO_MMIO_STATUS && (val & VIRTIO_CONFIG_S_DRIVER_OK)) rc = drain(m);
        }
    }
    pthread_mutex_unlock(&bb_device_lock);
    return rc;
}
