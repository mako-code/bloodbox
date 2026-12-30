#pragma once
#include "virtio.h"

#define BB_VPORT_BASE (BB_MMIO_BASE + 8 * 4096ull)
#define BB_VPORT_IRQ 14
enum { BB_RAW_PORT = 1, BB_AGENT_PORT = 2 };

// Port zero has two data queues followed by the two control queues.
// Only this guest-visible part is saved. Unread data stays on the
// guest's transmit ring until a controller supplies room for it.
struct bb_port {
    struct bb_virtio q[4];
    uint8_t mode, announced, ready, connected;
    uint32_t controls, hello;
    uint64_t dropped;
};

// Borrowed only for one synchronous call, while the VM cannot be saved.
struct bb_port_io {
    const uint8_t *input, *marker;
    uint8_t *output;
    uint32_t size, accepted, limit, received, marker_len;
    int more, done;
    struct mailbox *agent;
};

int bb_port_mmio(struct machine *m, struct kvm_run *r);
int bb_port_resume(struct machine *m);
int bb_port_valid(const struct bb_port *port);
int bb_port_ready(const struct bb_port *port);
