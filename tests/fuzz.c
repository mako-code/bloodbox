// Hostile input for the parts of the VMM which parse guest memory, and for
// the scanner of queued client requests. Needs neither KVM nor a guest.
//
//     make fuzz                     a fixed set of seeds
//     build/fuzz SEED COUNT         other seeds, in parallel if you like
//     clang -fsanitize=fuzzer,...   LLVMFuzzerTestOneInput is a normal target
//
// Guest RAM lies between inaccessible pages, so one byte too far is fatal.
#define _GNU_SOURCE
#include "../host/native/machine.h"
#include "../host/native/wire.h"
#include "../host/native/agent.h"
#include "../host/native/link.c" // for its receive path, normally on a thread
#include <errno.h>
#include <fcntl.h>
#include <linux/virtio_blk.h>
#include <linux/virtio_config.h>
#include <linux/virtio_console.h>
#include <linux/virtio_mmio.h>
#include <linux/virtio_ring.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>

// Called from Blood, so no C header declares them.
void bb_watch_mcp(void);
void bb_begin_call(const uint8_t *id, size_t bytes);
int bb_input(uint8_t *chunk, size_t room);

#define RAM (4u << 20)
#define DISK (1u << 20)
#define CHECK(x) do { if (!(x)) { fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #x); abort(); } } while (0)

// Interrupt injection is the only system call the devices make.
int __wrap_ioctl(int fd, unsigned long op, ...) { (void)fd; (void)op; return 0; }

int bb_new_generation(struct machine *m, int notify) { (void)m; (void)notify; return 0; }
void bb_end_series(struct machine *m) { (void)m; }
int bb_can_scan(void) { return 0; }

static struct input { const uint8_t *at, *end; } in;
static uint32_t take(unsigned bytes) {
    uint32_t v = 0;
    while (bytes--) v = v << 8 | (in.at < in.end ? *in.at++ : 0);
    return v;
}
static uint32_t below(uint32_t n) { return take(n > 256 ? 4 : 1) % n; }

static uint8_t *guarded(size_t bytes, int access) {
    uint8_t *p = mmap(NULL, bytes + 8192, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS | MAP_NORESERVE, -1, 0);
    CHECK(p != MAP_FAILED && !mprotect(p + 4096, bytes, access));
    return p + 4096;
}

static struct machine *m;
static uint8_t *ram, *root, *project, *data, *mail;
static int peer = -1;
static struct bb_port_io io;

static void once(void) {
    if (ram) return;
    ram = guarded(RAM, PROT_READ | PROT_WRITE);
    root = guarded(DISK, PROT_READ); // a write to a read-only image is fatal
    project = guarded(4096, PROT_READ);
    data = guarded(DISK, PROT_READ | PROT_WRITE);
    mail = guarded((BB_MAIL_SIZE + 4095) & ~4095u, PROT_READ | PROT_WRITE);
    int pair[2];
    CHECK(!socketpair(AF_UNIX, SOCK_DGRAM | SOCK_NONBLOCK, 0, pair));
    char text[16];
    snprintf(text, sizeof text, "%d", pair[0]);
    CHECK(!setenv("BLOODBOX_LINK_SIDE", "35", 1) && !setenv("BLOODBOX_LINK_FD", text, 1));
    CHECK(bb_link_open() == pair[0]);
    peer = pair[1];
}

static uint32_t access32(uint64_t address, int write, uint32_t value) {
    struct kvm_run r = {0};
    r.mmio.phys_addr = address;
    r.mmio.len = 4;
    r.mmio.is_write = write;
    memcpy(r.mmio.data, &value, 4);
    (void)bb_mmio(m, &r);
    memcpy(&value, r.mmio.data, 4);
    return value;
}

static uint64_t somewhere(uint32_t bytes) {
    switch (below(8)) {
    case 0: return ((uint64_t)take(4) << 32) | take(4);
    case 1: return RAM - below(bytes + 2);       // around the end of RAM
    case 2: return BB_HIGH_RAM - below(4096);    // around the hole
    default: return below(RAM);
    }
}

