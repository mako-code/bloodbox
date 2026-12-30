#pragma once
// Unlike service log tails, pipes use kernel backpressure. Every unread
// byte, all three counters and the pidfd stay in the guest across a fork.
// A stopped or exited process continues to own its slot until close.
struct piped_process {
    uint64_t id, bytes[3];
    int fd[3], event;
};
static struct piped_process processes[JOB_LIMIT];

static void process_drop(int *fd) {
    if (*fd >= 0) close(*fd);
    *fd = -1;
}

static void process_exit(unsigned slot) {
    struct piped_process *p = &processes[slot];
    scope_stop(&jobs[slot]);
    process_drop(&p->event);
    process_drop(&p->fd[0]);
}

static void process_reap(unsigned slot) {
    reap_zombies();
    if (jobs[slot].pid && jobs[slot].exited) process_exit(slot);
}

static uint32_t process_flags(unsigned slot) {
    struct piped_process *p = &processes[slot];
    struct scope *s = &jobs[slot];
    return (s->pid ? BB_PROC_ACTIVE : 0) | (s->paused ? BB_PROC_PAUSED : 0) |
        (p->fd[0] < 0 ? BB_PROC_INPUT_CLOSED : 0) | (p->fd[1] < 0 ? BB_PROC_STDOUT_EOF : 0) |
        (p->fd[2] < 0 ? BB_PROC_STDERR_EOF : 0);
}

static void process_reply(unsigned slot) {
    b->result.flags |= process_flags(slot) | BB_PROC_VALID;
    b->result.out_total = slot + 1;
    if (!jobs[slot].pid) b->result.code = exit_status(jobs[slot].status);
}

static void process_start(uint64_t id, unsigned requested) {
    if (requested > JOB_LIMIT) { errno = EINVAL; return error_reply(); }
    unsigned num = requested ? requested : JOB_LIMIT;
    while (num && (services[num-1].log || jobs[num-1].piped)) {
        if (requested) break;
        num--;
    }
    if (!num || services[num-1].log || jobs[num-1].piped) { errno = EBUSY; return error_reply(); }
    struct scope *s = &jobs[num-1];
    struct piped_process p = {.id = id, .fd = {-1,-1,-1}, .event = -1};
    int child[3] = {-1,-1,-1};
    int code = 1, rc = 0;
    for (unsigned i = 0; i < 3; i++) {
        int fds[2];
        if (pipe2(fds, O_CLOEXEC)) { rc = errno; break; }
        p.fd[i] = fds[i == 0];
        child[i] = fds[i != 0];
        // Nonblocking on the agent end only. Programs see normal pipes.
        if (fcntl(p.fd[i], F_SETFL, O_NONBLOCK)) { rc = errno; break; }
    }
    pid_t pid;
    if (!rc) rc = spawn_command(&pid, child[1], child[2], &code, s, -1, -1, child[0]);
    for (int i = 0; i < 3; i++) process_drop(&child[i]);
    if (!rc) {
        scope_started(s, pid);
        p.event = syscall(SYS_pidfd_open, pid, 0);
        if (p.event < 0) { rc = errno; scope_stop(s); }
    }
    if (rc) {
        for (int i = 0; i < 3; i++) process_drop(&p.fd[i]);
        errno = rc;
        error_reply();
        b->result.code = code;
        return;
    }
    processes[num-1] = p;
    s->piped = 1;
    process_reply(num-1);
}

static void process_write(struct piped_process *p) {
    uint32_t off = b->result.accepted;
    struct sigaction old, ignore = {.sa_handler = SIG_IGN};
    CHECK(sigaction(SIGPIPE, &ignore, &old));
    ssize_t n = write(p->fd[0], b->data + off, b->length - off);
    int err = errno;
    CHECK(sigaction(SIGPIPE, &old, NULL));
    if (n > 0) {
        b->result.accepted += n;
        p->bytes[0] += n;
    } else if (err != EINTR && err != EAGAIN) {
        process_drop(&p->fd[0]);
    }
}

enum { PROCESS_SHUTDOWN = 1, PROCESS_COMBINED = 2, PROCESS_PROBE = 4, PROCESS_LINE = 8 };

// Keep any following protocol bytes in the original guest pipe. No
// controller buffer or reader cursor needs to travel with a checkpoint.
// Only small headers use this path. Payloads still use a single read.
#define LINE_PREFIX 4096u
static ssize_t line_prefix(int fd, uint8_t *dst, size_t cap) {
    size_t n = 0;
    while (n < cap) {
        ssize_t got = read(fd, dst + n, 1);
        if (got <= 0) return n ? (ssize_t)n : got;
        if (dst[n++] == '\n') break;
    }
    return (ssize_t)n;
}

