#pragma once
#include <utmp.h>
// One controlling terminal per guest. Its master FD, pending output, child
// processes and exit status all live in guest RAM, including across restores.
static struct {
    pid_t pid;
    int master, slave, event, status, eof, exited;
} term = {.master = -1, .slave = -1, .event = -1};

static void terminal_close(void) {
    if (term.master >= 0) close(term.master);
    if (term.slave >= 0) close(term.slave);
    if (term.event >= 0) close(term.event);
    if (!term.exited && term.pid > 0) {
        kill_tools();
        reap_tools(term.pid);
    }
    term.master = term.slave = term.event = -1;
    term.pid = 0;
}

static int terminal_open(const struct winsize *size) {
    struct launch l;
    int rc = prepare(&l);
    if (rc) return rc;
    int dir = -1;
    if (*l.cwd) {
        dir = beneath(l.cwd, O_DIRECTORY | O_RDONLY);
        if (dir < 0) return errno;
    }
    // Keep an extra slave reference until the leader exits. A program
    // may redirect all three descriptors and later reopen /dev/tty.
    // Without this reference the master reports EIO during that gap.
    int master, slave;
    if (openpty(&master, &slave, NULL, NULL, size)) {
        rc = errno;
        if (dir >= 0) close(dir);
        return rc;
    }
    scope_command(1);
    pid_t pid = fork();
    if (!pid) {
        // Do not touch b here. The kernel omits the mailbox from this process.
        close(master);
        if (login_tty(slave)) _exit(126);
        capabilities(0, 0);
        if (dir >= 0 && fchdir(dir)) _exit(126);
        environ = l.env;
        execvp(l.exe, l.argv);
        _exit(errno == ENOENT ? 127 : 126);
    }
    rc = errno;
    scope_command(0);
    if (dir >= 0) close(dir);
    if (pid < 0) {
        close(master);
        close(slave);
        return rc;
    }
    term.pid = pid;
    term.master = master;
    term.slave = slave;
    term.exited = term.eof = term.status = 0;
    term.event = syscall(SYS_pidfd_open, pid, 0);
    if (fcntl(master, F_SETFL, O_NONBLOCK) || fcntl(master, F_SETFD, FD_CLOEXEC) ||
        fcntl(slave, F_SETFD, FD_CLOEXEC)) {
        rc = errno;
        terminal_close();
        return rc;
    }
    return 0;
}

static void terminal_io(void) {
    struct winsize size = {.ws_col = b->offset & 65535, .ws_row = (b->offset >> 16) & 65535};
    if (b->op == TERM_CLOSE) {
        terminal_close();
        return;
    }
    if (b->op == TERM_OPEN) {
        if (term.master >= 0) { errno = EBUSY; return error_reply(); }
        if (!size.ws_col) size.ws_col = 80;
        if (!size.ws_row) size.ws_row = 24;
        int rc = terminal_open(&size);
        if (rc) { errno = rc; return error_reply(); }
    } else if (term.master < 0) {
        errno = ENOTTY;
        return error_reply();
    } else if (size.ws_col && size.ws_row && ioctl(term.master, TIOCSWINSZ, &size)) {
        b->result.flags = BB_TTY_ACTIVE;
        return error_reply();
    }

    int64_t end = now_ms() + b->timeout_ms;
    struct result *r = &b->result;
    for (;;) {
        if (!term.exited && waitpid(term.pid, &term.status, WNOHANG) == term.pid) {
            term.exited = 1;
            // Do not strand daemonized grandchildren or let them keep a PTY open.
            kill_tools();
            reap_tools(term.pid);
            close(term.slave);
            term.slave = -1;
        }
        if (!term.eof && !term.exited && r->accepted < b->length) {
            ssize_t n = write(term.master, b->data + r->accepted, b->length - r->accepted);
            if (n > 0) r->accepted += n;
            else if (n < 0 && errno != EAGAIN && errno != EINTR && errno != EIO)
                goto failed;
        }
        if (!term.eof) {
            ssize_t n = read(term.master, b->out + r->out_len, b->limit - r->out_len);
            if (n > 0) {
                r->out_len += n;
                // Leave bytes in the PTY for the next poll. No data is thrown
                // away when a response reaches its requested byte limit.
                if (r->out_len == b->limit) break;
                continue;
            }
            if (!n || errno == EIO) term.eof = 1;
            else if (errno != EAGAIN && errno != EINTR) goto failed;
        }
        if (term.eof && term.exited) {
            r->code = WIFEXITED(term.status) ? WEXITSTATUS(term.status) : 128 + WTERMSIG(term.status);
            terminal_close();
            return;
        }
        int64_t left = remaining(end);
        if (left <= 0 || (r->out_len && r->accepted == b->length)) break;
        short events = POLLIN;
        if (r->accepted < b->length && !term.exited) events |= POLLOUT;
        struct pollfd fds[2] = {
            {term.eof ? -1 : term.master, events, 0},
            {term.exited ? -1 : term.event, POLLIN, 0},
        };
        if (fds[1].fd < 0 && left > 1) left = 1;
        if (poll_for(fds, 2, left) < 0 && errno != EINTR) goto failed;
    }
    r->flags = BB_TTY_ACTIVE;
    return;
failed: {
        int saved = errno;
        terminal_close();
        errno = saved;
        error_reply();
    }
}