// A plausible driver: an honest initialization, then arbitrary contents.
static void queue(uint64_t base, unsigned id, unsigned count, uint64_t ring) {
    access32(base + VIRTIO_MMIO_QUEUE_SEL, 1, id);
    access32(base + VIRTIO_MMIO_QUEUE_NUM, 1, count);
    uint64_t table = ring, avail = ring + 16 * count, used = (avail + 4 + 2 * count + 3) & ~3ull;
    if (!below(40)) table = somewhere(16 * count);
    if (!below(40)) avail = somewhere(4 + 2 * count);
    if (!below(40)) used = somewhere(4 + 8 * count);
    static const unsigned reg[] = {VIRTIO_MMIO_QUEUE_DESC_LOW, VIRTIO_MMIO_QUEUE_AVAIL_LOW, VIRTIO_MMIO_QUEUE_USED_LOW};
    const uint64_t at[] = {table, avail, used};
    for (unsigned i = 0; i < 3; i++) {
        access32(base + reg[i], 1, (uint32_t)at[i]);
        access32(base + reg[i] + 4, 1, (uint32_t)(at[i] >> 32));
    }
    access32(base + VIRTIO_MMIO_QUEUE_READY, 1, 1);
}

enum kind { BLOCK, NET, BALLOON, HVC, PORT };
static void device(enum kind kind, uint64_t base, unsigned queues) {
    unsigned count = below(8) ? 1u << (1 + below(8)) : below(300);
    access32(base + VIRTIO_MMIO_STATUS, 1, 0);
    for (unsigned sel = 0; sel < 2; sel++) {
        access32(base + VIRTIO_MMIO_DEVICE_FEATURES_SEL, 1, sel);
        uint32_t offered = access32(base + VIRTIO_MMIO_DEVICE_FEATURES, 0, 0);
        access32(base + VIRTIO_MMIO_DRIVER_FEATURES_SEL, 1, sel);
        access32(base + VIRTIO_MMIO_DRIVER_FEATURES, 1, below(16) ? offered : take(4));
    }
    access32(base + VIRTIO_MMIO_STATUS, 1, VIRTIO_CONFIG_S_FEATURES_OK);
    for (unsigned i = 0; i < queues; i++) queue(base, i, count, 0x10000 + i * 0x4000);
    access32(base + VIRTIO_MMIO_STATUS, 1, VIRTIO_CONFIG_S_FEATURES_OK | VIRTIO_CONFIG_S_DRIVER_OK);
    int talking = kind == PORT && below(4);
    if (talking) {
        // The handshake takes many exact messages. Begin after it as well.
        m->port.announced = m->port.ready = m->port.connected = 1;
        if (m->port.mode == BB_AGENT_PORT) m->port.hello = sizeof BB_AGENT_HELLO - 1;
        if (below(4)) io.accepted = io.size;
    }
    for (unsigned round = below(12) + 1; round-- && in.at < in.end;) {
        unsigned id = below(queues);
        uint8_t *ring = ram + 0x10000 + id * 0x4000;
        unsigned chain = below(5) + 1, control = kind == PORT && id > 1;
        int inward = kind == BALLOON ? id == 2 : !(id & 1); // written by the device
        if (control) chain = 1;
        for (unsigned i = 0; i < chain; i++) {
            unsigned last = i == chain - 1;
            struct vring_desc d = {.addr = 0x80000 + 0x2000 * i, .len = i == 0 ? 16 : last ? 1 : 512u << below(5),
                .flags = last ? VRING_DESC_F_WRITE : VRING_DESC_F_NEXT, .next = (uint16_t)(i + 1)};
            if (i && !last && below(2)) d.flags |= VRING_DESC_F_WRITE;
            if (kind != BLOCK) {
                d.flags = (last ? 0 : VRING_DESC_F_NEXT) | (inward ? VRING_DESC_F_WRITE : 0);
                d.len = control ? (id == 3 ? 8 : 64) : 1 + below(below(2) ? 64 : 9100);
            }
            switch (below(16)) {
            case 0: d.addr = somewhere(d.len); break;
            case 1: d.len = take(4); break;
            case 2: d.len = below(20000); break;
            case 3: d.flags = (uint16_t)take(2); break;
            case 4: d.next = (uint16_t)take(2); break;
            case 5: d.flags ^= VRING_DESC_F_WRITE; break;
            default: break;
            }
            memcpy(ring + i * sizeof d, &d, sizeof d);
        }
        struct virtio_blk_outhdr h = {.type = below(4) == 3 ? take(4) : (uint32_t[]){0, 1, VIRTIO_BLK_T_GET_ID}[below(3)],
            .sector = below(4) ? below(DISK / 512 + 4) : take(4) | (uint64_t)take(4) << 32};
        memcpy(ram + 0x80000, &h, sizeof h);
        if (below(3) == 0) {
            // Also valid as page numbers for a balloon and as port messages.
            struct virtio_console_control c = {below(8) == 0, (uint16_t)below(9), (uint16_t)(below(8) ? 1 : below(3))};
            memcpy(ram + 0x80000, &c, sizeof c);
            if (kind == PORT && id == 1) memcpy(ram + 0x80000, BB_AGENT_HELLO, sizeof BB_AGENT_HELLO - 1);
        }
        if (talking && id == 1) {
            struct result answer = {.out_len = below(9000), .err_len = below(16) ? below(9000) : take(4)};
            memcpy(ram + 0x80000, &answer, sizeof answer);
        }
        uint16_t head = below(12) ? 0 : (uint16_t)take(2), index;
        uint8_t *avail = ring + 16 * count;
        if (count && avail + 4 + 2 * count < ram + RAM) {
            memcpy(&index, avail + 2, 2);
            memcpy(avail + 4 + 2 * (index % count), &head, 2);
            index += below(20) ? 1 : (uint16_t)take(2);
            memcpy(avail + 2, &index, 2);
        }
        access32(base + VIRTIO_MMIO_QUEUE_NOTIFY, 1, below(20) ? id : take(4));
        if (!below(6)) access32(base + (take(2) & 0xffc), 1, take(4));
        if (!below(6)) (void)access32(base + (take(2) & 0xffc), 0, 0);
        if (!below(6)) {
            uint8_t frame[9100] = {0};
            (void)!write(peer, frame, below(sizeof frame));
            bb_net_run(m);
            (void)receive(m);
            if (m->net.queues[1].pending) (void)transmit(m);
            (void)bb_net_pause();
            while (read(peer, frame, sizeof frame) > 0) {}
        }
    }
}

