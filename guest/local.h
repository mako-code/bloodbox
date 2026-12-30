#pragma once
#include <netinet/in.h>
#include <netinet/tcp.h>

#ifndef IP_LOCAL_PORT_RANGE
#define IP_LOCAL_PORT_RANGE 51
#endif

static ssize_t loopback_read(int fd, void *data, size_t size) {
    ssize_t n = recv(fd, data, size, 0);
    if (n > 0) {
        // A request and response can each span several tiny tool calls.
        // QUICKACK is transient. A later receive may need it again.
        int one = 1;
        (void)setsockopt(fd, IPPROTO_TCP, TCP_QUICKACK, &one, sizeof one);
    }
    return n;
}

// The only address here is the guest's own loopback. No endpoint, host
// descriptor or address chosen by the caller crosses the VM boundary.
static int loopback_connect(uint16_t port, int64_t end) {
    struct sockaddr_in dst = {
        .sin_family = AF_INET, .sin_port = htons(port),
        .sin_addr.s_addr = htonl(INADDR_LOOPBACK)
    };
    for (;;) {
        int fd = socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
        if (fd < 0) return -1;
        int one = 1;
        (void)setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
        (void)setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
        // Avoid choosing the destination as our ephemeral source on the
        // default Linux range. Older kernels may ignore this option.
        if (port >= 32768 && port <= 60999) {
            uint32_t range = port < 46884 ? port + 1u : (port - 1u) << 16;
            (void)setsockopt(fd, IPPROTO_IP, IP_LOCAL_PORT_RANGE, &range, sizeof range);
        }
        int rc = connect(fd, (struct sockaddr *)&dst, sizeof dst) ? errno : 0;
        if (rc == EINPROGRESS) {
            struct pollfd p = {fd, POLLOUT, 0};
            int64_t left = end - now_ms();
            int ready = left > 0 ? poll(&p, 1, (int)left) : 0;
            socklen_t len = sizeof rc;
            if (ready > 0) {
                if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &rc, &len)) rc = errno;
            } else rc = ready < 0 ? errno : ETIMEDOUT;
        }
        if (!rc) {
            // A looped-back TCP self-connect can succeed without any
            // listener. Never treat it as readiness, even with custom
            // guest port ranges or without IP_LOCAL_PORT_RANGE.
            struct sockaddr_in local;
            socklen_t len = sizeof local;
            if (getsockname(fd, (struct sockaddr *)&local, &len)) rc = errno;
            else if (len != sizeof local) rc = EIO;
            else if (local.sin_port == dst.sin_port && local.sin_addr.s_addr == dst.sin_addr.s_addr)
                rc = ECONNREFUSED;
            else return fd;
        }
        close(fd);
        int64_t left = end - now_ms();
        if (left <= 0) { errno = ETIMEDOUT; return -1; }
        if (rc != ECONNREFUSED && rc != EINTR) { errno = rc; return -1; }
        usleep(left < 5 ? (useconds_t)left * 1000 : 5000);
    }
}

static void loopback_io(void) {
    int64_t end = now_ms() + b->timeout_ms;
    int fd = loopback_connect((uint16_t)b->offset, end);
    int rc = fd < 0 ? errno : 0;
    uint32_t sent = 0;
    int shut = 0, write_error = 0;
    // A one-shot request. Send and receive concurrently for large streams,
    // half-close after the request and stop at EOF or the first excess byte.
    while (!rc && b->op == TCP) {
        if (!shut && sent == b->length) {
            shutdown(fd, SHUT_WR);
            shut = 1;
        }
        int64_t left = end - now_ms();
        if (left <= 0) { rc = ETIMEDOUT; break; }
        struct pollfd p = {fd, POLLIN | (shut ? 0 : POLLOUT), 0};
        int ready = poll(&p, 1, (int)left);
        if (!ready) { rc = ETIMEDOUT; break; }
        if (ready < 0 && errno == EINTR) continue;
        if (ready < 0) { rc = errno; break; }
        if ((p.revents & POLLOUT) && !shut) {
            ssize_t n = send(fd, b->data + sent, b->length - sent, MSG_NOSIGNAL);
            if (n > 0) sent += n;
            else if (!n || (errno != EAGAIN && errno != EINTR)) {
                // A server can send an answer and close before consuming
                // the entire request. Preserve any queued response bytes.
                write_error = n ? errno : EPIPE;
                shut = 1;
            }
        }
        if (p.revents & (POLLIN | POLLHUP | POLLERR)) {
            uint8_t extra;
            uint32_t room = b->limit - b->result.out_len;
            ssize_t n = loopback_read(fd, room ? b->out + b->result.out_len : &extra, room ? room : 1);
            if (n == 0) {
                if (sent < b->length) rc = EPIPE;
                break;
            }
            if (n < 0) {
                if (errno != EAGAIN && errno != EINTR) rc = errno;
            } else if (room) b->result.out_len += n;
            else { b->result.flags |= 1; break; }
        }
    }
    if (fd >= 0) close(fd);
    if (write_error) rc = write_error;
    if (rc == ETIMEDOUT) { b->result.flags |= 4; b->result.code = 124; }
    else if (rc) { errno = rc; error_reply(); }
}

