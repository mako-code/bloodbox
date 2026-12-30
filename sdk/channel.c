// A small C ABI for the local SDK. Bytes after the returned pointer are
// borrowed until the next request, with locking provided by Box.
#define _GNU_SOURCE
#include "../host/native/rpc.h"
#include <stddef.h>
#include <string.h>

size_t bb_rpc_size(void) {
    return sizeof(struct rpc_frame);
}

void bb_rpc_init(struct rpc_frame *f) {
    atomic_init(&f->request, POLLING);
    atomic_init(&f->reply, POLLING);
    f->magic = RPC_MAGIC;
}

static int exchange(struct rpc_frame *f, int input, int output, unsigned spin_us, const void **response) {
    if (rpc_post(&f->request, input) || rpc_wait(&f->reply, output, spin_us))
        return -1;
    unsigned n = f->size;
    if (!n || n > RPC_REPLY) return -1;
    *response = f->bytes;
    return (int)n;
}

int bb_rpc_call(struct rpc_frame *f, int input, int output,
                const void *line, size_t size, unsigned spin_us, const void **response) {
    if (!size || size > RPC_REQUEST || f->magic != RPC_MAGIC) return -1;
    memcpy(f->bytes, line, size);
    f->size = size;
    return exchange(f, input, output, spin_us, response);
}

int bb_rpc_frame(struct rpc_frame *f, int input, int output, const void *header, size_t length,
                 const void *data, size_t size, unsigned spin_us, const void **response) {
    if (!length || length > RPC_REQUEST - 5 || size > RPC_REQUEST - 5 - length ||
        f->magic != RPC_MAGIC) return -1;
    uint32_t n = length;
    f->bytes[0] = 2;
    memcpy(f->bytes + 1, &n, 4);
    memcpy(f->bytes + 5, header, n);
    if (size) memcpy(f->bytes + 5 + n, data, size);
    f->size = 5 + length + size;
    return exchange(f, input, output, spin_us, response);
}
