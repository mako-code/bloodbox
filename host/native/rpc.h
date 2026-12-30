#pragma once
// Local one-request-at-a-time transport. The trusted controller and the
// sandboxed VMM share these bytes. No guest memory aliases this mapping.
#include <errno.h>
#include <stdatomic.h>
#include <stdint.h>
#include <time.h>
#include <unistd.h>

#define RPC_REQUEST (1u << 20)
#define RPC_REPLY (8u << 20)
#define RPC_MAGIC 0x42425204u
#define RPC_GROUP 128

struct rpc_frame {
    _Atomic uint32_t request, reply;
    uint32_t magic, size;
    _Alignas(64) uint8_t bytes[RPC_REPLY];
};
_Static_assert(ATOMIC_INT_LOCK_FREE == 2, "requires lock-free atomics");

enum { POLLING, ASLEEP, PUBLISHED };

// While the peer is polling, the fast path is one release operation.
// Once asleep, a byte on its ordinary pipe wakes it. Closing the pipe
// also releases the peer on process death without periodic wake-ups.
static inline int rpc_post(_Atomic uint32_t *signal, int fd) {
    unsigned previous = atomic_exchange_explicit(signal, PUBLISHED, memory_order_release);
    if (previous == POLLING) return 0;
    if (previous != ASLEEP) return -1;
    ssize_t n;
    do n = write(fd, "b", 1); while (n < 0 && errno == EINTR);
    return n == 1 ? 0 : -1;
}

static inline uint64_t rpc_now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}

static inline int rpc_wait(_Atomic uint32_t *signal, int fd, unsigned spin_us) {
    if (spin_us) {
        uint64_t end = rpc_now() + spin_us * 1000ull;
        do {
            for (int i = 0; i < 16; i++) {
                if (atomic_load_explicit(signal, memory_order_relaxed) == PUBLISHED)
                    goto consume;
                __builtin_ia32_pause();
            }
        } while (rpc_now() < end);
    }
    unsigned expected = POLLING;
    if (atomic_compare_exchange_strong_explicit(signal, &expected, ASLEEP,
                                                memory_order_acq_rel, memory_order_relaxed)) {
        uint8_t byte;
        ssize_t n;
        do n = read(fd, &byte, 1); while (n < 0 && errno == EINTR);
        if (n != 1 || byte != 'b') return -1;
    }
consume:
    return atomic_exchange_explicit(signal, POLLING, memory_order_acquire) == PUBLISHED ? 0 : -1;
}
