/* virtio-mmio (v2) transport with three device models: a block device, a multiport console whose port 1
 * is the byte channel to the guest agent, and a balloon used only for free page reporting.
 * All queue memory is guest controlled: every address goes through gpa(), and descriptors are
 * copied before being checked. */
#include "vmm.h"
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <sys/uio.h>
#include <time.h>
#include <unistd.h>

#define F_VERSION_1 (1ull << 32)
#define BLK_F_SEG_MAX (1ull << 2)
#define BLK_F_RO (1ull << 5)
#define BLK_F_BLK_SIZE (1ull << 6)
#define BLK_F_FLUSH (1ull << 9)
#define BALLOON_F_REPORTING (1ull << 5)
#define CON_F_MULTIPORT (1ull << 1)
enum { ID_BLK = 2, ID_CONSOLE = 3, ID_BALLOON = 5 };
enum { Q_REPORT = 2 }; /* after inflate and deflate, which this host never asks for */
enum { Q_CTRL_RX = 2, Q_CTRL_TX = 3, Q_RX = 4, Q_TX = 5 };
#define TX_MAX (40u << 20) /* one full response; the agent never has two in flight */
#define SEG_MAX (QUEUE_SIZE - 2)
#define SEND_STALL_NS 20000000000ull /* no progress at all for this long means the guest is wedged */

struct desc { uint64_t addr; uint32_t len; uint16_t flags, next; };

void vio_init(void)
{
    vm.ndev = 1;
    vm.dev[0] = (struct vdev){.id = ID_CONSOLE, .irq = VIO_SPI, .nq = 6, .features = F_VERSION_1 | CON_F_MULTIPORT};
    for (int i = 0; i < 2; i++) {
        if (vm.cfg.disk_fd[i] < 0) continue;
        off_t size = lseek(vm.cfg.disk_fd[i], 0, SEEK_END);
        if (size <= 0) fatal("empty disk");
        vm.dev[vm.ndev] = (struct vdev){.id = ID_BLK, .irq = VIO_SPI + (uint32_t)vm.ndev, .nq = 1,
            .capacity = ((uint64_t)size + 511) / 512, .read_only = vm.cfg.disk_ro[i],
            .features = F_VERSION_1 | BLK_F_SEG_MAX | BLK_F_BLK_SIZE | BLK_F_FLUSH | (vm.cfg.disk_ro[i] ? BLK_F_RO : 0)};
        vm.ndev++;
    }
    vm.dev[vm.ndev] = (struct vdev){.id = ID_BALLOON, .irq = VIO_SPI + (uint32_t)vm.ndev, .nq = 3, .features = F_VERSION_1 | BALLOON_F_REPORTING};
    vm.ndev++;
    if (cow_on()) cow_reset(vm.dev[1].capacity * 512);
}

/* Pop one chain. Returns -1 when empty; *n = 0 flags a malformed chain (completed with length 0). */
static int pop(struct vq *q, struct desc *out, int *n)
{
    uint16_t *avail = gpa(q->avail, 4 + 2ull * q->num);
    struct desc *tbl = gpa(q->desc, 16ull * q->num);
    if (!q->ready || !q->num || !avail || !tbl || q->avail % 2 || q->used % 4) return -1;
    if (__atomic_load_n(&avail[1], __ATOMIC_ACQUIRE) == q->last) return -1;
    uint16_t head = avail[2 + q->last % q->num], i = head;
    q->last++;
    *n = 0;
    if (head >= q->num) return 0;
    for (int k = 0;; k++) {
        if (k >= QUEUE_SIZE || i >= q->num) { *n = 0; break; }
        struct desc d;
        memcpy(&d, &tbl[i], sizeof d);
        if ((d.flags & 4) || !gpa(d.addr, d.len)) { *n = 0; break; }
        out[(*n)++] = d;
        if (!(d.flags & 1)) break;
        i = d.next;
    }
    return head;
}
static void push(struct vq *q, int head, uint32_t len)
{
    uint8_t *used = gpa_w(q->used, 4 + 8ull * q->num);
    if (!used) return;
    uint16_t *idx = (uint16_t *)(used + 2), i = *idx;
    uint32_t e[2] = {(uint32_t)head, len};
    memcpy(used + 4 + 8 * (i % q->num), e, 8);
    __atomic_store_n(idx, (uint16_t)(i + 1), __ATOMIC_RELEASE);
}
static void raise_irq(struct vdev *d, struct vq *q)
{
    __atomic_thread_fence(__ATOMIC_SEQ_CST);
    uint16_t *avail = gpa(q->avail, 4);
    if (avail && (*avail & 1)) return; /* VIRTQ_AVAIL_F_NO_INTERRUPT */
    d->isr |= 1;
    irq_set(d->irq, true);
}

