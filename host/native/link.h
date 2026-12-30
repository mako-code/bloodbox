#pragma once
#include "virtio.h"

#define BB_NET_BASE (BB_MMIO_BASE + 4096ull * BB_VIRT_DEVICES)
#define BB_NET_IRQ 10
// The opposite end is the allowlisting proxy (sdk/egress.py), not a VM.
#define BB_EGRESS 35u

// Checkpoint the NIC and queues. The host endpoint never enters the guest
// address space or the checkpoint. Reattachment is a fresh operator choice.
struct bb_net {
    struct bb_virtio queues[2];
    uint64_t received, transmitted, dropped;
    uint32_t carrier;
};

int bb_link_open(void);
int bb_link_worker(void);
int bb_linked(void);
unsigned bb_link_side(void);
int bb_net_mmio(struct machine *m, struct kvm_run *r);
void bb_net_run(struct machine *m);
int bb_net_pause(void);
int bb_net_reset(struct machine *m);