static void process_transfer(unsigned slot, unsigned mode) {
    struct piped_process *p = &processes[slot];
    struct result *r = &b->result;
    int64_t end = now_ms() + b->timeout_ms;
    for (;;) {
        if ((mode & PROCESS_SHUTDOWN) && r->accepted == b->length) process_drop(&p->fd[0]);
        int write_more = p->fd[0] >= 0 && r->accepted < b->length;
        if (r->out_len >= b->limit || r->err_len >= b->limit ||
            ((mode & PROCESS_LINE) && r->out_len &&
             (r->out_len >= LINE_PREFIX || b->out[r->out_len - 1] == '\n')) ||
            ((mode & PROCESS_COMBINED) && r->out_len + r->err_len >= b->limit) ||
            (r->flags & BB_PROC_PENDING)) break;
        if (p->event < 0 && p->fd[1] < 0 && p->fd[2] < 0) break;
        struct pollfd fds[] = {
            {p->fd[0], write_more ? POLLOUT : 0, 0},
            {p->fd[1], POLLIN, 0}, {p->fd[2], POLLIN, 0}, {p->event, POLLIN, 0}
        };
        // Once any output is ready, drain only immediately available
        // bytes. Do not penalize short interactive exchanges with a timer.
        int64_t left = end - now_ms();
        if (left < 0 || jobs[slot].paused || r->out_len || r->err_len ||
            (b->length > r->accepted && p->fd[0] < 0)) left = 0;
        int n = poll(fds, 4, (int)left);
        if (!n) break;
        if (n < 0 && errno == EINTR) continue;
        CHECK(n);
        if (fds[3].revents) process_reap(slot);
        if (fds[0].revents & (POLLERR | POLLHUP)) process_drop(&p->fd[0]);
        else if (write_more && p->fd[0] >= 0 && fds[0].revents) process_write(p);
        for (unsigned i = 1; i < 3; i++) {
            if (!fds[i].revents) continue;
            uint32_t *used = i == 1 ? &r->out_len : &r->err_len;
            uint8_t *base = i == 1 ? b->out : b->err;
            uint32_t cap = b->limit - ((mode & PROCESS_COMBINED) ? r->out_len + r->err_len : *used);
            if (!cap) continue;
            // A collector at its exact byte limit can still distinguish
            // EOF from overflow without consuming even one extra byte.
            if (mode & PROCESS_PROBE) {
                if (fds[i].revents & POLLIN) r->flags |= BB_PROC_PENDING;
                else process_drop(&p->fd[i]);
                continue;
            }
            int line = i == 1 && (mode & PROCESS_LINE);
            if (line && cap > LINE_PREFIX - *used) cap = LINE_PREFIX - *used;
            ssize_t got = line ? line_prefix(p->fd[i], base + *used, cap)
                               : read(p->fd[i], base + *used, cap);
            if (got < 0 && (errno == EAGAIN || errno == EINTR)) continue;
            CHECK(got);
            if (!got) process_drop(&p->fd[i]);
            else { *used += got; p->bytes[i] += got; }
        }
    }
    process_reap(slot);
    process_reply(slot);
}

static void process_request(void) {
    uint64_t id = b->offset & ((1ull << 48) - 1);
    unsigned mode = b->offset >> 48;
    if (!id) { errno = EINVAL; return error_reply(); }
    unsigned slot = 0;
    while (slot < JOB_LIMIT && processes[slot].id != id) slot++;
    if (b->op == PROCESS_START) {
        if (slot < JOB_LIMIT) { errno = EEXIST; return error_reply(); }
        return process_start(id, mode);
    }
    if (b->op == PROCESS_CLOSE) {
        if (slot < JOB_LIMIT) {
            process_exit(slot);
            process_drop(&processes[slot].fd[1]);
            process_drop(&processes[slot].fd[2]);
            processes[slot].id = 0;
            jobs[slot].piped = 0;
        }
        b->result.flags = BB_PROC_VALID;
        return;
    }
    if (slot == JOB_LIMIT) { errno = ESRCH; return error_reply(); }
    process_reap(slot);
    if (b->op == PROCESS_IO) return process_transfer(slot, mode);
    struct scope *s = &jobs[slot];
    if (s->pid) {
        if (mode == 1) {
            if (scope_pause(s, PAUSED_JOB, now_ms() + b->timeout_ms)) {
                if (errno == ETIMEDOUT) b->result.flags |= 4;
                return error_reply();
            }
        } else if (mode == 2) scope_resume(s);
        else if (mode == 3) process_exit(slot);
        else if (mode == 4 || mode == 5) {
            int sig = mode == 4 ? SIGINT : SIGTERM;
            if (syscall(SYS_pidfd_send_signal, processes[slot].event, sig, NULL, 0) && errno != ESRCH)
                return error_reply();
            process_reap(slot);
        } else { errno = EINVAL; return error_reply(); }
    }
    process_reply(slot);
}

static void list_processes(void) {
    struct record {
        uint64_t id, in, out, err;
        uint32_t slot, pid, flags, code;
    };
    _Static_assert(sizeof(struct record) == 48, "process record wire format");
    for (unsigned i = 0; i < JOB_LIMIT; i++) {
        struct piped_process *p = &processes[i];
        if (!p->id) continue;
        process_reap(i);
        struct scope *s = &jobs[i];
        struct record r = {p->id, p->bytes[0], p->bytes[1], p->bytes[2], i + 1,
                           s->pid, process_flags(i), s->pid ? 0 : exit_status(s->status)};
        memcpy(b->out + b->result.out_len, &r, sizeof r);
        b->result.out_len += sizeof r;
    }
}
