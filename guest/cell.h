#pragma once
// A single long-lived unprivileged interpreter. The request travels over a
// separate in-guest Unix socket on fd 3. The completion report is independent
// of program stdout/stderr (including output from subprocesses).
static struct {
    int control, stream[2], event, script;
    uint32_t language;
} cell;

static void close_cell(void) {
    if (!cell.language) return;
    scope_stop(&cell_scope);
    close(cell.control);
    close(cell.stream[0]); close(cell.stream[1]);
    if (cell.event >= 0) close(cell.event);
    if (cell.script >= 0) close(cell.script);
    cell.language = 0;
}

static int start_cell(int *code) {
    int fds[3][2] = {{-1, -1}, {-1, -1}, {-1, -1}};
    int rc = 0;
    pid_t pid;
    if (socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, fds[2]) ||
        pipe2(fds[0], O_CLOEXEC) || pipe2(fds[1], O_CLOEXEC))
        rc = errno;
    for (int i = 0; i < 3 && !rc; i++)
        if (fcntl(fds[i][0], F_SETFL, O_NONBLOCK)) rc = errno;
    int script = -1;
    cell.script = -1;
    if (!rc && b->op == SHELL) {
        // The interpreter reopens this read-only descriptor on every
        // round. No named file, quoting or line-ending conversion.
        cell.script = memfd_create("script", MFD_CLOEXEC);
        if (cell.script < 0 || fchmod(cell.script, 0400)) rc = errno;
        if (!rc) {
            char path[40];
            snprintf(path, sizeof path, "/proc/self/fd/%d", cell.script);
            script = open(path, O_RDONLY | O_CLOEXEC);
            if (script < 0) rc = errno;
        }
    }
    if (!rc) rc = spawn_command(&pid, fds[0][1], fds[1][1], code, &cell_scope, fds[2][1], script, -1);
    if (script >= 0) close(script);
    if (rc && cell.script >= 0) close(cell.script);
    for (int i = 0; i < 3; i++) {
        if (fds[i][1] >= 0) close(fds[i][1]);
        if (rc && fds[i][0] >= 0) close(fds[i][0]);
    }
    if (rc) return rc;
    scope_started(&cell_scope, pid);
    cell.stream[0] = fds[0][0]; cell.stream[1] = fds[1][0];
    cell.control = fds[2][0];
    cell.event = syscall(SYS_pidfd_open, pid, 0);
    cell.language = b->op;
    return 0;
}

// A header and a short cell usually fit in one sendmsg. Do not block on a
// full send buffer while an interpreter is trying to write its own output.
static int cell_send(uint32_t *sent, int forked) {
    if (cell.language == SHELL) {
        const char *token = forked ? "f\n" : "\n";
        uint32_t size = forked ? 2 : 1;
        ssize_t n = send(cell.control, token + *sent, size - *sent, MSG_NOSIGNAL);
        if (n < 0 && (errno == EAGAIN || errno == EINTR)) return 0;
        if (n <= 0) return -1;
        *sent += n;
        if (*sent == size) *sent = b->length + 4;
        return 0;
    }
    uint32_t length = b->length | (forked ? 1u << 31 : 0);
    struct iovec vec[2];
    struct msghdr msg = {.msg_iov = vec};
    if (*sent < 4)
        vec[msg.msg_iovlen++] = (struct iovec){(uint8_t *)&length + *sent, 4 - *sent};
    uint32_t offset = *sent > 4 ? *sent - 4 : 0;
    if (offset < b->length)
        vec[msg.msg_iovlen++] = (struct iovec){b->data + offset, b->length - offset};
    ssize_t n = sendmsg(cell.control, &msg, MSG_NOSIGNAL);
    if (n < 0 && (errno == EAGAIN || errno == EINTR)) return 0;
    if (n <= 0) return -1;
    *sent += n;
    return 0;
}

static void cell_lost(void) {
    close_cell();
    b->result = (struct result){0};
    error_text(125, "interpreter exited between cells, state is gone and this cell was not evaluated");
}

