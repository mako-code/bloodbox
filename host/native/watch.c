// Attention to the client while a guest call runs. The call timer looks
// here a few times a second. A client which has gone away ends the VM. An
// MCP client also gets its pings answered and can cancel the running call.
// Everything else stays queued, in order, for the ordinary request loop.
#define _GNU_SOURCE
#include "machine.h"
#include "wire.h"
#include <errno.h>
#include <poll.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define QUEUE_LIMIT (4u << 20)
#define PEEK_LIMIT 65536u
#define ID_LIMIT 256u

static struct {
    uint8_t *data;
    size_t used, room;
    size_t scanned; // complete lines before this offset need no second look
    int eof;
} queue;
static uint8_t call_id[ID_LIMIT];
static size_t call_bytes;
static int mcp, cancelled;
static int output = -1; // -1 unknown, 0 not a pipe or socket, 1 watched

void bb_watch_mcp(void) { mcp = 1; }

void bb_begin_call(const uint8_t *id, size_t bytes) {
    cancelled = 0;
    queue.scanned = 0;
    call_bytes = bytes <= ID_LIMIT ? bytes : 0;
    memcpy(call_id, id, call_bytes);
}

int bb_cancelled(void) { return cancelled; }

struct span { const uint8_t *at; size_t bytes; };

