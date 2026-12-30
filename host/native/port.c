// A single named, non-terminal Virtio serial port, independent of COM1
// and hvc0. No tty line discipline, host socket, device thread or host path.
#define _GNU_SOURCE
#include "machine.h"
#include "agent.h"
#include <linux/virtio_console.h>
#include <linux/virtio_mmio.h>
#include <linux/virtio_ring.h>
#include <string.h>

#define MULTIPORT (1u << VIRTIO_CONSOLE_F_MULTIPORT)
#define HELLO_SIZE (sizeof BB_AGENT_HELLO - 1)
enum { ADD = 1, NAME = 2, OPEN = 4 };

int bb_port_ready(const struct bb_port *p) {
    return p->connected && (p->mode == BB_RAW_PORT || p->hello == HELLO_SIZE);
}

int bb_port_valid(const struct bb_port *p) {
    return (p->mode == BB_RAW_PORT || p->mode == BB_AGENT_PORT) &&
        p->announced <= 1 && p->ready <= p->announced && p->connected <= p->ready &&
        !(p->controls & ~(ADD | NAME | OPEN)) && p->hello <= HELLO_SIZE &&
        (!p->hello || (p->mode == BB_AGENT_PORT && p->connected));
}

// Each guest control chain describes one message. Duplicate notifications
// cannot allocate duplicate ports or grow a host message queue.
static void handle(struct bb_port *p, const struct virtio_console_control *msg) {
    if (msg->event == VIRTIO_CONSOLE_DEVICE_READY) {
        if (msg->value == 1 && !p->announced) p->controls |= ADD;
    } else if (!msg->id && p->announced) {
        if (msg->event == VIRTIO_CONSOLE_PORT_READY && msg->value == 1) {
            p->ready = 1;
            p->controls |= NAME | OPEN;
        } else if (msg->event == VIRTIO_CONSOLE_PORT_OPEN && p->ready) {
            p->connected = msg->value == 1;
            if (!p->connected) p->hello = 0;
        }
    }
}

static uint32_t control(const struct bb_port *p, uint8_t *bytes, uint32_t bit) {
    struct virtio_console_control msg = {.event =
        bit == ADD ? VIRTIO_CONSOLE_PORT_ADD :
        bit == NAME ? VIRTIO_CONSOLE_PORT_NAME : VIRTIO_CONSOLE_PORT_OPEN,
        .value = bit == OPEN};
    memcpy(bytes, &msg, sizeof msg);
    if (bit != NAME) return sizeof msg;
    const char *name = p->mode == BB_AGENT_PORT ? BB_AGENT_NAME : BB_RAW_NAME;
    memcpy(bytes + sizeof msg, name, strlen(name));
    return sizeof msg + strlen(name);
}

// The request is [header, argument, input]. The agent replies with
// [result, stdout, stderr]. Check lengths from guest RAM before any copy.
static uint32_t provide(struct bb_port_io *io, uint8_t *dest, uint32_t size) {
    struct mailbox *b = io->agent;
    uint32_t n = io->size - io->accepted;
    if (n > size) n = size;
    uint32_t first = b ? io->size - b->length : io->size;
    uint32_t take = first > io->accepted ? first - io->accepted : 0;
    if (take > n) take = n;
    if (take) memcpy(dest, io->input + io->accepted, take);
    io->accepted += take;
    if (n > take) memcpy(dest + take, b->data + (io->accepted - first), n - take);
    io->accepted += n - take;
    if (io->accepted == io->size && io->more) io->done = 1;
    return n;
}