/* ---- block ---- */
static void blk_queue(struct vdev *d)
{
    struct vq *q = &d->q[0];
    struct desc c[QUEUE_SIZE];
    int head, n, disk = (int)(d - vm.dev) - 1, fd = vm.cfg.disk_fd[disk], done = 0;
    bool cow = disk == 0 && cow_on();
    while ((head = pop(q, c, &n)) >= 0) {
        uint32_t written = 0;
        done = 1;
        if (n >= 2 && c[0].len >= 16 && !(c[0].flags & 2) && c[n - 1].len >= 1 && (c[n - 1].flags & 2)) {
            struct { uint32_t type, rsv; uint64_t sector; } h;
            memcpy(&h, gpa(c[0].addr, 16), 16);
            struct iovec v[QUEUE_SIZE];
            uint64_t bytes = 0;
            bool wr = h.type == 1, bad = false;
            for (int i = 1; i < n - 1; i++) {
                v[i - 1] = (struct iovec){(c[i].flags & 2 ? gpa_w : gpa)(c[i].addr, c[i].len), c[i].len};
                bytes += c[i].len;
                if (wr == !!(c[i].flags & 2)) bad = true;
            }
            uint8_t st = 0;
            if (h.type <= 1) {
                if (bad || bytes % 512 || (wr && d->read_only) || h.sector > d->capacity || bytes / 512 > d->capacity - h.sector) st = 1;
                else if (cow ? cow_rw(v, n - 2, h.sector * 512, bytes, wr) : disk_rw(fd, v, n - 2, h.sector * 512, wr)) st = 1;
                else if (!wr) written = (uint32_t)bytes;
            } else if (h.type == 4) {
                if (vm.cfg.durable && fcntl(fd, F_BARRIERFSYNC) && fsync(fd)) st = 1;
            } else st = 2;
            *(uint8_t *)gpa_w(c[n - 1].addr, 1) = st;
            written++;
        }
        push(q, head, written);
    }
    if (done) raise_irq(d, q);
}

/* ---- free page reporting ----
 * The guest lists ranges that are on its free lists and keeps them off limits until the chain completes. */
static void report_queue(struct vdev *d)
{
    struct desc c[QUEUE_SIZE];
    int head, n;
    bool done = false;
    while ((head = pop(&d->q[Q_REPORT], c, &n)) >= 0) {
        for (int i = 0; i < n; i++) if (c[i].flags & 2) ram_release(c[i].addr, c[i].len);
        push(&d->q[Q_REPORT], head, 0);
        done = true;
    }
    if (done) raise_irq(d, &d->q[Q_REPORT]);
}

