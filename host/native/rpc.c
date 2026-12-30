#define _GNU_SOURCE
#include "rpc.h"
#include <fcntl.h>
#include <limits.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>

static struct rpc_frame *frame;
static unsigned remain, offset;
static uint8_t *group;
static unsigned length, next, written;

int bb_rpc_open(void) {
    const char *opt = getenv("BLOODBOX_SHM_FD");
    if (!opt) return 0;
    char *end;
    long n = strtol(opt, &end, 10);
    if (*end || n < 3 || n > INT_MAX) return -1;
    int fd = (int)n;
    struct stat s;
    const int required = F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL;
    int seals = fcntl(fd, F_GET_SEALS);
    if (seals < 0 || (seals & required) != required ||
        fstat(fd, &s) || !S_ISREG(s.st_mode) || s.st_nlink || s.st_uid != geteuid() ||
        (s.st_mode & 0077) || s.st_size != sizeof *frame) return -1;
    frame = mmap(NULL, sizeof *frame, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    return frame == MAP_FAILED || frame->magic != RPC_MAGIC ? -1 : 0;
}

int bb_rpc_active(void) {
    return frame != NULL;
}

// A NUL prefix selects a bounded series of JSON Lines. Copy it once before
// reusing the shared area for replies. Each request still goes through
// Blood's normal parser, dispatch, budget checks and result encoding.
static int begin_group(unsigned bytes) {
    if (bytes < 2) return -1;
    group = malloc(bytes);
    if (!group) return -1;
    memcpy(group, frame->bytes + 1, bytes);
    unsigned at = 0, count = 0;
    while (at < bytes) {
        const uint8_t *end = memchr(group + at, '\n', bytes - at);
        if (!end || end == group + at || group[at] <= 4 || ++count > RPC_GROUP) {
            free(group);
            group = NULL;
            return -1;
        }
        at = (unsigned)(end - group) + 1;
    }
    length = bytes;
    next = written = 0;
    return 0;
}

// Copy each frame into private memory before Blood parses the JSON.
// A negative count denotes a continuation. Zero denotes end of input.
int bb_rpc_read(uint8_t *dest, size_t capacity) {
    if (!remain) {
        if (!group) {
            if (rpc_wait(&frame->request, STDIN_FILENO, 45)) return 0;
            remain = frame->size;
            if (!remain || remain > RPC_REQUEST) return 0;
            if (!frame->bytes[0] && begin_group(remain - 1)) return 0;
            offset = 0;
        }
        if (group) {
            const uint8_t *end = memchr(group + next, '\n', length - next);
            if (!end) return 0;
            offset = next;
            next = (unsigned)(end - group) + 1;
            remain = next - offset - 1;
        }
    }
    int n = (int)(remain < capacity ? remain : capacity);
    memcpy(dest, (group ? group : frame->bytes) + offset, n);
    offset += n;
    remain -= n;
    return remain ? -n : n;
}

static int send_group(void) {
    frame->bytes[written++] = ']';
    frame->size = written;
    written = 0;
    return rpc_post(&frame->reply, STDOUT_FILENO);
}

// Private SDK frames contain a little-endian length and the normal JSON
// metadata followed by raw stdout and stderr. The guest sees only its
// own bounded mailbox. Never expose a pointer into this shared mapping.
int bb_rpc_write_raw(const uint8_t *header, size_t length, const uint8_t *data, size_t size) {
    if (!frame || group || !length || length > RPC_REPLY - 4 || size > RPC_REPLY - 4 - length)
        return -1;
    uint32_t n = length;
    memcpy(frame->bytes, &n, 4);
    memcpy(frame->bytes + 4, header, n);
    if (size) memcpy(frame->bytes + 4 + n, data, size);
    frame->size = 4 + length + size;
    return rpc_post(&frame->reply, STDOUT_FILENO);
}

int bb_rpc_write(const uint8_t *source, size_t size) {
    if (!size || size > RPC_REPLY) return -1;
    if (group) {
        // Never split an encoded reply. If it would overflow, transfer the
        // completed prefix and wait for the SDK to release the buffer. This
        // bounds VMM memory even for a run of multi-MiB escaped replies.
        if (size + 2 > RPC_REPLY) return -1;
        if (written + size + 2 > RPC_REPLY) {
            if (send_group() || rpc_wait(&frame->request, STDIN_FILENO, 0) ||
                frame->size != 1 || frame->bytes[0] != 1) return -1;
        }
        frame->bytes[written] = written ? ',' : '[';
        memcpy(frame->bytes + written + 1, source, size);
        written += size + 1;
        if (next != length) return 0;
        free(group);
        group = NULL;
        return send_group();
    }
    memcpy(frame->bytes, source, size);
    frame->size = size;
    return rpc_post(&frame->reply, STDOUT_FILENO);
}