static const uint8_t *blank(const uint8_t *p, const uint8_t *end) {
    while (p < end && (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n')) p++;
    return p;
}

static const uint8_t *text(const uint8_t *p, const uint8_t *end) {
    if (p == end || *p != '"') return NULL;
    for (p++; p < end; p++) {
        if (*p == '\\') { if (++p == end) return NULL; }
        else if (*p == '"') return p + 1;
    }
    return NULL;
}

// Return the end of one JSON value. Nested values need only balance: the
// request loop parses each kept line in full.
static const uint8_t *value(const uint8_t *p, const uint8_t *end) {
    if (p == end) return NULL;
    if (*p == '"') return text(p, end);
    if (*p != '{' && *p != '[') {
        const uint8_t *start = p;
        while (p < end && !strchr(",}] \t\r\n", *p)) p++;
        return p == start ? NULL : p;
    }
    unsigned depth = 0;
    while (p < end) {
        if (*p == '"') {
            if (!(p = text(p, end))) return NULL;
            continue;
        }
        if (*p == '{' || *p == '[') depth++;
        else if ((*p == '}' || *p == ']') && !--depth) return p + 1;
        p++;
    }
    return NULL;
}

// Find one key of an object. Duplicates and escaped names have no answer.
static int member(struct span object, const char *key, struct span *found) {
    const uint8_t *p = object.at, *end = p + object.bytes;
    size_t n = strlen(key);
    int count = 0;
    p = blank(p, end);
    if (p == end || *p++ != '{') return 0;
    for (;;) {
        p = blank(p, end);
        if (p < end && *p == '}') return count == 1;
        const uint8_t *name = p;
        if (!(p = text(p, end))) return 0;
        int match = (size_t)(p - name) == n + 2 && !memcmp(name + 1, key, n);
        p = blank(p, end);
        if (p == end || *p++ != ':') return 0;
        const uint8_t *start = p = blank(p, end);
        if (!(p = value(p, end))) return 0;
        if (match) { *found = (struct span){start, (size_t)(p - start)}; count++; }
        p = blank(p, end);
        if (p < end && *p == ',') p++;
        else if (p == end || *p != '}') return 0;
    }
}

static int equals(struct span s, const char *literal) {
    return s.bytes == strlen(literal) && !memcmp(s.at, literal, s.bytes);
}

static int valid_id(struct span id) {
    if (!id.bytes || id.bytes > ID_LIMIT) return 0;
    if (*id.at == '"') return 1;
    for (size_t i = 0; i < id.bytes; i++)
        if ((id.at[i] < '0' || id.at[i] > '9') && (i || id.at[i] != '-')) return 0;
    return 1;
}

// Return 1 once the line needs no further handling.
static int urgent(struct span line, int writable) {
    struct span version, method, id, params;
    if (!member(line, "jsonrpc", &version) || !equals(version, "\"2.0\"") ||
        !member(line, "method", &method)) return 0;
    if (equals(method, "\"ping\"")) {
        if (!writable || !member(line, "id", &id) || !valid_id(id)) return 0;
        static const char head[] = "{\"jsonrpc\":\"2.0\",\"id\":", tail[] = ",\"result\":{}}\n";
        uint8_t reply[sizeof head + ID_LIMIT + sizeof tail];
        size_t n = sizeof head - 1;
        memcpy(reply, head, n);
        memcpy(reply + n, id.at, id.bytes);
        n += id.bytes;
        memcpy(reply + n, tail, sizeof tail - 1);
        n += sizeof tail - 1;
        // A ready pipe accepts a short record at once.
        return write(1, reply, n) == (ssize_t)n;
    }
    if (equals(method, "\"notifications/cancelled\"") && call_bytes &&
        member(line, "params", &params) && member(params, "requestId", &id) &&
        id.bytes == call_bytes && !memcmp(id.at, call_id, call_bytes)) {
        cancelled = 1;
        return 1;
    }
    return 0;
}

static void scan(int writable) {
    while (queue.scanned < queue.used) {
        uint8_t *line = queue.data + queue.scanned;
        uint8_t *stop = memchr(line, '\n', queue.used - queue.scanned);
        if (!stop) return;
        size_t n = (size_t)(stop - line) + 1;
        if (n <= PEEK_LIMIT && urgent((struct span){line, n - 1}, writable)) {
            memmove(line, line + n, queue.used - queue.scanned - n);
            queue.used -= n;
        } else queue.scanned += n;
    }
}

static int fill(void) {
    if (queue.used == queue.room) {
        size_t room = queue.room ? queue.room * 2 : 65536;
        uint8_t *next = room > QUEUE_LIMIT ? NULL : realloc(queue.data, room);
        if (!next) return -1;
        queue.data = next;
        queue.room = room;
    }
    ssize_t n;
    do n = read(0, queue.data + queue.used, queue.room - queue.used);
    while (n < 0 && errno == EINTR);
    if (n <= 0) { queue.eof = 1; return n ? -1 : 0; }
    queue.used += (size_t)n;
    return 0;
}

// Return at most the rest of one line. Later lines remain here, where a
// running call can see them. Zero is the end of input.
int bb_input(uint8_t *chunk, size_t room) {
    if (!room) return -1;
    if (!queue.used && !queue.eof && fill()) return -1;
    if (!queue.used) return 0;
    size_t n = queue.used < room ? queue.used : room;
    if (n > INT32_MAX) n = INT32_MAX;
    uint8_t *stop = memchr(queue.data, '\n', n);
    if (stop) n = (size_t)(stop - queue.data) + 1;
    memcpy(chunk, queue.data, n);
    memmove(queue.data, queue.data + n, queue.used - n);
    queue.used -= n;
    return (int)n;
}

// Nonzero if nobody can receive the reply any more.
int bb_attend(struct machine *m) {
    if (output < 0) {
        struct stat s;
        output = !fstat(1, &s) && (S_ISFIFO(s.st_mode) || S_ISSOCK(s.st_mode));
    }
    int listen = mcp && !queue.eof && queue.used < QUEUE_LIMIT;
    struct pollfd fds[2] = {
        {listen ? 0 : -1, POLLIN, 0}, {output ? 1 : -1, mcp ? POLLOUT : 0, 0}
    };
    int n;
    do n = poll(fds, 2, 0); while (n < 0 && errno == EINTR);
    if (n < 0) return 0;
    if (fds[1].revents & (POLLERR | POLLHUP | POLLNVAL)) return 1;
    if (!mcp) return 0;
    if (fds[0].revents) (void)fill();
    scan(!output || (fds[1].revents & POLLOUT));
    if (cancelled && !m->compat && !m->system)
        __atomic_store_n(BB_CANCEL(m->box), 1, __ATOMIC_RELAXED);
    return 0;
}