static void uart(void) {
    for (unsigned i = below(100); i--;) {
        struct kvm_run r = {0};
        uint8_t bytes[64];
        r.io.size = below(12) ? 1 : 1u << below(3);
        r.io.count = 1 + below(sizeof bytes / 4);
        r.io.port = 0x3f8 + below(8);
        r.io.direction = below(2) ? KVM_EXIT_IO_IN : KVM_EXIT_IO_OUT;
        for (unsigned j = 0; j < sizeof bytes; j++) bytes[j] = (uint8_t)take(1);
        (void)bb_uart_io(m, &r, bytes);
        CHECK(m->uart.pending <= BB_UART_OUT && m->uart.count <= BB_UART_IN && m->uart.first < BB_UART_IN);
        if (!below(4)) (void)bb_uart_drained(m);
    }
}

static void devices(void) {
    once();
    struct machine fresh = {.vm = -1, .base = -1, .origin = -1, .count = 1, .size = RAM, .ram = ram};
    static struct machine box;
    static uint64_t dirty[RAM / 4096 / 64 * 2];
    box = fresh;
    m = &box;
    io = (struct bb_port_io){0};
    memset(ram + 0x10000, 0, 0x18000);
    memset(dirty, 0, sizeof dirty);
    m->dirty = dirty;
    m->rolling = 1;
    m->compat = 1;
    m->side = BB_EGRESS;
    m->disk = root;
    m->project = project;
    m->box = (struct mailbox *)mail;
    m->files.image.size = DISK;
    m->files.project.size = 4096;
    if (below(2)) {
        m->files.volume.size = m->drive[0].size = DISK;
        m->drive[0].data = data;
        m->drive_count = 1;
    }
    if (below(2)) {
        m->system = 1;
        m->hvc = below(2);
        m->port.mode = below(2) ? BB_AGENT_PORT : BB_RAW_PORT;
        m->console_limit = below(BB_UART_OUT + 1);
        m->console_marker = (const uint8_t *)"\0\0\0";
        m->console_marker_len = below(4);
        m->console_feed = below(2);
        // A host call in progress, with room for exactly what it asked for.
        uint32_t limit = below(4096) + 1;
        io = (struct bb_port_io){.input = data, .size = below(5000), .limit = limit,
            .output = data + DISK - limit, .marker = (const uint8_t *)"\0\1", .marker_len = below(3), .more = below(2)};
        if (m->port.mode == BB_AGENT_PORT) {
            m->box->length = below(io.size + 1);
            m->box->limit = below(4) ? below(12000) : (uint32_t)sizeof m->box->out;
            io.agent = m->box;
        }
        if (below(8)) m->port_io = &io;
    }
    for (unsigned rounds = 0; rounds < 4 && in.at < in.end; rounds++) {
        switch (below(6)) {
        case 0: device(NET, BB_NET_BASE, 2); break;
        case 1: if (!m->system) device(BALLOON, BB_BALLOON_BASE, 3); break;
        case 2: if (m->hvc) device(HVC, BB_HVC_BASE, 2); break;
        case 3: if (m->port.mode) device(PORT, BB_VPORT_BASE, 4); break;
        case 4: if (m->system && !m->hvc) uart(); break;
        default: device(BLOCK, BB_MMIO_BASE + 4096 * below(BB_VIRT_DEVICES), 1);
        }
        if (m->system) CHECK(bb_uart_input(m, data, below(5000)) >= 0);
        if (!m->system) (void)bb_mmio_resume(m);
        else { (void)bb_hvc_resume(m); (void)bb_port_resume(m); }
        if (m->port.mode) CHECK(bb_port_valid(&m->port));
        if (io.agent && m->port_io && io.received > sizeof(struct result))
            CHECK(m->box->result.out_len <= m->box->limit && m->box->result.err_len <= m->box->limit);
    }
}

