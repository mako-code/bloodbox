// Private Virtio Ethernet. A VM receives one end of an unnamed
// Unix datagram pair. No IP forwarding, TAP devices or host network APIs.
#define _GNU_SOURCE
#include "machine.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/virtio_config.h>
#include <linux/virtio_ids.h>
#include <linux/virtio_mmio.h>
#include <linux/virtio_net.h>
#include <linux/virtio_ring.h>
#include <poll.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

#define MTU 9000u
#define FRAME_MAX (MTU + 18u)
#define HEADER 12u
#define BURST 64u
_Static_assert(sizeof(struct virtio_net_hdr_v1) == HEADER, "modern Virtio 1.x header");
static int endpoint = -1, wake = -1;
static unsigned side;
static struct machine *current;
static int failed, started, rx_waiting;
static short polling;
static pthread_cond_t available = PTHREAD_COND_INITIALIZER;

int bb_link_open(void) {
    const char *opt = getenv("BLOODBOX_LINK_SIDE");
    if (opt && strcmp(opt, "0")) {
        // 1 and 2 form a /30 pair. 3..34 belong to a private switch. 35 is
        // the only guest on a segment with the allowlisting proxy.
        if (opt[0] < '1' || opt[0] > '9') return -2;
        unsigned value = opt[0] - '0';
        if (opt[1]) {
            if (opt[1] < '0' || opt[1] > '9' || opt[2]) return -2;
            value = value * 10 + (opt[1] - '0');
        }
        if (value > BB_EGRESS) return -2;
        side = value;
    }
    const char *text = getenv("BLOODBOX_LINK_FD");
    if (!text) return -1;
    char *end;
    long n = strtol(text, &end, 10);
    if (!side || *end || n < 3 || n > INT_MAX) return -2;
    int fd = (int)n, type = 0;
    socklen_t len = sizeof type;
    if (getsockopt(fd, SOL_SOCKET, SO_TYPE, &type, &len) || type != SOCK_DGRAM) return -2;
    struct sockaddr_un addr;
    len = sizeof addr;
    if (getpeername(fd, (struct sockaddr *)&addr, &len) || addr.sun_family != AF_UNIX ||
        len != offsetof(struct sockaddr_un, sun_path)) return -2;
    len = sizeof addr;
    if (getsockname(fd, (struct sockaddr *)&addr, &len) || addr.sun_family != AF_UNIX ||
        len != offsetof(struct sockaddr_un, sun_path)) return -2;
    int flags = fcntl(fd, F_GETFL);
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK)) return -2;
    // Let a guest finish a burst while the peer is between KVM slices.
    // This is a limit, with allocation on demand and a host-defined cap.
    int bytes = 1024 * 1024;
    (void)setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &bytes, sizeof bytes);
    return endpoint = fd;
}

int bb_linked(void) { return endpoint >= 0; }
unsigned bb_link_side(void) { return side; }

// Copy at most a single frame, without retaining guest pointers across
// descriptors. Reject indirect chains and transport offloads we don't offer.
static int packet(struct machine *m, struct bb_virtio *v, const struct bb_ring *ring,
                  uint8_t *frame, size_t limit, int rx, uint16_t *head) {
    memcpy(head, ring->avail + 4 + (v->last_avail % v->size) * 2, 2);
    uint16_t pos = *head;
    size_t copied = 0;
    for (unsigned i = 0; i < v->size; i++) {
        struct vring_desc d;
        if (pos >= v->size) return -1;
        memcpy(&d, ring->table + pos * sizeof d, sizeof d);
        if (d.flags & ~(VRING_DESC_F_NEXT | VRING_DESC_F_WRITE) ||
            !!(d.flags & VRING_DESC_F_WRITE) != rx) return -1;
        uint8_t *p = bb_address(m, d.addr, d.len);
        if (!p) return -1;
        size_t n = d.len;
        if (!rx && n > limit - copied) return -1;
        if (n > limit - copied) n = limit - copied;
        if (rx) {
            memcpy(p, frame + copied, n);
            bb_changed(m, p, n);
        } else {
            memcpy(frame + copied, p, n);
        }
        copied += n;
        if (!(d.flags & VRING_DESC_F_NEXT)) {
            if (rx && copied != limit) return -1;
            return (int)copied;
        }
        pos = d.next;
    }
    return -1;
}

// All state transitions hold bb_device_lock. A write to the eventfd
// interrupts a poll only when the set of necessary events grows.
static void notify(short events) {
    if (wake < 0) return;
    if (!polling) {
        pthread_cond_signal(&available);
    } else if (events & ~polling) {
        uint64_t one = 1;
        ssize_t n;
        do n = write(wake, &one, sizeof one); while (n < 0 && errno == EINTR);
        if (n < 0 && errno != EAGAIN) failed = 1;
        polling |= events;
    }
}

