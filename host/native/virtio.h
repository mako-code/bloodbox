#pragma once
#include <stdint.h>
#include <stddef.h>
#include <pthread.h>

// Optional conventional devices for a distribution bzImage. All state in
// this structure is guest-visible and can be copied into a checkpoint.
#define BB_MMIO_BASE 0xd0000000ull
#define BB_VIRT_DEVICES 4
#define BB_CONTROL 3
#define BB_IRQ_BASE 5
#define BB_QUEUE_MAX 256
struct bb_virtio {
    uint64_t desc, avail, used;
    uint32_t features_sel, driver_sel, features[2];
    uint32_t queue, size, ready, status, interrupt;
    uint16_t last_avail, last_used;
    uint32_t pending;
};
struct machine;
struct kvm_run;
struct bb_ring {
    uint8_t *table, *avail, *used;
    uint16_t end;
};
extern pthread_mutex_t bb_device_lock;
uint8_t *bb_address(struct machine *m, uint64_t gpa, size_t length);
void bb_changed(struct machine *m, uint8_t *p, size_t length);
int bb_pulse(int vm, unsigned irq);
int bb_map_ring(struct machine *m, struct bb_virtio *v, struct bb_ring *r);
int bb_ring_publish(struct machine *m, struct bb_virtio *v,
                    const struct bb_ring *ring, unsigned irq);
void bb_ring_used(struct machine *m, struct bb_virtio *v, const struct bb_ring *r,
                  uint16_t head, uint32_t bytes);
uint32_t bb_device_read(const struct bb_virtio *v, unsigned count, uint32_t type,
                        uint32_t features, unsigned off);
void bb_device_write(struct bb_virtio *v, unsigned count, uint32_t features,
                     unsigned off, uint32_t val);

int bb_mmio(struct machine *m, struct kvm_run *r);
int bb_mmio_resume(struct machine *m);
static inline unsigned bb_irq(unsigned i) {
    return i == BB_CONTROL ? 11 : BB_IRQ_BASE + i;
}