// The scanner sees untrusted bytes in arbitrary pieces. It may consume
// only pings and cancellations, and must keep the order of all else.
static void requests(void) {
    static int client = -1, answers = -1;
    if (client < 0) {
        int a[2], b[2];
        CHECK(!pipe2(a, O_NONBLOCK) && !pipe2(b, O_NONBLOCK));
        CHECK(dup2(a[0], 0) == 0 && dup2(b[1], 1) == 1);
        client = a[1];
        answers = b[0];
        bb_watch_mcp();
    }
    static struct machine box;
    box.compat = 1;
    static const char *const parts[] = {
        "{\"jsonrpc\":\"2.0\",\"id\":7,\"method\":\"ping\"}", "{\"jsonrpc\":\"2.0\",\"method\":\"notifications/cancelled\",\"params\":{\"requestId\":12}}",
        "{\"jsonrpc\":\"2.0\",\"id\":12,\"method\":\"tools/call\"}", "\"", "\\", "{", "}", "[", "]", ",", ":", "\"id\":", "\"method\":\"ping\"",
        "\"params\":{\"requestId\":", "null", "-1", " ", "\t", "\\u0000", "\"\\\"\""};
    char sent[4096];
    size_t n = 0;
    while (in.at < in.end && n < sizeof sent - 400) {
        unsigned pick = below(28);
        if (pick < sizeof parts / sizeof *parts) {
            size_t k = strlen(parts[pick]);
            memcpy(sent + n, parts[pick], k);
            n += k;
        } else if (pick < 24) sent[n++] = '\n';
        else if (pick == 24) {
            n += (size_t)snprintf(sent + n, 290, "{\"jsonrpc\":\"2.0\",\"method\":\"ping\",\"id\":\"%0*d\"}", 245 + (int)below(30), 0);
        }
        else sent[n++] = (char)take(1);
    }
    static const char last[] = "\nlast line\n";
    memcpy(sent + n, last, sizeof last - 1);
    n += sizeof last - 1;
    bb_begin_call((const uint8_t *)"12", 2);
    for (size_t at = 0; at < n;) {
        size_t k = 1 + below(200);
        if (k > n - at) k = n - at;
        CHECK(write(client, sent + at, k) == (ssize_t)k);
        at += k;
        CHECK(!bb_attend(&box));
    }
    uint8_t line[8192];
    for (size_t want = 0; want < n;) {
        int got = bb_input(line, sizeof line);
        CHECK(got > 0 && line[got - 1] == '\n');
        size_t used = (size_t)got;
        while (n - want < used || memcmp(sent + want, line, used)) {
            // A missing line was urgent: it must name one of the two methods.
            char *stop = memchr(sent + want, '\n', n - want);
            CHECK(stop);
            size_t size = (size_t)(stop - sent) + 1 - want;
            CHECK(memmem(sent + want, size, "ping", 4) || memmem(sent + want, size, "cancelled", 9));
            want += size;
            CHECK(want < n);
        }
        want += used;
    }
    while (read(answers, line, sizeof line) > 0) {}
}