static int reply(struct bb_port_io *io, const uint8_t *data, uint32_t n) {
    struct mailbox *b = io->agent;
    struct result *r = &b->result;
    if (io->accepted != io->size) return -1;
    if (io->received < sizeof *r) {
        uint32_t take = sizeof *r - io->received;
        if (take > n) take = n;
        memcpy((uint8_t *)r + io->received, data, take);
        data += take;
        io->received += take;
        n -= take;
        if (io->received < sizeof *r) return 0;
    }
    // Check for every piece. After an invalid header, another vCPU can kick
    // the queue once more before the whole machine has stopped.
    if (r->out_len > b->limit || r->err_len > b->limit) return -1;
    uint32_t pos = io->received - sizeof *r;
    uint32_t total = r->out_len + r->err_len;
    if (pos > total || n > total - pos) return -1;
    uint32_t take = pos < r->out_len ? r->out_len - pos : 0;
    if (take > n) take = n;
    if (take) memcpy(b->out + pos, data, take);
    if (n > take) memcpy(b->err + (pos + take - r->out_len), data + take, n - take);
    io->received += n;
    if (pos + n == total) io->done = 1;
    return 0;
}

static int consume(struct machine *m, const uint8_t *data, uint32_t *bytes) {
    struct bb_port *p = &m->port;
    struct bb_port_io *io = m->port_io;
    uint32_t n = *bytes;
    if (p->mode == BB_AGENT_PORT) {
        if (p->hello != HELLO_SIZE) {
            if (!p->connected || n > HELLO_SIZE - p->hello ||
                memcmp(BB_AGENT_HELLO + p->hello, data, n)) return -1;
            p->hello += n;
            return 0;
        }
        return io && io->agent ? reply(io, data, n) : -1;
    }
    if (n > io->limit - io->received) n = io->limit - io->received;
    memcpy(io->output + io->received, data, n);
    // Keep an unread suffix on the ring, even if a marker straddles two
    // descriptors. Never scan the whole response once per descriptor.
    uint32_t len = io->marker_len;
    if (len && io->received + n >= len) {
        uint32_t start = io->received >= len ? io->received + 1 - len : 0;
        const uint8_t *end = memmem(io->output + start, io->received + n - start, io->marker, len);
        if (end) {
            n = (uint32_t)(end - io->output) + len - io->received;
            io->done = 1;
        }
    }
    io->received += n;
    if (io->received == io->limit) io->done = 1;
    *bytes = n;
    return 0;
}

static int available(const struct machine *m, unsigned q) {
    const struct bb_port *p = &m->port;
    struct bb_port_io *io = m->port_io;
    if (q == 3) return 1;
    if (q == 2) return p->controls != 0;
    if (q == 1 && p->mode == BB_AGENT_PORT && p->connected && p->hello < HELLO_SIZE) return 1;
    if (!io || io->done) return 0;
    if (!q) return bb_port_ready(p) && io->accepted < io->size;
    return p->mode == BB_RAW_PORT || io->agent;
}

static int transfer(struct machine *m, unsigned q, const struct bb_ring *ring, uint16_t head) {
    struct bb_port *p = &m->port;
    struct bb_virtio *v = p->q + q;
    struct virtio_console_control msg = {0};
    uint8_t packet[sizeof msg + sizeof BB_AGENT_NAME];
    uint32_t bit = p->controls & -p->controls;
    uint32_t length = q == 2 ? control(p, packet, bit) : sizeof msg;
    uint32_t used = 0, total = 0;
    uint16_t pos = head;
    for (unsigned i = 0; i < v->size; i++) {
        struct vring_desc d;
        if (pos >= v->size) return -1;
        memcpy(&d, ring->table + pos * sizeof d, sizeof d);
        if ((d.flags & ~(VRING_DESC_F_NEXT | VRING_DESC_F_WRITE)) ||
            !!(d.flags & VRING_DESC_F_WRITE) == (q & 1) || d.len > UINT32_MAX - total) return -1;
        uint8_t *data = bb_address(m, d.addr, d.len);
        if (!data) return -1;
        if (q == 0) {
            uint32_t n = provide(m->port_io, data, d.len);
            bb_changed(m, data, n);
            used += n;
        } else if (q == 1 && v->pending < total + d.len) {
            uint32_t skip = v->pending > total ? v->pending - total : 0;
            uint32_t n = d.len - skip;
            if (consume(m, data + skip, &n)) return -1;
            if (skip + n < d.len) {
                v->pending = total + skip + n;
                return 1;
            }
        } else if (q == 2) {
            uint32_t n = length - used;
            if (n > d.len) n = d.len;
            memcpy(data, packet + used, n);
            bb_changed(m, data, n);
            used += n;
        } else if (q == 3) {
            if (d.len > length - used) return -1;
            memcpy((uint8_t *)&msg + used, data, d.len);
            used += d.len;
        }
        total += d.len;
        if (!(d.flags & VRING_DESC_F_NEXT)) {
            if (v->pending > total || (q >= 2 && used != length)) return -1;
            v->pending = 0;
            if (q == 2) {
                p->controls &= ~bit;
                if (bit == ADD) p->announced = 1;
            } else if (q == 3) handle(p, &msg);
            bb_ring_used(m, v, ring, head, q & 1 ? 0 : used);
            return 0;
        }
        if (q == 1 && m->port_io && m->port_io->done) {
            v->pending = total;
            return 1;
        }
        pos = d.next;
    }
    return -1;
}