static void run_cell(void) {
    if (b->op == CELL_CLOSE) { close_cell(); return; }
    int forked = (b->offset & 4) != 0;
    b->offset &= ~UINT64_C(4);
    if ((forked && b->op != PYTHON && b->op != SHELL) ||
        (b->op == SHELL && memchr(b->data, 0, b->length))) {
        if (cell.language) b->result.flags = BB_CELL_ACTIVE;
        errno = EINVAL;
        return error_reply();
    }
    int64_t end = now_ms() + b->timeout_ms;
    if (cell.language && cell_scope.exited) return cell_lost();
    if (cell.language && cell.language != b->op) {
        b->result.flags = BB_CELL_ACTIVE;
        errno = EBUSY;
        return error_reply();
    }
    if (!cell.language) {
        int code = 1;
        int rc = start_cell(&code);
        if (rc) {
            errno = rc;
            error_reply();
            b->result.code = code;
            return;
        }
    }
    int shell = cell.language == SHELL;
    if (shell && (ftruncate(cell.script, b->length) ||
        pwrite(cell.script, b->data, b->length, 0) != (ssize_t)b->length)) {
        int err = errno;
        close_cell();
        errno = err ? err : EIO;
        return error_reply();
    }
    // The shell can defer a signal trap until read returns. A successful
    // send, even followed by exit(0), doesn't mean it accepted the script.
    // '+' precedes evaluation. The normal return adds three status digits.
    uint32_t sent = 0, expected = shell ? 4 : 1, got = 0;
    uint8_t ack[4];
    uint8_t status = 0;
    int failed = 0, finished = 0;
    // A forked cell inherits the separate short-command scope. Once the
    // interpreter acknowledges, return it to its original scope and kill
    // any descendants left by the call, including detached writers.
    int shifted = forked;
    if (shifted && scope_move(&tools, cell_scope.pid)) {
        int err = errno;
        if (err == ESRCH) return cell_lost();
        close_cell();
        errno = err;
        return error_reply();
    }
    struct capture output = {0};
    struct pollfd fds[4] = {
        {cell.stream[0], POLLIN, 0}, {cell.stream[1], POLLIN, 0},
        {cell.control, POLLIN, 0}, {cell.event, POLLIN, 0}
    };
    for (;;) {
        int64_t left = end - now_ms();
        if (left <= 0) {
            b->result.flags |= 4;
            b->result.code = 124;
            if (shifted) finish_cell_children(end);
            close_cell();
            break;
        }
        if (finished || failed) {
            if (shifted) {
                if (!failed && scope_move(&cell_scope, cell_scope.pid)) failed = 1;
                if (finish_cell_children(end)) failed = 1;
                if (cell_scope.exited) failed = 1;
                shifted = 0;
            }
            // An earlier shell can die cleanly between calls. Its exit
            // status says nothing about a new script it never received.
            if (failed && (sent < b->length + 4 || (shell && (!got || ack[0] != '+'))))
                return cell_lost();
            // Snapshot both pipe lengths once. The interpreter flushed
            // before acknowledging. A background writer can refill the
            // pipes indefinitely and should not extend this request.
            int queued[2] = {0};
            for (int i = 0; i < 2; i++) {
                if (fds[i].fd >= 0 && ioctl(fds[i].fd, FIONREAD, &queued[i])) failed = 1;
            }
            int late = 0;
            for (int i = 0; i < 2 && !late; i++) {
                while (queued[i] > 0) {
                    if (now_ms() >= end) { late = 1; break; }
                    int n = capture_some(&output, i, fds[i].fd, (size_t)queued[i]);
                    if (n <= 0) { failed = 1; break; }
                    queued[i] -= n;
                }
            }
            if (late) continue;
            if (!failed) {
                b->result.code = status;
                b->result.flags |= BB_CELL_ACTIVE;
            } else {
                close_cell();
                int rc = exit_status(cell_scope.status);
                b->result.code = rc ? rc : shell && got == 1 ? 0 : 125;
            }
            break;
        }
        if (sent < b->length + 4 && cell_send(&sent, forked)) { failed = 1; continue; }
        fds[2].events = POLLIN | (sent < b->length + 4 ? POLLOUT : 0);
        if (cell.event < 0) {
            reap_zombies();
            if (cell_scope.exited) left = 0;
            else if (left > 5) left = 5;
        }
        int rc = poll(fds, 4, (int)left);
        if (rc < 0 && errno != EINTR) failed = 1;
        if (rc < 0 || (!rc && !cell_scope.exited)) continue;
        for (int i = 0; i < 2; i++)
            if (fds[i].revents && !capture_read(&output, i, fds[i].fd)) fds[i].fd = -1;
        // A pidfd may wake poll just after it checked the socket. Collect
        // any final bytes before using the exit code, including on exec.
        int exited = fds[3].revents || cell_scope.exited;
        if (fds[2].fd >= 0 && ((fds[2].revents & POLLIN) || exited)) {
            ssize_t n;
            do n = recv(cell.control, ack + got, expected - got, 0);
            while (n < 0 && errno == EINTR);
            if (sent != b->length + 4) failed = 1;
            else if (n < 0) failed = errno != EAGAIN;
            else if (!n) fds[2].fd = -1;
            else if ((got += n) == expected) {
                unsigned value = ack[0];
                if (shell) {
                    if (ack[0] != '+') failed = 1;
                    value = 0;
                    for (int i = 1; i < 4; i++) {
                        if (ack[i] < '0' || ack[i] > '9') failed = 1;
                        value = 10 * value + ack[i] - '0';
                    }
                    if (value > 255) failed = 1;
                }
                status = value;
                finished = 1;
            }
        }
        // A shell's exec builtin replaces the interpreter, closing the
        // control socket before the new program even writes its first byte.
        // Continue draining the pipes and waiting on the original PID.
        if (fds[2].revents & (POLLERR | POLLHUP | POLLNVAL)) {
            if (sent == b->length + 4 && (!got || (shell && got == 1))) fds[2].fd = -1;
            else failed = 1;
        }
        if (exited) failed = 1;
    }
    capture_finish(&output);
}