int LLVMFuzzerTestOneInput(const uint8_t *bytes, size_t size) {
    if (size < 2) return 0;
    in = (struct input){bytes + 1, bytes + size};
    if (bytes[0] % 4) devices();
    else requests();
    return 0;
}

#ifndef BB_LIBFUZZER
static uint64_t current_case;
void __asan_on_error(void);
void __asan_on_error(void) { fprintf(stderr, "repeat with: build/fuzz %llu 1\n", (unsigned long long)current_case); }

int main(int argc, char **argv) {
    uint64_t seed = argc > 1 ? strtoull(argv[1], NULL, 0) : 1;
    uint64_t count = argc > 2 ? strtoull(argv[2], NULL, 0) : 200000;
    // Four processes share the range. A single case needs only one.
    enum { WORKERS = 4 };
    unsigned id = 0;
    int failed = 0;
    if (count > 1) {
        while (id < WORKERS && fork()) id++;
        if (id == WORKERS) {
            for (int status; wait(&status) > 0;) failed |= status;
            if (!failed) fprintf(stderr, "%llu cases from seed %llu\n", (unsigned long long)count, (unsigned long long)seed);
            return failed != 0;
        }
    }
    static uint8_t bytes[2048];
    for (uint64_t i = id; i < count; i += WORKERS) {
        // Each case depends on its own number only, so any one can be repeated.
        uint64_t x = (seed + i) * 0x9e3779b97f4a7c15ull + 1;
        size_t size = 0;
        while (size < sizeof bytes) {
            x ^= x << 13; x ^= x >> 7; x ^= x << 17;
            memcpy(bytes + size, &x, 8);
            size += 8;
        }
        if (argc > 3) fprintf(stderr, "case %llu\n", (unsigned long long)(seed + i));
        current_case = seed + i;
        LLVMFuzzerTestOneInput(bytes, 64 + x % (sizeof bytes - 64));
    }
    return 0;
}
#endif