static int transmit(struct machine *m) {
    struct bb_virtio *tx = m->net.queues + 1;
    struct bb_ring ring;
    if (bb_map_ring(m, tx, &ring)) return -1;
    tx->pending = 0;
    uint16_t first = tx->last_avail;
    while (tx->last_avail != ring.end) {
        uint8_t frame[HEADER + FRAME_MAX];
        uint16_t head;
        int n = packet(m, tx, &ring, frame, sizeof frame, 0, &head);
        if (n < 0) return -1;
        if (n < (int)HEADER + 14 || endpoint < 0 || m->training || frame[0] || frame[1]) {
            m->net.dropped++;
        } else {
            ssize_t sent;
            do sent = write(endpoint, frame + HEADER, n - HEADER); while (sent < 0 && errno == EINTR);
            if (sent < 0 && errno == EAGAIN) {
                // Leave this chain in the guest ring. Its owner cannot
                // recycle the bytes before we publish a used descriptor.
                tx->pending = 1;
                break;
            }
            if (sent == n - (ssize_t)HEADER) m->net.transmitted++;
            else m->net.dropped++;
        }
        bb_ring_used(m, tx, &ring, head, 0);
    }
    return first == tx->last_avail ? 0 : bb_ring_publish(m, tx, &ring, BB_NET_IRQ);
}

// On a full guest ring keep frames in the socket's bounded receive buffer.
// One nonblocking burst per lock acquisition bounds interruption of vCPUs.
static int receive(struct machine *m) {
    struct bb_virtio *rx = m->net.queues;
    if (!rx->ready || !(rx->status & VIRTIO_CONFIG_S_DRIVER_OK) ||
        (rx->status & VIRTIO_CONFIG_S_FAILED)) return 0;
    struct bb_ring ring;
    if (bb_map_ring(m, rx, &ring)) return -1;
    if (rx->last_avail == ring.end) return 0;
    uint16_t first = rx->last_avail;
    uint8_t frame[HEADER + FRAME_MAX + 1];
    memset(frame, 0, HEADER);
    frame[10] = 1; // num_buffers, exactly one available chain per packet
    size_t max = rx->features[0] & (1u << VIRTIO_NET_F_MTU) ? FRAME_MAX : 1518u;
    for (unsigned i = 0; rx->last_avail != ring.end && i < BURST; i++) {
        ssize_t n = read(endpoint, frame + HEADER, FRAME_MAX + 1);
        if (n < 0) {
            if (errno == EAGAIN || errno == EINTR) break;
            return -1;
        }
        if (n < 14 || (size_t)n > max) { m->net.dropped++; continue; }
        uint16_t head;
        if (packet(m, rx, &ring, frame, n + HEADER, 1, &head) < 0) return -1;
        bb_ring_used(m, rx, &ring, head, n + HEADER);
        m->net.received++;
    }
    if (rx->last_avail != first && bb_ring_publish(m, rx, &ring, BB_NET_IRQ)) return -1;
    return 1;
}

static void *reader(void *unused) {
    (void)unused;
    pthread_mutex_lock(&bb_device_lock);
    started = 1;
    pthread_cond_signal(&available);
    for (;;) {
        while (!current || failed || (rx_waiting && !current->net.queues[1].pending))
            pthread_cond_wait(&available, &bb_device_lock);
        polling = (rx_waiting ? 0 : POLLIN) | (current->net.queues[1].pending ? POLLOUT : 0);
        struct pollfd fds[] = {{endpoint, polling, 0}, {wake, POLLIN, 0}};
        pthread_mutex_unlock(&bb_device_lock);
        int n;
        do n = poll(fds, 2, -1); while (n < 0 && errno == EINTR);
        pthread_mutex_lock(&bb_device_lock);
        polling = 0;
        if (n < 0 || (fds[0].revents & POLLNVAL) || (fds[1].revents & ~POLLIN)) {
            failed = 1;
            continue;
        }
        if (fds[1].revents) {
            uint64_t count;
            ssize_t got;
            do got = read(wake, &count, sizeof count); while (got < 0 && errno == EINTR);
            if (got != sizeof count) failed = 1;
        }
        // Never trust a machine pointer or queue state across poll. During
        // that interval a snapshot restore can replace the entire guest.
        if (!current || failed) continue;
        if (fds[0].revents & POLLIN) {
            int rc = receive(current);
            if (rc < 0) failed = 1;
            rx_waiting = !rc;
        }
        if ((fds[0].revents & POLLOUT) && current->net.queues[1].pending &&
            transmit(current)) failed = 1;
        if (fds[0].revents & (POLLERR | POLLHUP)) failed = 1;
    }
    return NULL;
}

int bb_link_worker(void) {
    if (endpoint < 0) return 0;
    wake = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    if (wake < 0) return -1;
    pthread_attr_t attr;
    pthread_t thread;
    if (pthread_attr_init(&attr) || pthread_attr_setstacksize(&attr, 192 * 1024) ||
        pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED)) return -1;
    int rc = pthread_create(&thread, &attr, reader, NULL);
    pthread_attr_destroy(&attr);
    if (rc) return -1;
    pthread_mutex_lock(&bb_device_lock);
    while (!started) pthread_cond_wait(&available, &bb_device_lock);
    pthread_mutex_unlock(&bb_device_lock);
    return 0;
}