// Long-lived connections stay inside PID 1, so a branch also inherits
// unread bytes, pending writes, and both endpoints' TCP state. The 48-bit
// caller tag is an opaque handle, never a descriptor or address.
#define STREAM_COUNT 16
#define STREAM_MASK ((1ull << 48) - 1)
struct guest_stream {
    uint64_t id, sent, received;
    uint32_t port, flags;
    int fd, failure;
};
static struct guest_stream streams[STREAM_COUNT];
_Static_assert(offsetof(struct guest_stream, fd) == 32, "stream record layout");

static void list_connections(void) {
    for (unsigned i = 0; i < STREAM_COUNT; i++) {
        struct guest_stream *s = &streams[i];
        if (!s->id) continue;
        if (b->result.out_len + 32 > b->limit) { errno = EOVERFLOW; error_reply(); return; }
        memcpy(b->out + b->result.out_len, s, 32);
        b->result.out_len += 32;
    }
}

// A reset is reported once by the kernel, then recv may return zero.
// A saved failure must survive snapshots and future calls. Report any
// progress first so the caller can account for every byte exactly once.
static int stream_failure(struct guest_stream *s, unsigned mode, int error) {
    struct result *r = &b->result;
    if (!s->failure) s->failure = error;
    s->flags &= ~BB_READ_EOF;
    if (!(mode & 2) && r->out_len < b->limit) {
        ssize_t n = loopback_read(s->fd, b->out + r->out_len, b->limit - r->out_len);
        if (n > 0) {
            r->out_len += n;
            s->received += n;
        }
    }
    return r->accepted || r->out_len ? 0 : s->failure;
}

static int stream_pump(struct guest_stream *s, unsigned mode) {
    struct result *r = &b->result;
    int64_t end = now_ms() + b->timeout_ms;
    if (s->failure) return stream_failure(s, mode, s->failure);
    if ((s->flags & BB_WRITE_CLOSED) && b->length) return EPIPE;
    for (;;) {
        int want_write = r->accepted < b->length;
        if (!want_write && (mode & 1) && !(s->flags & BB_WRITE_CLOSED)) {
            if (shutdown(s->fd, SHUT_WR) && errno != ENOTCONN)
                return stream_failure(s, mode, errno);
            s->flags |= BB_WRITE_CLOSED;
        }
        int want_read = !(mode & 2) && !(s->flags & BB_READ_EOF) && r->out_len < b->limit;
        if (!want_write && (!want_read || r->out_len)) break;
        // Never consume an extra byte to detect truncation. Return the
        // accepted prefix so a caller can pump both directions under load.
        if (r->out_len == b->limit) break;
        int64_t left = end - now_ms();
        struct pollfd p = {s->fd, (want_read ? POLLIN : 0) | (want_write ? POLLOUT : 0), 0};
        int ready = poll(&p, 1, left > 0 ? (int)left : 0);
        if (!ready) break;
        if (ready < 0 && errno == EINTR) {
            if (now_ms() >= end) break;
            continue;
        }
        if (ready < 0) return stream_failure(s, mode, errno);
        if (p.revents & POLLNVAL) return stream_failure(s, mode, EBADF);
        if (want_read && (p.revents & (POLLIN | POLLHUP | POLLERR))) {
            ssize_t n = loopback_read(s->fd, b->out + r->out_len, b->limit - r->out_len);
            if (n > 0) {
                r->out_len += n;
                s->received += n;
            } else if (n == 0) s->flags |= BB_READ_EOF;
            else if (errno != EAGAIN && errno != EINTR) return stream_failure(s, mode, errno);
        }
        if (want_write && (p.revents & (POLLOUT | POLLHUP | POLLERR))) {
            ssize_t n = send(s->fd, b->data + r->accepted, b->length - r->accepted, MSG_NOSIGNAL);
            if (n > 0) {
                r->accepted += n;
                s->sent += n;
            } else if (n == 0) return stream_failure(s, mode, EPIPE);
            else if (errno != EAGAIN && errno != EINTR) return stream_failure(s, mode, errno);
        }
        if (r->accepted == b->length && (mode & 1) && !(s->flags & BB_WRITE_CLOSED))
            continue; // complete the requested half-close before returning
        if (now_ms() >= end) break;
    }
    return 0;
}

static void connection_io(void) {
    uint64_t id = b->offset & STREAM_MASK;
    unsigned arg = b->offset >> 48;
    struct guest_stream *s = NULL, *empty = NULL;
    if (!id) { errno = EINVAL; error_reply(); return; }
    for (unsigned i = 0; i < STREAM_COUNT; i++) {
        if (streams[i].id == id) s = &streams[i];
        if (!streams[i].id && !empty) empty = &streams[i];
    }
    if (b->op == STREAM_OPEN) {
        if (s || !empty || !arg) {
            errno = s ? EEXIST : !empty ? EMFILE : EINVAL;
            error_reply();
            return;
        }
        int fd = loopback_connect(arg, now_ms() + b->timeout_ms);
        if (fd < 0) {
            if (errno == ETIMEDOUT) { b->result.flags = 4; b->result.code = 124; }
            else error_reply();
            return;
        }
        s = empty;
        *s = (struct guest_stream){.id=id, .port=arg, .fd=fd};
    } else if (b->op == STREAM_CLOSE) {
        if (s) {
            close(s->fd);
            memset(s, 0, sizeof *s);
        }
        return;
    } else {
        if (!s || arg > 3) { errno = s ? EINVAL : ENOENT; error_reply(); return; }
        int rc = stream_pump(s, arg);
        if (rc) { errno = rc; error_reply(); }
    }
    b->result.flags |= BB_STREAM_OPEN | s->flags;
}