/* ---- console ---- */
static void ctrl(struct vdev *d, uint32_t port, uint16_t ev, uint16_t val)
{
    struct desc c[QUEUE_SIZE];
    int n, head = pop(&d->q[Q_CTRL_RX], c, &n);
    if (head < 0) return;
    struct { uint32_t id; uint16_t ev, val; } m = {port, ev, val};
    bool ok = n >= 1 && c[0].len >= 8 && (c[0].flags & 2);
    if (ok) memcpy(gpa_w(c[0].addr, 8), &m, 8);
    push(&d->q[Q_CTRL_RX], head, ok ? 8 : 0);
    raise_irq(d, &d->q[Q_CTRL_RX]);
}
static void con_ctrl_tx(struct vdev *d)
{
    struct desc c[QUEUE_SIZE];
    int head, n;
    while ((head = pop(&d->q[Q_CTRL_TX], c, &n)) >= 0) {
        struct { uint32_t id; uint16_t ev, val; } m = {0};
        if (n >= 1 && c[0].len >= 8) memcpy(&m, gpa(c[0].addr, 8), 8);
        push(&d->q[Q_CTRL_TX], head, 0);
        if (m.ev == 0 && m.val) ctrl(d, 1, 1 /* PORT_ADD */, 1);
        /* Linux discards data that arrives before the port is opened, so sending waits for this. */
        if (m.ev == 6 && m.id == 1) { d->port_open = m.val; pthread_cond_signal(&vm.rx_cv); }
        if (m.ev == 3 && m.id == 1 && m.val) ctrl(d, 1, 6 /* PORT_OPEN */, 1);
    }
    raise_irq(d, &d->q[Q_CTRL_TX]);
}
static void con_tx(struct vdev *d)
{
    struct desc c[QUEUE_SIZE];
    int head, n;
    while ((head = pop(&d->q[Q_TX], c, &n)) >= 0) {
        for (int i = 0; i < n; i++) {
            if (c[i].flags & 2) continue;
            if (vm.tx_len + c[i].len > TX_MAX) { vm.dead = true; vm.why = "guest flooded the agent channel"; break; }
            if (vm.tx_len + c[i].len > vm.tx_cap) {
                size_t cap = vm.tx_cap ? vm.tx_cap : 65536;
                while (cap < vm.tx_len + c[i].len) cap *= 2;
                if (!(vm.tx = realloc(vm.tx, cap))) fatal("out of memory");
                vm.tx_cap = cap;
            }
            memcpy(vm.tx + vm.tx_len, gpa(c[i].addr, c[i].len), c[i].len);
            vm.tx_len += c[i].len;
        }
        push(&d->q[Q_TX], head, 0);
    }
    raise_irq(d, &d->q[Q_TX]);
    pthread_cond_signal(&vm.tx_cv);
}

/* Copy bytes into the guest's receive buffers, sleeping whenever it has none posted. */
bool chan_send(const void *p, size_t n)
{
    const uint8_t *b = p;
    struct vdev *d = &vm.dev[0];
    struct vq *q = &d->q[Q_RX];
    uint64_t deadline = now_ns() + SEND_STALL_NS;
    pthread_mutex_lock(&vm.mu);
    while (n && !vm.dead) {
        struct desc c[QUEUE_SIZE];
        int k, head;
        bool any = false;
        while (n && d->port_open && (head = pop(q, c, &k)) >= 0) {
            uint32_t w = 0;
            for (int i = 0; i < k && n; i++) {
                if (!(c[i].flags & 2)) continue;
                size_t m = c[i].len < n ? c[i].len : n;
                memcpy(gpa_w(c[i].addr, m), b, m);
                b += m; n -= m; w += (uint32_t)m;
            }
            push(q, head, w);
            any = true;
        }
        if (any) raise_irq(d, q);
        if (any) deadline = now_ns() + SEND_STALL_NS;
        if (n) {
            uint64_t t = now_ns();
            if (t >= deadline) { vm.dead = true; vm.why = "guest agent stopped reading"; break; }
            struct timespec ts = {(time_t)((deadline - t) / 1000000000), (long)((deadline - t) % 1000000000)};
            pthread_cond_timedwait_relative_np(&vm.rx_cv, &vm.mu, &ts);
        }
    }
    bool ok = !vm.dead;
    pthread_mutex_unlock(&vm.mu);
    return ok;
}
bool chan_recv(void *p, size_t n, uint64_t deadline)
{
    pthread_mutex_lock(&vm.mu);
    while (vm.tx_len < n && !vm.dead) {
        uint64_t t = now_ns();
        if (t >= deadline) { vm.dead = true; vm.why = "guest agent stopped responding"; break; }
        struct timespec ts = {(time_t)((deadline - t) / 1000000000), (long)((deadline - t) % 1000000000)};
        pthread_cond_timedwait_relative_np(&vm.tx_cv, &vm.mu, &ts);
    }
    bool ok = vm.tx_len >= n;
    if (ok) {
        memcpy(p, vm.tx, n);
        vm.tx_len -= n;
        memmove(vm.tx, vm.tx + n, vm.tx_len);
        if (!vm.tx_len && vm.tx_cap > 1 << 20) { free(vm.tx); vm.tx = NULL; vm.tx_cap = 0; }
    }
    pthread_mutex_unlock(&vm.mu);
    return ok;
}