static int service(struct machine *m, unsigned q) {
    struct bb_virtio *v = m->port.q + q;
    if (!v->ready || !available(m, q)) return 0;
    struct bb_ring ring;
    if (bb_map_ring(m, v, &ring)) return -1;
    uint16_t first = v->last_avail;
    while (v->last_avail != ring.end && available(m, q)) {
        uint16_t head;
        memcpy(&head, ring.avail + 4 + 2 * (v->last_avail % v->size), sizeof head);
        int rc = transfer(m, q, &ring, head);
        if (rc < 0) return -1;
        if (rc) break;
    }
    if (v->last_avail != first && bb_ring_publish(m, v, &ring, BB_VPORT_IRQ)) return -1;
    return m->port_io && m->port_io->done;
}

// Check both directions after a control message or a host call. The other
// end may already be asleep with no new kick forthcoming.
int bb_port_resume(struct machine *m) {
    struct bb_virtio *v = m->port.q;
    const unsigned ready = VIRTIO_CONFIG_S_DRIVER_OK | VIRTIO_CONFIG_S_FEATURES_OK;
    if ((v->status & ready) != ready || (v->status & VIRTIO_CONFIG_S_FAILED) ||
        !(v->features[0] & MULTIPORT)) return 0;
    int rc = service(m, 3);
    if (!rc) rc = service(m, 2);
    if (!rc) rc = service(m, 0);
    if (!rc) rc = service(m, 1);
    return rc;
}

int bb_port_mmio(struct machine *m, struct kvm_run *r) {
    unsigned off = r->mmio.phys_addr - BB_VPORT_BASE, n = r->mmio.len;
    if (!n || n > sizeof r->mmio.data) return -1;
    if (off >= VIRTIO_MMIO_CONFIG) {
        struct virtio_console_config cfg = {.max_nr_ports = 1};
        off -= VIRTIO_MMIO_CONFIG;
        if (!r->mmio.is_write) {
            memset(r->mmio.data, 0, n);
            if (off + n <= sizeof cfg) memcpy(r->mmio.data, (uint8_t *)&cfg + off, n);
        }
        return 0;
    }
    if (n != 4 || off & 3) return 0;
    struct bb_virtio *v = m->port.q;
    uint32_t val;
    int rc = 0;
    pthread_mutex_lock(&bb_device_lock);
    if (!r->mmio.is_write) {
        val = bb_device_read(v, 4, VIRTIO_ID_CONSOLE, MULTIPORT, off);
        memcpy(r->mmio.data, &val, 4);
    } else {
        memcpy(&val, r->mmio.data, 4);
        if (off == VIRTIO_MMIO_QUEUE_NOTIFY) {
            if (val < 4) rc = bb_port_resume(m);
        } else if (off == VIRTIO_MMIO_STATUS && !val) {
            m->port = (struct bb_port){.mode = m->port.mode, .dropped = m->port.dropped};
        } else {
            bb_device_write(v, 4, MULTIPORT, off, val);
            if (off == VIRTIO_MMIO_STATUS && (val & VIRTIO_CONFIG_S_DRIVER_OK)) rc = bb_port_resume(m);
        }
    }
    pthread_mutex_unlock(&bb_device_lock);
    return rc;
}
