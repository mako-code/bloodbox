#pragma once
#include "virtio.h"

#define BB_BALLOON_BASE (BB_MMIO_BASE + 6 * 4096ull)
#define BB_BALLOON_IRQ 12

// The guest owns its page lists. Nothing in this device refers to a host
// pointer, mapping or file descriptor, even during a live balloon change.
struct bb_balloon {
    struct bb_virtio queues[3];
    // Formerly four zero padding bytes before reported in BLOOD006.
    uint32_t target, actual, generation, no_reports;
    uint64_t reported, advised;
};
_Static_assert(offsetof(struct bb_balloon, reported) == sizeof(struct bb_virtio)*3 + 16,
               "checkpoint balloon layout changed");

int bb_balloon_mmio(struct machine *m, struct kvm_run *r);
int bb_balloon_target(struct machine *m, unsigned mib);
int bb_balloon_ready(const struct machine *m);
int bb_balloon_reports(const struct machine *m);
