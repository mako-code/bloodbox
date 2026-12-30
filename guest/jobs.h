#pragma once
#include <stdatomic.h>

// The log reader runs in the guest without capabilities or the agent's fds.
// It always drains both pipes, even if the host never asks for output.
// Reserve an extra half ring so a concurrent copy can safely be retried.
#define LOG_LIMIT 65536u
#define RING_SIZE (2 * LOG_LIMIT)
struct log_ring {
    _Atomic uint64_t count;
    uint8_t bytes[RING_SIZE];
};
struct journal {
    struct log_ring streams[2];
    _Atomic int done;
};
struct job {
    struct journal *log;
    int event, reader_event;
    pid_t reader;
};
static struct job services[JOB_LIMIT];

static void log_reader(struct journal *log, int out, int err) {
    capabilities(0, 0);
    CHECK(prctl(PR_SET_DUMPABLE, 0));
    CHECK(dup2(out, 0));
    CHECK(dup2(err, 1));
    CHECK(syscall(SYS_close_range, 2u, ~0u, 0));
    struct pollfd fds[2] = {{0, POLLIN, 0}, {1, POLLIN, 0}};
    while (fds[0].fd >= 0 || fds[1].fd >= 0) {
        if (poll(fds, 2, -1) < 0) {
            if (errno == EINTR) continue;
            _exit(1);
        }
        for (int i = 0; i < 2; i++) {
            if (!fds[i].revents) continue;
            struct log_ring *stream = &log->streams[i];
            uint64_t total = atomic_load_explicit(&stream->count, memory_order_relaxed);
            uint32_t pos = total % RING_SIZE;
            size_t room = RING_SIZE - pos;
            ssize_t n = read(i, stream->bytes + pos, room < 8192 ? room : 8192);
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0) { fds[i].fd = -1; continue; }
            atomic_store_explicit(&stream->count, total + n, memory_order_release);
        }
    }
    atomic_store_explicit(&log->done, 1, memory_order_release);
    _exit(0);
}

static int copy_log(struct log_ring *stream, int i) {
    uint8_t *base = i ? b->err : b->out;
    for (unsigned attempt = 0; attempt < 8; attempt++) {
        uint64_t total = atomic_load_explicit(&stream->count, memory_order_acquire);
        uint32_t len = total < b->limit ? total : b->limit;
        if (len > LOG_LIMIT) len = LOG_LIMIT;
        uint32_t at = (total - len) % RING_SIZE;
        uint32_t n = len < RING_SIZE - at ? len : RING_SIZE - at;
        memcpy(base, stream->bytes + at, n);
        if (n < len) memcpy(base + n, stream->bytes, len - n);
        // Keep 8192 bytes of slack for a read() still in flight.
        atomic_thread_fence(memory_order_acq_rel);
        if (atomic_load_explicit(&stream->count, memory_order_acquire) - total >
            RING_SIZE - len - 8192) continue;
        if (i) {
            b->result.err_total = total;
            b->result.err_len = len;
        } else {
            b->result.out_total = total;
            b->result.out_len = len;
        }
        if (len < total) b->result.flags |= 1u << i;
        return 0;
    }
    return -1;
}

