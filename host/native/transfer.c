// Stream between a controller-owned anonymous memory file and the bounded
// mailbox. The guest sees only its own workspace path and the current chunk.
// The entire operation is serialized with respect to tools and checkpoints.
#define _GNU_SOURCE
#include "machine.h"
#include <time.h>
#include <unistd.h>

#define MAX_TRANSFER (1ull << 30)

static int64_t stream(int fd, int put, uint64_t size, const uint8_t *path, size_t length,
                      struct result *res, uint8_t *buffer, size_t capacity) {
    struct timespec begin, now;
    if (clock_gettime(CLOCK_MONOTONIC, &begin)) return -9;
    uint64_t at = 0;
    for (;;) {
        if (clock_gettime(CLOCK_MONOTONIC, &now) || now.tv_sec - begin.tv_sec > 60) break;
        uint32_t chunk = size - at > BB_DATA ? BB_DATA : size - at;
        uint32_t op = READ;
        if (put) {
            if (pread(fd, buffer, chunk, at) != (ssize_t)chunk) break;
            op = size <= BB_DATA ? WRITE : !at ? PUT_START :
                 at + chunk == size ? PUT_END : PUT_MORE;
        }
        int rc = bb_call(op, path, length, buffer, put ? chunk : 0, 10000,
                         put ? BB_DATA : chunk, at, res, buffer, capacity);
        if (rc) return rc;
        if (res->code) return 0; // Guest supplied a bounded error message.
        if (put) {
            at += chunk;
            if (at == size) return at;
        } else {
            if (res->out_len && pwrite(fd, buffer, res->out_len, at) != (ssize_t)res->out_len)
                return -9;
            at += res->out_len;
            if (!(res->flags & 1)) return bb_seal(fd) ? -9 : (int64_t)at;
            if (at >= size) return -10;
            if (res->out_len != chunk) { bb_stop(); return -5; }
        }
    }
    if (put && at && bb_call(PUT_ABORT, NULL, 0, NULL, 0, 10000, BB_DATA, 0,
                            res, buffer, capacity)) {
        bb_stop();
        return -5;
    }
    return -9;
}

int64_t bb_transfer(int put, const uint8_t *path, size_t length, uint64_t limit,
                    struct result *res, uint8_t *buffer, size_t capacity) {
    uint64_t bytes;
    int fd = bb_received_file(put ? 'P' : 'G', put, &bytes);
    if (fd < 0) return -9;
    int64_t result = -9;
    if (length && length <= 4095 && limit && limit <= MAX_TRANSFER && capacity >= 2 * BB_DATA) {
        if (bytes > limit) result = -10;
        else result = stream(fd, put, put ? bytes : limit, path, length, res, buffer, capacity);
    }
    close(fd);
    return result;
}