/* ---- registers. Called with vm.mu held. ---- */
uint64_t vio_read(struct vdev *d, uint64_t off, int size)
{
    if (off >= 0x100) {
        uint8_t cfg[64] = {0};
        if (d->id == ID_BLK) {
            uint32_t seg = SEG_MAX, bs = 512;
            memcpy(cfg, &d->capacity, 8); memcpy(cfg + 12, &seg, 4); memcpy(cfg + 20, &bs, 4);
        } else if (d->id == ID_CONSOLE) { uint32_t ports = 2; memcpy(cfg + 4, &ports, 4); }
        uint64_t v = 0;
        if (off - 0x100 + (uint64_t)size <= sizeof cfg) memcpy(&v, cfg + (off - 0x100), (size_t)size);
        return v;
    }
    struct vq *q = d->qsel < d->nq ? &d->q[d->qsel] : NULL;
    switch (off) {
    case 0x00: return 0x74726976;
    case 0x04: return 2;
    case 0x08: return d->id;
    case 0x0c: return 0x584f4242;
    case 0x10: return d->feat_sel == 0 ? (uint32_t)d->features : d->feat_sel == 1 ? d->features >> 32 : 0;
    case 0x34: return q ? (d->id == ID_CONSOLE ? 16 : QUEUE_SIZE) : 0;
    case 0x44: return q ? q->ready : 0;
    case 0x60: return d->isr;
    case 0x70: return d->status;
    default: return 0;
    }
}
static void set_lo(uint64_t *r, uint64_t v) { *r = (*r & ~0xffffffffull) | (uint32_t)v; }
static void set_hi(uint64_t *r, uint64_t v) { *r = (*r & 0xffffffffull) | v << 32; }
void vio_write(struct vdev *d, uint64_t off, uint64_t v)
{
    v = (uint32_t)v;
    struct vq *q = d->qsel < d->nq ? &d->q[d->qsel] : NULL;
    switch (off) {
    case 0x14: d->feat_sel = (uint32_t)v; return;
    case 0x20: if (d->drv_sel == 0) set_lo(&d->drv_features, v); else if (d->drv_sel == 1) set_hi(&d->drv_features, v); return;
    case 0x24: d->drv_sel = (uint32_t)v; return;
    case 0x30: d->qsel = (uint32_t)v; return;
    case 0x50:
        if (v >= d->nq) return;
        if (d->id == ID_BLK) blk_queue(d);
        else if (d->id == ID_BALLOON) { if (v == Q_REPORT) report_queue(d); }
        else if (v == Q_CTRL_TX) con_ctrl_tx(d);
        else if (v == Q_TX) con_tx(d);
        else if (v == Q_RX) pthread_cond_signal(&vm.rx_cv);
        return;
    case 0x64: d->isr &= ~(uint32_t)v; if (!d->isr) irq_set(d->irq, false); return;
    case 0x70:
        d->status = (uint32_t)v;
        if (!v) { memset(d->q, 0, sizeof d->q); d->isr = 0; d->qsel = 0; d->port_open = 0; irq_set(d->irq, false); }
        return;
    }
    if (!q || (q->ready && off != 0x44)) return;
    switch (off) {
    case 0x38: if (v && v <= QUEUE_SIZE && !(v & (v - 1))) q->num = (uint32_t)v; return;
    case 0x44: if (v && !q->ready) q->last = 0; q->ready = v & 1; return;
    case 0x80: set_lo(&q->desc, v); return;
    case 0x84: set_hi(&q->desc, v); return;
    case 0x90: set_lo(&q->avail, v); return;
    case 0x94: set_hi(&q->avail, v); return;
    case 0xa0: set_lo(&q->used, v); return;
    case 0xa4: set_hi(&q->used, v); return;
    }
}