static void start_job(unsigned slot) {
    struct job *j = &services[slot];
    struct scope *s = &jobs[slot];
    if (j->log || s->piped) { errno = EBUSY; return error_reply(); }
    int out[2] = {-1,-1}, err[2] = {-1,-1};
    int code = 1, rc = 0;
    pid_t pid;
    struct journal *log = mmap(NULL, sizeof *log, PROT_READ | PROT_WRITE,
                               MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    if (log == MAP_FAILED) return error_reply();
    if (pipe2(out, O_CLOEXEC) || pipe2(err, O_CLOEXEC)) rc = errno;
    if (!rc) rc = spawn_command(&pid, out[1], err[1], &code, s, -1, -1, -1);
    if (out[1] >= 0) close(out[1]);
    if (err[1] >= 0) close(err[1]);
    if (!rc) {
        scope_started(s, pid);
        j->reader = fork();
        if (!j->reader) log_reader(log, out[0], err[0]);
        if (j->reader < 0) {
            rc = errno;
            scope_stop(s);
        }
    }
    if (out[0] >= 0) close(out[0]);
    if (err[0] >= 0) close(err[0]);
    if (rc) {
        munmap(log, sizeof *log);
        errno = rc;
        error_reply();
        b->result.code = code;
        return;
    }
    j->log = log;
    j->event = syscall(SYS_pidfd_open, pid, 0);
    j->reader_event = syscall(SYS_pidfd_open, j->reader, 0);
    b->result.flags = BB_JOB_ACTIVE;
}

static void end_job(struct job *j, struct scope *s) {
    // Reap the entire group and allow a bounded final drain. A peer can
    // retain a duplicate of a pipe, so never wait indefinitely for EOF.
    scope_stop(s);
    if (j->event >= 0) close(j->event);
    if (j->reader_event >= 0) {
        struct pollfd fd = {j->reader_event, POLLIN, 0};
        poll(&fd, 1, 150);
        close(j->reader_event);
    } else {
        for (int i = 0; i < 150 && !atomic_load(&j->log->done); i++) usleep(1000);
    }
    if (waitpid(j->reader, NULL, WNOHANG) == 0) {
        kill(j->reader, SIGKILL);
        waitpid(j->reader, NULL, 0);
    }
}

// Report all reserved slots, including completed ones whose logs are still
// retained. Probing a service must not kill its children or consume output.
static void list_jobs(void) {
    struct record {
        uint32_t slot, pid, state, code;
        uint64_t out, err;
    };
    _Static_assert(sizeof(struct record) == 32, "service list wire format");
    reap_zombies();
    for (unsigned i = 0; i < JOB_LIMIT; i++) {
        struct journal *log = services[i].log;
        if (!log) continue;
        struct scope *s = &jobs[i];
        int running = s->pid && !s->exited;
        struct record r = {
            i+1, running ? (uint32_t)s->pid : 0,
            running ? (s->paused ? 2 : 1) : 0, running ? 0 : (uint32_t)exit_status(s->status),
            atomic_load(&log->streams[0].count), atomic_load(&log->streams[1].count)
        };
        memcpy(b->out + b->result.out_len, &r, sizeof r);
        b->result.out_len += sizeof r;
    }
}

static void job_io(void) {
    if (!b->offset || b->offset > JOB_LIMIT) { errno = EINVAL; return error_reply(); }
    unsigned slot = b->offset - 1;
    if (b->op == JOB_START) return start_job(slot);
    struct job *j = &services[slot];
    struct scope *s = &jobs[slot];
    if (!j->log) { errno = ESRCH; return error_reply(); }
    int stop = b->op == JOB_STOP;
    if (b->op == JOB_PAUSE || b->op == JOB_RESUME) {
        reap_zombies();
        if (!s->pid || s->exited) { errno = ESRCH; return error_reply(); }
        b->result.flags = BB_JOB_ACTIVE;
        if (b->op == JOB_PAUSE) {
            if (scope_pause(s, PAUSED_JOB, now_ms() + b->timeout_ms)) {
                if (errno == ETIMEDOUT) b->result.flags |= 4;
                return error_reply();
            }
            b->result.flags |= BB_JOB_PAUSED;
        } else scope_resume(s);
        return;
    }
    if (s->pid && !s->exited && !stop && !s->paused) {
        int64_t end = now_ms() + b->timeout_ms;
        for (;;) {
            reap_zombies();
            int64_t left = end - now_ms();
            if (s->exited || left <= 0) break;
            struct pollfd fd = {j->event, POLLIN, 0};
            if (fd.fd < 0 && left > 5) left = 5;
            poll(&fd, 1, (int)left);
        }
    }
    if (s->pid && (s->exited || stop)) end_job(j, s);
    int running = s->pid != 0;
    int incomplete = !running && !atomic_load(&j->log->done);
    if (incomplete || copy_log(j->log->streams, 0) || copy_log(j->log->streams + 1, 1)) {
        b->result = (struct result){0};
        errno = incomplete ? EIO : EAGAIN;
        error_reply();
    } else if (!running) b->result.code = exit_status(s->status);
    if (running) b->result.flags |= BB_JOB_ACTIVE;
    if (running && s->paused) b->result.flags |= BB_JOB_PAUSED;
    if (stop) {
        munmap(j->log, sizeof *j->log);
        j->log = NULL;
    }
}