// A stopped VM cannot receive DMA. All snapshot, reset and teardown
// operations occur after this same lock has fenced the receiver.
void bb_net_run(struct machine *m) {
    pthread_mutex_lock(&bb_device_lock);
    current = m;
    failed = 0;
    uint32_t carrier = endpoint >= 0 && !m->training;
    if (m->net.carrier != carrier) {
        m->net.carrier = carrier;
        if (m->net.queues[0].status & VIRTIO_CONFIG_S_DRIVER_OK) {
            m->net.queues[0].interrupt |= VIRTIO_MMIO_INT_CONFIG;
            if (bb_pulse(m->vm, BB_NET_IRQ)) failed = 1;
        }
    }
    rx_waiting = 0;
    if (m->net.queues[1].pending && !carrier && transmit(m)) failed = 1;
    notify(POLLIN | (m->net.queues[1].pending ? POLLOUT : 0));
    pthread_mutex_unlock(&bb_device_lock);
}

int bb_net_pause(void) {
    pthread_mutex_lock(&bb_device_lock);
    current = NULL;
    int rc = failed ? -1 : 0;
    pthread_mutex_unlock(&bb_device_lock);
    return rc;
}

// The guest has gone back in time, but its proxy has not. Discard answers to
// the abandoned timeline, then tell the proxy to drop every connection. An
// ordinary peer link has no such party, and its group restores all members.
// The VM must not continue unless the proxy is certain to get this frame.
int bb_net_reset(struct machine *m) {
    if (m->side != BB_EGRESS || endpoint < 0 || m->training) return 0;
    static const uint8_t order[60] = {2, 0xbb, 0, 0, 0, 2, 2, 0xbb, 0, 0, 0, BB_EGRESS, 0x88, 0xb5};
    int rc = -1;
    pthread_mutex_lock(&bb_device_lock);
    uint8_t frame[FRAME_MAX];
    for (unsigned i = 0; i < 65536; i++) {
        ssize_t n = read(endpoint, frame, sizeof frame);
        if (n < 0 && errno != EINTR) break;
    }
    for (unsigned tries = 0; rc && tries < 100; tries++) {
        ssize_t n = write(endpoint, order, sizeof order);
        if (n == (ssize_t)sizeof order) rc = 0;
        else if (n < 0 && errno == EAGAIN) {
            struct pollfd fds[] = {{endpoint, POLLOUT, 0}, {-1, 0, 0}};
            (void)poll(fds, 2, 20);
        } else if (n < 0 && errno != EINTR) break;
    }
    pthread_mutex_unlock(&bb_device_lock);
    return rc;
}

#define NET_FEATURES ((1u << VIRTIO_NET_F_MAC) | (1u << VIRTIO_NET_F_STATUS) | (1u << VIRTIO_NET_F_MTU))

static int write_reg(struct machine *m, unsigned off, uint32_t val) {
    struct bb_virtio *v = m->net.queues;
    if (off != VIRTIO_MMIO_QUEUE_NOTIFY) {
        bb_device_write(v, 2, NET_FEATURES, off, val);
        if (off == VIRTIO_MMIO_STATUS && val) {
            rx_waiting = 0;
            notify(POLLIN);
        }
        return 0;
    }
    if (!(v->status & VIRTIO_CONFIG_S_DRIVER_OK) || (v->status & VIRTIO_CONFIG_S_FAILED)) return 0;
    if (val == 0 && rx_waiting) {
        rx_waiting = 0;
        notify(POLLIN);
    }
    if (val == 1 && !v[1].pending) {
        int rc = transmit(m);
        if (v[1].pending) notify(POLLOUT);
        return rc;
    }
    return 0;
}

int bb_net_mmio(struct machine *m, struct kvm_run *r) {
    unsigned off = r->mmio.phys_addr - BB_NET_BASE, len = r->mmio.len;
    if (len > sizeof r->mmio.data || !len) return -1;
    if (off >= VIRTIO_MMIO_CONFIG) {
        if (!r->mmio.is_write) {
            struct virtio_net_config config = {
                .mtu = MTU,
                .mac = {0x02, 0xbb, 0x00, 0x00, 0x00, m->side},
                .status = endpoint >= 0 && !m->training ? VIRTIO_NET_S_LINK_UP : 0
            };
            off -= VIRTIO_MMIO_CONFIG;
            memset(r->mmio.data, 0, len);
            if (off + len <= sizeof config)
                memcpy(r->mmio.data, (uint8_t *)&config + off, len);
        }
        return 0;
    }
    if (len != 4 || off % 4) return 0;
    uint32_t val;
    int rc = 0;
    pthread_mutex_lock(&bb_device_lock);
    if (r->mmio.is_write) {
        memcpy(&val, r->mmio.data, 4);
        rc = write_reg(m, off, val);
    } else {
        val = bb_device_read(m->net.queues, 2, VIRTIO_ID_NET, NET_FEATURES, off);
        memcpy(r->mmio.data, &val, 4);
    }
    pthread_mutex_unlock(&bb_device_lock);
    return rc;
}
