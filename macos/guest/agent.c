/* bloodbox guest agent: PID 1 of the microVM. Freestanding, no libc.
 *
 * Boot: mount /dev/vda as root, create /workspace, open the virtio-console port, serve.
 * Commands run as uid/gid 1000 with no capabilities and no_new_privs.
 * At most eight live processes and jobs, one interpreter for cells, one terminal and 16 connections outlast the request that started them, each with its descendants in a cgroup of its own.
 * With "bb.docker" a Docker engine runs next to all this as guest root, in a cgroup of its own, and commands may use its socket. The user of such
 * a VM can therefore become root in it, but nowhere else.
 * With "bb.build" on the kernel command line it stays in the initramfs and runs commands as root;
 * that mode is only used to populate disk images from verified root filesystem archives. */
#include <stddef.h>
#include <stdint.h>
#include "../src/proto.h"

typedef long ssize;
#define UID 1000
#define NOINLINE __attribute__((noinline))

/* ---- syscalls ---- */
static inline long sc6(long n, long a, long b, long c, long d, long e, long f)
{
    register long x8 __asm__("x8") = n, x0 __asm__("x0") = a, x1 __asm__("x1") = b, x2 __asm__("x2") = c,
                  x3 __asm__("x3") = d, x4 __asm__("x4") = e, x5 __asm__("x5") = f;
    __asm__ volatile("svc 0" : "+r"(x0) : "r"(x8), "r"(x1), "r"(x2), "r"(x3), "r"(x4), "r"(x5) : "memory", "cc");
    return x0;
}
#define S(n, a, b, c, d, e, f, ...) sc6(n, (long)(a), (long)(b), (long)(c), (long)(d), (long)(e), (long)(f))
#define sys(...) S(__VA_ARGS__, 0, 0, 0, 0, 0, 0, 0)
enum {
    N_dup3 = 24, N_mkdirat = 34, N_umount2 = 39, N_mount = 40, N_fallocate = 47, N_fchdir = 50, N_chroot = 51,
    N_fchmod = 52, N_fchownat = 54, N_openat = 56, N_close = 57, N_pipe2 = 59, N_getdents = 61, N_lseek = 62,
    N_read = 63, N_write = 64, N_pread = 67, N_ppoll = 73, N_fstat = 80, N_sync = 81, N_ftruncate = 46,
    N_exit = 93, N_clock_gettime = 113, N_clock_settime = 112, N_kill = 129, N_sigaction = 134,
    N_reboot = 142, N_setgid = 144, N_setuid = 146, N_setfsuid = 151, N_setfsgid = 152, N_setsid = 157,
    N_setgroups = 159, N_uname = 160, N_sethostname = 161, N_prctl = 167, N_sysinfo = 179, N_chdir = 49,
    N_munmap = 215, N_clone = 220, N_execve = 221, N_mmap = 222, N_wait4 = 260, N_prlimit = 261,
    N_openat2 = 437, N_ioctl = 29, N_flistxattr = 13, N_unlinkat = 35, N_linkat = 37, N_renameat2 = 276, N_readlinkat = 78, N_set_tid = 96, N_unshare = 97,
    N_fcntl = 25, N_writev = 66, N_socketpair = 199, N_memfd_create = 279, N_pwrite = 68,
};
#define AT_FDCWD (-100)
enum { O_WRONLY = 1, O_RDWR = 2, O_CREAT = 0100, O_NONBLOCK = 04000, O_CLOEXEC = 02000000, O_DIRECTORY = 040000,
       O_PATH = 010000000, O_APPEND = 02000, O_TMPFILE = 020000000 | 040000 };
enum { EINTR = 4, EAGAIN = 11, ENOENT = 2, EEXIST = 17, EISDIR = 21, EINVAL = 22, EFBIG = 27, ENOMEM = 12, ENOSYS = 38,
       EPROTO = 71, EACCES = 13, EBUSY = 16, EPERM = 1, EOPNOTSUPP = 95 };

void *memcpy(void *restrict d, const void *restrict s, size_t n)
{
    char *a = d; const char *b = s;
    while (n >= 8) { __builtin_memcpy(a, b, 8); a += 8; b += 8; n -= 8; }
    while (n--) *a++ = *b++;
    return d;
}
void *memset(void *d, int c, size_t n)
{
    volatile char *a = d;
    while (n--) *a++ = (char)c;
    return d;
}
static int eq(const char *a, const char *b, size_t n)
{
    while (n--) if (*a++ != *b++) return 0;
    return 1;
}
static size_t slen(const char *s) { size_t n = 0; while (s[n]) n++; return n; }
static const char *find(const char *h, size_t hn, const char *n, size_t nn)
{
    for (; hn >= nn; h++, hn--) if (*h == *n && eq(h, n, nn)) return h;
    return 0;
}

static void *map(size_t n)
{
    long p = sys(N_mmap, 0, n, 3, 0x22, -1, 0);
    return p < 0 && p > -4096 ? 0 : (void *)p;
}
static void unmap(void *p, size_t n) { if (p) sys(N_munmap, p, n); }
static void say(const char *s) { long fd = sys(N_openat, AT_FDCWD, "/dev/kmsg", O_WRONLY | O_CLOEXEC); if (fd >= 0) { sys(N_write, fd, s, slen(s)); sys(N_close, fd); } }
static __attribute__((noreturn)) void die(const char *why)
{
    say(why);
    sys(N_reboot, 0xfee1dead, 672274793, 0x4321fedc /* power off */, 0);
    for (;;) sys(N_exit, 1);
}
struct ts { long s, ns; };
static long now_ms(void) { struct ts t; sys(N_clock_gettime, 1, &t); return t.s * 1000 + t.ns / 1000000; }

/* ---- channel ---- */
static int chan = -1;
static void get(void *p, size_t n)
{
    char *b = p;
    while (n) {
        long r = sys(N_read, chan, b, n);
        if (r == -EINTR) continue;
        if (r <= 0) die("bloodbox: channel closed");
        b += r; n -= (size_t)r;
    }
}
static void put(const void *p, size_t n)
{
    const char *b = p;
    while (n) {
        long r = sys(N_write, chan, b, n);
        if (r == -EINTR) continue;
        if (r <= 0) die("bloodbox: channel write failed");
        b += r; n -= (size_t)r;
    }
}
static uint32_t seq;
static void reply(int code, uint32_t flags, const void *o, size_t ol, const void *e, size_t el, uint64_t value)
{
    /* Small replies go out in one write: one virtqueue kick, one VM exit. */
    static char buf[4096];
    struct bb_rsp r = {BB_MAGIC, seq, code, flags, (uint32_t)ol, (uint32_t)el, value};
    if (sizeof r + ol + el <= sizeof buf) {
        memcpy(buf, &r, sizeof r);
        memcpy(buf + sizeof r, o, ol);
        memcpy(buf + sizeof r + ol, e, el);
        put(buf, sizeof r + ol + el);
    } else {
        put(&r, sizeof r); put(o, ol); put(e, el);
    }
}

static char *num(char *w, uint64_t v)
{
    char t[24]; int n = 0;
    do t[n++] = (char)('0' + v % 10); while (v /= 10);
    while (n) *w++ = t[--n];
    return w;
}
static char *str(char *w, const char *s) { while (*s) *w++ = *s++; return w; }

/* ---- exec ---- */
static int build_mode;
static int workfd = -1;
struct pfd { int fd; short ev, rev; };

struct how { uint64_t flags, mode, resolve; };
static long patience; /* unless 0, when to give up on a file that a live process has leased. The kernel would wait 45 s */
static long open_at(const char *path, uint64_t flags, uint64_t mode)
{
    struct how h = {flags | O_CLOEXEC, mode, 0x08 /* BENEATH */ | 0x02 /* NO_MAGICLINKS */};
    long r;
    do r = sys(N_openat2, workfd, path, &h, sizeof h); while (r == -EINTR || (r == -EAGAIN && (!patience || now_ms() < patience)));
    return r;
}

struct job { const char **argv, **env, *path; int in, out, err, cwd, control, script, tty, root; volatile int *failed; }; /* control, script: 0, or what becomes fd 3 and 4. tty: in is a terminal to be controlled by. failed: set when no program was started. root: with all rights in the guest, for the engine only */

static __attribute__((noreturn)) void fail_child(const char *what, const char *name, long e)
{
    char m[256], *w = str(m, "bloodbox: ");
    size_t n = slen(name);
    w = str(w, what);
    if (n > 128) n = 128;
    memcpy(w, name, n); w += n;
    if (e == -ENOENT) w = str(w, ": not found");
    else { w = str(w, ": errno "); w = num(w, (uint64_t)-e); }
    *w++ = '\n';
    sys(N_write, 2, m, w - m);
    for (;;) sys(N_exit, e == -ENOENT ? 127 : 126);
}

static __attribute__((noreturn)) void child(const struct job *j)
{
    static const unsigned long none[2] = {0, 0}, nofile[2] = {65536, 65536}, empty = 0;
    long bad = 0;
    if (j->in) bad |= sys(N_dup3, j->in, 0, 0) < 0; /* dup3 rejects equal descriptors */
    bad |= sys(N_dup3, j->out, 1, 0) < 0;
    bad |= sys(N_dup3, j->err, 2, 0) < 0;
    sys(N_setsid);
    if (j->tty) bad |= sys(N_ioctl, 0, 0x540e /* TIOCSCTTY */, 0) < 0;
    sys(135 /* rt_sigprocmask */, 2 /* SETMASK */, &empty, 0, 8);
    sys(N_prlimit, 0, 4 /* CORE */, none, 0);
    sys(N_prlimit, 0, 7 /* NOFILE */, nofile, 0);
    bad |= sys(N_fchdir, j->cwd) < 0;
    unsigned keep = 3;
    if (j->control) { /* first out of the way, since either may be 3 or 4 now */
        long c = sys(N_fcntl, j->control, 0 /* DUPFD */, 100), s = j->script ? sys(N_fcntl, j->script, 0, 100) : 0;
        bad |= c < 0 || s < 0 || sys(N_dup3, c, 3, 0) < 0 || (j->script && sys(N_dup3, s, 4, 0) < 0);
        keep = j->script ? 5 : 4;
    }
    /* Everything is close-on-exec already; this makes "only 0, 1 and 2" independent of that. */
    bad |= sys(436 /* close_range */, keep, ~0u, 0) < 0;
    if (!build_mode && !j->root) {
        for (long c = 0; c < 64; c++) if (sys(N_prctl, 24 /* CAPBSET_DROP */, c, 0, 0, 0) < 0) break;
        bad |= sys(N_setgroups, 0, 0) < 0;
        bad |= sys(N_setgid, UID) < 0;
        bad |= sys(N_setuid, UID) < 0; /* also clears permitted/effective capabilities */
        bad |= sys(N_prctl, 38 /* NO_NEW_PRIVS */, 1, 0, 0, 0) < 0;
    }
    if (bad && j->failed) *j->failed = 1;
    if (bad) fail_child("sandbox setup failed", "", -EINVAL);

    const char *name = j->argv[0];
    size_t n = slen(name);
    long e = -ENOENT;
    if (find(name, n, "/", 1)) e = sys(N_execve, name, j->argv, j->env);
    else if (n && n < 256) {
        char f[4096 + 256];
        for (const char *d = j->path;; d++) {
            size_t k = 0;
            while (d[k] && d[k] != ':') k++;
            if (k < 4096) {
                memcpy(f, d, k);
                f[k] = '/';
                memcpy(f + k + (k > 0), name, n + 1); /* an empty element means the current directory */
                long x = sys(N_execve, f, j->argv, j->env);
                if (x != -ENOENT && x != -20 /* ENOTDIR */) e = x;
                if (x != -ENOENT && x != -20 && x != -13 /* EACCES */) break;
            }
            d += k;
            if (!*d) break;
        }
    }
    if (j->failed) *j->failed = 1; /* our memory is the agent's until exit */
    fail_child("", name, e);
}

/* Start child(j) like vfork: it borrows our memory, on a stack of its own, and we continue once it has executed a program or
 * exited. Copying the address space first, only to throw it away, would take longer than many commands run. Descriptors,
 * credentials, limits and signal state are its own from the start; it writes to nothing but its stack and job.failed. */
long spawn(long flags, void *stack, int *pidfd, const struct job *j, void (*fn)(const struct job *));
__asm__(".globl spawn\nspawn:\n hint #34\n stp x3, x4, [x1, #-16]!\n mov x3, xzr\n mov x4, xzr\n mov x8, #220\n svc 0\n cbz x0, 1f\n ret\n"
        "1: ldp x0, x1, [sp], #16\n mov x29, xzr\n mov x30, xzr\n blr x1\n brk #1\n");
/* The same with clone3, which can start the child inside a cgroup. */
struct clone_args { uint64_t flags, pidfd, child_tid, parent_tid, exit_signal, stack, stack_size, tls, set_tid, set_tid_size, cgroup; };
long spawn_in(const struct clone_args *, size_t, const struct job *, void (*fn)(const struct job *));
__asm__(".globl spawn_in\nspawn_in:\n hint #34\n mov x8, #435\n svc 0\n cbz x0, 1f\n ret\n"
        "1: mov x0, x2\n mov x29, xzr\n mov x30, xzr\n blr x3\n brk #1\n");
static char child_stack[16384] __attribute__((aligned(16)));
enum { SPAWN = 0x100 /* CLONE_VM */ | 0x4000 /* CLONE_VFORK */, PIDFD = 0x1000 /* CLONE_PIDFD */, INTO_CGROUP = 1 };

/* Keeps the first head bytes and the last limit - head of what is written to fd, and counts everything. */
struct stream { int fd; char *buf; size_t limit, head; uint64_t total; };

static void feed(struct stream *s, const char *d, size_t n)
{
    size_t ring = s->limit - s->head;
    if (s->total < s->head) {
        size_t k = s->head - s->total < n ? s->head - (size_t)s->total : n;
        memcpy(s->buf + s->total, d, k);
        s->total += k; d += k; n -= k;
    }
    if (!ring) { s->total += n; return; }
    if (n > ring) { s->total += n - ring; d += n - ring; n = ring; }
    while (n) {
        size_t at = (size_t)((s->total - s->head) % ring), k = ring - at < n ? ring - at : n;
        memcpy(s->buf + s->head + at, d, k);
        s->total += k; d += k; n -= k;
    }
}
static void reverse(char *a, char *z) { while (a < z) { char c = *a; *a++ = *--z; *z = c; } }
/* Puts the kept end into order. Returns the number of bytes kept. */
static size_t settle(struct stream *s)
{
    size_t ring = s->limit - s->head;
    if (s->total <= s->limit) return (size_t)s->total;
    if (ring) {
        char *a = s->buf + s->head, *m = a + (s->total - s->head) % ring;
        reverse(a, m); reverse(m, a + ring); reverse(a, a + ring);
    }
    return s->limit;
}
/* Returns 0 at EOF, 2 when the pipe is empty, 1 when there may be more. */
static int pump(struct stream *s)
{
    static char sink[65536];
    for (int i = 0; i < 16; i++) {
        size_t room = s->total < s->head ? s->head - (size_t)s->total : 0;
        long r = room ? sys(N_read, s->fd, s->buf + s->total, room) : sys(N_read, s->fd, sink, sizeof sink);
        if (r == -EINTR) continue;
        if (r == -EAGAIN) return 2;
        if (r <= 0) return 0;
        if (room) s->total += (size_t)r; else feed(s, sink, (size_t)r);
    }
    return 1;
}

/* Kill and reap every process in the VM except this one. As PID 1 we inherit all orphans, so
 * daemonized, setsid and double-forked descendants cannot hide, and ECHILD proves none is left.
 * Returns the wait status of main. A process that survives SIGKILL for this long means the guest is
 * broken: power off rather than report a command as finished while part of it still runs. */
#define KILL_MS 5000
static int kill_all(long main)
{
    static const unsigned long chld = 1ul << (17 - 1);
    long deadline = now_ms() + KILL_MS;
    int status = 0;
    for (;;) {
        int st;
        long r;
        sys(N_kill, -1, 9);
        while ((r = sys(N_wait4, -1, &st, 1 /* WNOHANG */, 0)) > 0) if (r == main) status = st;
        if (r == -10 /* ECHILD */) return status;
        long left = deadline - now_ms();
        if (left <= 0) die("bloodbox: unkillable process");
        struct ts t = {left / 1000, left % 1000 * 1000000};
        sys(137 /* rt_sigtimedwait */, &chld, 0, &t, 8); /* SIGCHLD is blocked, hence never lost */
    }
}

/* ---- live processes: which tree is which ----
 * Without live processes everything but us belongs to the last command, and kill_all is exact. With them each tree is in a cgroup: "cmd" for
 * ordinary commands, "1" to "8" for the slots, "9" for the interpreter of cells, "10" for the terminal, "11" for the Docker engine, which puts each container into one below "docker". The hierarchy is mounted, but at no path, and its files belong to root: no
 * process can leave its group. The kernel kills, freezes and counts a group as a whole, so that no fork can slip through. */
enum { CELL = BB_SLOTS + 1, TERM, ENGINE, NGROUPS };
struct group { int dir, kill, freeze, events, procs; };
struct live {
    uint64_t id; /* 0: free. JOB: a job, which has a log instead of the pipes */
    struct log *log;
    int pid, in, out, err; /* pid: 0 once reaped. The pipes: -1 once closed */
    uint32_t code, paused, told; /* told: the flags in the latest reply */
    uint64_t nin, nout, nerr;
};
#define JOB (~0ull) /* no id that a client may use */
static struct group groups[NGROUPS]; /* 0: ordinary commands */
static struct live slots[1 + BB_SLOTS];   /* 1 to 8 */
static struct { int pid, control, out, err, script; uint32_t lang, status; } cell; /* lang 0: none. pid: 0 once reaped, with its wait status */
static struct { int on, over, pid, master, slave; uint32_t status; } term; /* over: the command and all it had started are gone, but not all of its output. pid: 0 once reaped */
static struct { int on, pid; } engine; /* on: this is the Docker profile. pid: 0 before the start and once it has ended */
static int nlive /* with the interpreter, the terminal and the engine */, cgroups = -1, sigchld = -1, spare[2] = {-1, -1}, can_live, can_pty, can_loop;
static void shut(int *fd) { if (*fd >= 0) sys(N_close, *fd); *fd = -1; }

static int group_open(int i)
{
    struct group *g = &groups[i];
    char name[8] = "cmd";
    if (g->dir) return 0;
    if (i) *num(name, (uint64_t)i) = 0;
    sys(N_mkdirat, cgroups, name, 0700);
    long d = sys(N_openat, cgroups, name, O_DIRECTORY | O_CLOEXEC);
    if (d < 0) return (int)d;
    g->kill = (int)sys(N_openat, d, "cgroup.kill", O_WRONLY | O_CLOEXEC);
    g->freeze = (int)sys(N_openat, d, "cgroup.freeze", O_WRONLY | O_CLOEXEC);
    g->events = (int)sys(N_openat, d, "cgroup.events", O_CLOEXEC);
    g->procs = (int)sys(N_openat, d, "cgroup.procs", O_WRONLY | O_CLOEXEC);
    if (g->kill < 0 || g->freeze < 0 || g->events < 0 || g->procs < 0) { sys(N_close, d); shut(&g->procs); shut(&g->kill); shut(&g->freeze); shut(&g->events); return -EOPNOTSUPP; }
    g->dir = (int)d;
    return 0;
}
/* On the first start of a live process, or of the engine. */
static int groups_open(void)
{
    static const unsigned long chld = 1ul << (17 - 1);
    if (!can_live) return -EOPNOTSUPP;
    if (cgroups < 0) {
        long fs = sys(430 /* fsopen */, "cgroup2", 1 /* CLOEXEC */);
        if (fs < 0) return (int)fs;
        long r = sys(431 /* fsconfig */, fs, 6 /* CMD_CREATE */, 0, 0, 0);
        if (r >= 0) r = sys(432 /* fsmount */, fs, 1 /* CLOEXEC */, 2 | 4 | 8 /* NOSUID, NODEV, NOEXEC */);
        sys(N_close, fs);
        if (r < 0) return (int)r;
        cgroups = (int)r;
    }
    if (sigchld < 0 && (sigchld = (int)sys(74 /* signalfd4 */, -1, &chld, 8, O_NONBLOCK | O_CLOEXEC)) < 0) return sigchld;
    if (spare[0] < 0) { long r = sys(N_pipe2, spare, O_NONBLOCK | O_CLOEXEC); if (r < 0) return (int)r; }
    return group_open(0);
}
static int group_is(int i, const char *what)
{
    char b[64];
    long n = sys(N_pread, groups[i].events, b, sizeof b, 0);
    if (n <= 0) die("bloodbox: cgroup state");
    return find(b, (size_t)n, what, slen(what)) != 0;
}
static void group_set(int fd, const char *v) { if (sys(N_write, fd, v, 1) != 1) die("bloodbox: cgroup control"); }

/* Collect whatever has exited. Returns 1 when main is among it, with its wait status. */
static int reap(long main, int *status)
{
    int st, found = 0;
    long r;
    while ((r = sys(N_wait4, -1, &st, 1 /* WNOHANG */, 0)) > 0) {
        if (r == main) { *status = st; found = 1; }
        if (r == cell.pid) { cell.pid = 0; cell.status = (uint32_t)st; }
        if (r == engine.pid) engine.pid = 0;
        if (r == term.pid) { term.pid = 0; term.status = (uint32_t)st; }
        for (int i = 1; i <= BB_SLOTS; i++) {
            struct live *l = &slots[i];
            if (l->pid != r) continue;
            l->pid = 0;
            l->code = (st & 0x7f) ? 128 + (uint32_t)(st & 0x7f) : (uint32_t)(st >> 8) & 0xff;
            shut(&l->in);
            if (l->paused) { l->paused = 0; group_set(groups[i].freeze, "0"); } /* somebody killed it; its descendants go on */
        }
    }
    return found;
}
static void reap_signalled(void)
{
    static char info[8 * 128];
    while (sys(N_read, sigchld, info, sizeof info) > 0) {}
    reap(-1, 0);
}
/* kill_all for one group: returns when it is empty and main, unless that is 0, has been reaped. A process leaves its group after closing its
 * files and before its parent is told, and all orphans are ours, so a SIGCHLD follows the last one. */
static int kill_group(int i, long main)
{
    static const unsigned long chld = 1ul << (17 - 1);
    long deadline = now_ms() + KILL_MS;
    int status = 0, found = !main;
    for (;;) {
        found |= reap(main, &status);
        int busy = group_is(i, "populated 1");
        if (!busy && found) return status;
        if (busy) group_set(groups[i].kill, "1");
        if (now_ms() >= deadline) die("bloodbox: unkillable process");
        struct ts t = {0, 20000000}; /* a debugger in another group may delay the signal */
        sys(137 /* rt_sigtimedwait */, &chld, 0, &t, 8);
    }
}
/* Start j in a group, or with -1 in ours. */
static long start(const struct job *j, int group, int *pidfd)
{
    if (group < 0) return spawn(17 /* SIGCHLD */ | SPAWN | PIDFD, child_stack + sizeof child_stack, pidfd, j, child);
    struct clone_args a = {.flags = SPAWN | (pidfd ? PIDFD : 0) | (uint64_t)INTO_CGROUP << 33, .pidfd = (uint64_t)pidfd, .exit_signal = 17,
        .stack = (uint64_t)child_stack, .stack_size = sizeof child_stack, .cgroup = (uint64_t)groups[group].dir};
    return spawn_in(&a, sizeof a, j, child);
}

/* ---- the Docker engine ----
 * Started once, by the first request, which has just set the clock. It counts as a live process that is never closed, so that ending a command
 * always means its own group and never the engine or a container. The program is the image's; what it says goes to a file of its own. */
#define ENGINE_PATH "/usr/local/libexec/bloodbox-engine"
#define ENGINE_LOG "/run/engine.log"
static int engine_answers(void)
{
    static const struct { unsigned short family; char path[22]; } to = {1 /* UNIX */, "/run/docker.sock"};
    static const char ask[] = "GET /_ping HTTP/1.0\r\n\r\n";
    char b[256];
    long s = sys(198 /* socket */, 1, 1 | O_CLOEXEC, 0), n = 0;
    struct ts most = {2, 0};
    if (s < 0) return 0;
    sys(208 /* setsockopt */, s, 1 /* SOCKET */, 20 /* RCVTIMEO */, &most, sizeof most);
    if (sys(203 /* connect */, s, &to, sizeof to) >= 0 && sys(N_write, s, ask, sizeof ask - 1) == sizeof ask - 1) n = sys(N_read, s, b, sizeof b);
    sys(N_close, s);
    return n > 12 && eq(b + 8, " 200", 4);
}
static int engine_start(void)
{
    static const char *const argv[] = {ENGINE_PATH, 0}, *const env[] = {"PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME=/root", "LANG=C.UTF-8", 0};
    struct job j = {.argv = (const char **)argv, .env = (const char **)env, .path = "", .root = 1};
    long err = groups_open(), deadline = now_ms() + 45000;
    if (err >= 0) err = group_open(ENGINE);
    if (err < 0) return (int)err;
    if ((err = j.cwd = (int)sys(N_openat, AT_FDCWD, "/", O_PATH | O_DIRECTORY | O_CLOEXEC)) < 0) return (int)err;
    j.out = j.err = (int)sys(N_openat, AT_FDCWD, "/dev/kmsg", O_WRONLY | O_CLOEXEC); /* until the program opens its log: seen with --console */
    if (j.out < 0) { sys(N_close, j.cwd); return j.out; }
    nlive++;
    err = start(&j, ENGINE, 0);
    sys(N_close, j.cwd);
    sys(N_close, j.out);
    if (err < 0) return (int)err;
    engine.pid = (int)err;
    while (!engine_answers()) {
        struct ts nap = {0, 5000000};
        reap_signalled();
        if (!engine.pid) return -EPROTO;
        if (now_ms() >= deadline) return -110 /* ETIMEDOUT */;
        sys(101 /* nanosleep */, &nap, 0);
    }
    return 0;
}
/* An orderly end, for a disk that is kept: the engine stops its containers and closes its files. */
static void engine_stop(void)
{
    long deadline = now_ms() + 20000;
    if (engine.pid) sys(N_kill, engine.pid, 15);
    while (engine.pid && now_ms() < deadline) {
        struct ts nap = {0, 5000000};
        reap_signalled();
        sys(101 /* nanosleep */, &nap, 0);
    }
}

static const char *next(const char **p) { const char *s = *p; *p += slen(s) + 1; return s; }

/* Arguments, environment and an open cwd from the strings of a request. To be undone with unprepare, also after an error. */
static long prepare(const struct bb_exec *x, const char *s, struct job *j, size_t *pcap)
{
    static const char *const base[] = {"PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME=/workspace", "USER=bloodbox", "LOGNAME=bloodbox", "SHELL=/bin/sh", "LANG=C.UTF-8", "TMPDIR=/tmp",
        "DOCKER_CONFIG=/tmp/.docker"}; /* the last one only with an engine: its client would write to /workspace, and so into what it builds from */
    enum { NBASE = sizeof base / sizeof *base };
    static const char *few[64];
    const char **ptrs = few;
    size_t count = 0;

    *j = (struct job){.path = "", .cwd = -1};
    *pcap = 0;
    if (!x->argc || x->argc > BB_MAX_ARGS || x->envc > BB_MAX_ENV || !x->strs_len) return -EPROTO;
    for (size_t i = 0; i < x->strs_len; i++) count += !s[i];
    if (count != 1ul + x->argc + x->envc || s[x->strs_len - 1]) return -EPROTO;

    count += NBASE + 3; /* two ends, and room for add_term */
    if (count > sizeof few / sizeof *few) {
        size_t n = (count * sizeof *ptrs + 4095) & ~4095ul;
        if (!(ptrs = map(n))) return -ENOMEM;
        *pcap = n;
    }
    j->argv = ptrs; j->env = ptrs + x->argc + 1;
    const char *dir = next(&s);
    for (uint32_t i = 0; i < x->argc; i++) ptrs[i] = next(&s);
    ptrs[x->argc] = 0;
    size_t ne = 0;
    for (; ne < NBASE - !engine.on; ne++) j->env[ne] = base[ne];
    for (uint32_t i = 0; i < x->envc; i++) { /* additive: replaces a variable of the same name, else appends */
        const char *v = next(&s);
        size_t k = 0;
        while (v[k] && v[k] != '=') k++;
        if (!k || !v[k]) return -EPROTO;
        size_t at = 0;
        while (at < ne && !(slen(j->env[at]) > k && eq(j->env[at], v, k + 1))) at++;
        j->env[at] = v;
        if (at == ne) ne++;
    }
    j->env[ne] = 0;
    for (size_t i = 0; i < ne; i++) if (slen(j->env[i]) >= 5 && eq(j->env[i], "PATH=", 5)) j->path = j->env[i] + 5;

    /* Resolved beneath /workspace and checked for search permission as the unprivileged user. */
    sys(N_setfsgid, UID); sys(N_setfsuid, UID);
    long err = j->cwd = build_mode ? (int)sys(N_openat, AT_FDCWD, "/", O_PATH | O_DIRECTORY | O_CLOEXEC) : (int)open_at(*dir ? dir : ".", O_PATH | O_DIRECTORY, 0);
    if (err >= 0) err = sys(439 /* faccessat2 */, j->cwd, "", 1 /* X_OK */, 0x1000 | 0x200 /* EMPTY_PATH, EACCESS */);
    sys(N_setfsuid, 0); sys(N_setfsgid, 0);
    return err < 0 ? err : 0;
}
static void unprepare(struct job *j, size_t pcap) { shut(&j->cwd); if (pcap) unmap(j->argv, pcap); }
static void nonblock(int fd) { sys(25 /* fcntl */, fd, 4 /* SETFL */, O_NONBLOCK); }

/* Pipes that belong to the user, so that a command can open its own /dev/stdout and /dev/stderr. */
static long open_pipe(int p[2])
{
    if (!build_mode) { sys(N_setfsgid, UID); sys(N_setfsuid, UID); }
    long r = sys(N_pipe2, p, O_CLOEXEC);
    if (!build_mode) { sys(N_setfsuid, 0); sys(N_setfsgid, 0); }
    return r;
}

/* Run one command to its end, including everything it started. s: x->strs_len bytes of strings. Returns the exit status, or
 * -errno when it could not be started. */
static long run(const struct bb_exec *x, const char *s, const char *input, size_t in_len, long deadline, struct stream *so, struct stream *se, int *timed_out)
{
    int in[2] = {-1, -1}, po[2] = {-1, -1}, pe[2] = {-1, -1}, pidfd = -1;
    struct job j;
    size_t pcap;
    long err = prepare(x, s, &j, &pcap);

    *timed_out = 0;
    if (err < 0) goto done;
    if ((err = open_pipe(po)) < 0 || (err = open_pipe(pe)) < 0) goto done;
    if (in_len && (err = open_pipe(in)) < 0) goto done;
    j.in = in_len ? in[0] : 0; /* our own fd 0 is /dev/null */
    j.out = po[1]; j.err = pe[1];

    long pid = start(&j, nlive ? 0 : -1, &pidfd);
    if ((err = pid) < 0) goto done;
    shut(&po[1]); shut(&pe[1]);
    if (in_len) { shut(&in[0]); nonblock(in[1]); }
    /* Separate descriptions for each pipe end: the child keeps ordinary blocking I/O. */
    nonblock(po[0]); nonblock(pe[0]);

    so->fd = po[0]; se->fd = pe[0];
    int o_open = 1, e_open = 1, exited = 0;
    while (!exited) {
        long left = deadline - now_ms();
        if (left <= 0) { *timed_out = 1; break; }
        struct pfd p[4] = {{pidfd, 1, 0}, {o_open ? po[0] : -1, 1, 0}, {e_open ? pe[0] : -1, 1, 0}, {in[1], 4 /* POLLOUT */, 0}};
        struct ts t = {left / 1000, left % 1000 * 1000000};
        if (sys(N_ppoll, p, 4, &t, 0, 0) <= 0) continue;
        if (p[3].rev) {
            long r = sys(N_write, in[1], input, in_len);
            if (r > 0) { input += r; in_len -= (size_t)r; }
            /* done, or the command closed its stdin (EPIPE), which is its own business */
            if (!in_len || (r < 0 && r != -EINTR && r != -EAGAIN)) shut(&in[1]);
        }
        if (p[1].rev) o_open = pump(so);
        if (p[2].rev) e_open = pump(se);
        if (p[0].rev) exited = 1;
    }
    int st = nlive ? kill_group(0, pid) : kill_all(pid);
    /* Every process of the command is dead, so whatever it wrote is already in the pipes. Stop at "empty" as well as at EOF: a write end
     * parked in an unreachable socket message would hold off EOF. And stop after all that a pipe can hold, 1 MiB: a
     * live process may have been handed the write end. */
    for (int i = 0; i < 3 && o_open && pump(so) == 1; i++) {}
    for (int i = 0; i < 3 && e_open && pump(se) == 1; i++) {}
    err = *timed_out ? 124 : (st & 0x7f) ? 128 + (st & 0x7f) : (st >> 8) & 0xff;
done:
    shut(&in[0]); shut(&in[1]); shut(&po[0]); shut(&po[1]); shut(&pe[0]); shut(&pe[1]); shut(&pidfd);
    unprepare(&j, pcap);
    return err;
}
/* data holds len bytes plus a terminating NUL. */
static uint64_t now_us(void) { struct ts t; sys(N_clock_gettime, 1, &t); return (uint64_t)t.s * 1000000 + (uint64_t)t.ns / 1000; }
static size_t head_of(size_t limit, size_t capture) { return capture == BB_HEAD ? limit : capture == BB_TAIL ? 0 : limit / 2; }
static struct bb_row finish(long code, int late, struct stream *so, struct stream *se, uint64_t t0)
{
    struct bb_row w = {(uint32_t)code, (late ? BB_TIMED_OUT : 0) | (so->total > so->limit ? BB_OUT_TRUNC : 0) | (se->total > se->limit ? BB_ERR_TRUNC : 0),
        (uint32_t)settle(so), (uint32_t)settle(se), so->total, se->total, t0 ? now_us() - t0 : 0};
    return w;
}
/* ---- cells ----
 * One interpreter that keeps its state between requests. The programs below run in the guest as the same user as every command, and take cells from fd 3,
 * a socket that only they and the agent hold. The end of a cell is reported there, so nothing that a cell prints can be taken for it. The agent
 * trusts no byte of it: whatever is not the one expected answer ends the interpreter. */
static const char SHELL_CELLS[] = "\0/bin/sh\0-c\0"
    /* The source is a file in memory, which the user can only read. Sourcing it keeps the state of the shell, and with "command" so does a syntax error. */
    "while IFS= read -r _bb_next <&3; do\n"
    "    command printf + >&3 || exit 125\n" /* A trap that ends the shell may have waited for this read: without the sign nothing has been evaluated. */
    "    if [ \"$_bb_next\" = f ]; then\n"
    "        ( command . /proc/self/fd/4 ) 3>&-\n"
    "    else\n"
    "        command . /proc/self/fd/4 3>&-\n"
    "    fi\n"
    "    command printf '%03d' \"$?\" >&3 || exit 125\n"
    "done";
/* traceback is imported when it is needed: the official images have no compiled modules, and that one takes ten times as long as all the rest. */
static const char PYTHON_CELLS[] = "\0python3\0-B\0-u\0-c\0"
    "import os, sys\n"
    "os.set_inheritable(3, False)\n"
    "scope = sys.modules['__main__'] = type(sys)('__main__')\n"
    "def receive(size):\n"
    "    body = bytearray()\n"
    "    while len(body) < size:\n"
    "        part = os.read(3, size - len(body))\n"
    "        if not part: raise EOFError\n"
    "        body.extend(part)\n"
    "    return bytes(body)\n"
    "def report(exc):\n"
    "    try:\n"
    "        import traceback\n"
    "        traceback.print_exception(type(exc), exc, exc.__traceback__.tb_next)\n"
    "    except Exception:\n"
    "        sys.__excepthook__(type(exc), exc, exc.__traceback__)\n"
    "def evaluate(source):\n"
    "    code = 0\n"
    "    try:\n"
    "        exec(compile(source, '<cell %d>' % index, 'exec'), scope.__dict__)\n"
    "    except SystemExit as exc:\n"
    "        code = 0 if exc.code is None else exc.code\n"
    "        if not isinstance(code, int):\n"
    "            print(code, file=sys.stderr)\n"
    "            code = 1\n"
    "    except BaseException as exc:\n"
    "        report(exc)\n"
    "        code = 1\n"
    "    sys.stdout.flush()\n"
    "    sys.stderr.flush()\n"
    "    return code & 255\n"
    "def disposable(source):\n"
    "    try:\n"
    "        if len(os.listdir('/proc/self/task')) != 1:\n"
    "            os.write(2, b'forked cells require a single-threaded Python interpreter\\n')\n"
    "            return 125\n"
    "        pid = os.fork()\n"
    "    except OSError as exc:\n"
    "        print(exc, file=sys.stderr)\n"
    "        return 125\n"
    "    if not pid:\n"
    "        code = 125\n"
    "        try:\n"
    "            os.close(3)\n"
    "            code = evaluate(source)\n"
    "        finally:\n"
    "            os._exit(code)\n"
    "    try:\n"
    "        status = os.waitpid(pid, 0)[1]\n"
    "    except ChildProcessError:\n"
    "        return 125\n"
    "    if os.WIFSIGNALED(status):\n"
    "        return 128 + os.WTERMSIG(status)\n"
    "    return os.WEXITSTATUS(status)\n"
    "index = 0\n"
    "while True:\n"
    "    size = int.from_bytes(receive(4), 'little')\n"
    "    source = receive(size & 0x7fffffff).decode('utf-8')\n"
    "    index += 1\n"
    "    code = disposable(source) if size >> 31 else evaluate(source)\n"
    "    os.write(3, bytes([code & 255]))\n";
static const char NODE_CELLS[] = "\0node\0-e\0"
    "(async function () {\n"
    "    const fs = require('node:fs'), vm = require('node:vm')\n"
    "    globalThis.require = require\n"
    "    function receive(size) {\n"
    "        const buf = Buffer.allocUnsafe(size)\n"
    "        for (let at = 0; at < size;) {\n"
    "            const count = fs.readSync(3, buf, at, size - at, null)\n"
    "            if (!count) process.exit(0)\n"
    "            at += count\n"
    "        }\n"
    "        return buf\n"
    "    }\n"
    "    const flush = s => new Promise(resolve => s.write('', resolve))\n"
    "    for (let index = 1; ; index++) {\n"
    "        const text = receive(receive(4).readUInt32LE(0)).toString('utf8')\n"
    "        let code = 0\n"
    "        try {\n"
    "            await vm.runInThisContext(text, {filename: '<cell ' + index + '>'})\n"
    "        } catch (e) {\n"
    "            console.error(e)\n"
    "            code = 1\n"
    "        }\n"
    "        await Promise.all([flush(process.stdout), flush(process.stderr)])\n"
    "        fs.writeSync(3, Buffer.from([code]))\n"
    "    }\n"
    "})().catch(err => { console.error(err); process.exit(125) })\n";

static void tell(struct stream *s, const char *a, const char *b, const char *c)
{
    feed(s, "bloodbox: ", 10); feed(s, a, slen(a)); feed(s, b, slen(b)); feed(s, c, slen(c)); feed(s, "\n", 1);
}
static int exit_code(uint32_t st) { return (st & 0x7f) ? 128 + (int)(st & 0x7f) : (int)(st >> 8) & 0xff; }
/* Kill the interpreter and all that its cells have started, keep what they had written, and return its exit status. */
static int cell_end(struct stream *so, struct stream *se)
{
    if (!cell.lang) return 0;
    kill_group(0, 0); /* during a forked cell the interpreter is here */
    kill_group(CELL, cell.pid);
    if (so) {
        so->fd = cell.out; se->fd = cell.err;
        for (int i = 0; i < 4 && pump(so) == 1; i++) {}
        for (int i = 0; i < 4 && pump(se) == 1; i++) {}
    }
    shut(&cell.control); shut(&cell.out); shut(&cell.err); shut(&cell.script);
    cell.lang = 0;
    if (!--nlive) kill_all(0); /* see live_close */
    return exit_code(cell.status);
}
/* Returns 0, -errno, or the exit status when the program could not be executed. */
static long cell_start(uint32_t lang, struct stream *se)
{
    static const struct { const char *s; uint32_t len, argc; } program[] = {{SHELL_CELLS, sizeof SHELL_CELLS, 3}, {PYTHON_CELLS, sizeof PYTHON_CELLS, 5}, {NODE_CELLS, sizeof NODE_CELLS, 3}};
    int c[2] = {-1, -1}, po[2] = {-1, -1}, pe[2] = {-1, -1}, script = -1, source = -1;
    volatile int failed = 0;
    struct bb_exec x = {program[lang - 1].argc, 0, program[lang - 1].len, 0};
    struct job j;
    size_t pcap;
    long err = groups_open();
    if (err < 0 || (err = group_open(CELL)) < 0) return err;
    if ((err = prepare(&x, program[lang - 1].s, &j, &pcap)) < 0) goto out;
    if ((err = open_pipe(po)) < 0 || (err = open_pipe(pe)) < 0 || (err = sys(N_socketpair, 1 /* UNIX */, 1 /* STREAM */ | O_CLOEXEC, 0, c)) < 0) goto out;
    if (lang == BB_SHELL) {
        char path[40], *w = str(path, "/proc/self/fd/");
        if ((err = script = (int)sys(N_memfd_create, "cell", 1 /* CLOEXEC */)) < 0 || (err = sys(N_fchmod, script, 0444)) < 0) goto out;
        *num(w, (uint64_t)script) = 0;
        if ((err = source = (int)sys(N_openat, AT_FDCWD, path, O_CLOEXEC)) < 0) goto out;
        j.script = source;
    }
    j.out = po[1]; j.err = pe[1]; j.control = c[1]; j.failed = &failed;
    nonblock(po[0]); nonblock(pe[0]); nonblock(c[0]);
    long pid = start(&j, CELL, 0);
    if ((err = pid) < 0) goto out;
    if (failed) {
        err = exit_code((uint32_t)kill_group(CELL, pid));
        if (!nlive) kill_all(0);
        if (!err) err = 126;
        se->fd = pe[0]; pump(se);
        goto out;
    }
    cell.pid = (int)pid; cell.control = c[0]; cell.out = po[0]; cell.err = pe[0]; cell.script = script; cell.lang = lang; cell.status = 0;
    c[0] = po[0] = pe[0] = script = -1;
    nlive++;
    err = 0;
out:
    shut(&c[0]); shut(&c[1]); shut(&po[0]); shut(&po[1]); shut(&pe[0]); shut(&pe[1]); shut(&script); shut(&source);
    unprepare(&j, pcap);
    return err == -EBUSY ? -EAGAIN : err; /* -EBUSY has a meaning of its own */
}
static int cell_move(int group)
{
    char b[16];
    size_t n = (size_t)(num(b, (uint64_t)cell.pid) - b);
    return cell.pid && sys(N_write, groups[group].procs, b, n) == (long)n;
}
/* What is in a pipe at this moment. A job that an earlier cell left in the background may go on writing for ever. */
static void pump_now(struct stream *s)
{
    static char part[16384];
    int left = 0;
    sys(N_ioctl, s->fd, 0x541b /* FIONREAD */, &left);
    while (left > 0) {
        long r = sys(N_read, s->fd, part, (size_t)left < sizeof part ? (size_t)left : sizeof part);
        if (r == -EINTR) continue;
        if (r <= 0) return;
        feed(s, part, (size_t)r);
        left -= (int)r;
    }
}
static long cell_lost(const char *was, struct stream *se) /* say so once, instead of going on with an empty state as if nothing had happened */
{
    tell(se, "the ", was, " interpreter has ended since its last cell, and its state is gone. This cell was not evaluated");
    return 125;
}
/* Evaluate one cell, starting its interpreter when there is none. Returns its status or -errno: nothing has been evaluated then. */
static long run_cell(uint32_t lang, int forked, const char *src, size_t len, long deadline, struct stream *so, struct stream *se, int *late)
{
    long r;
    *late = 0;
    if (nlive) reap_signalled();
    if (cell.lang && !cell.pid) { const char *was = bb_language(cell.lang); cell_end(so, se); return cell_lost(was, se); }
    if (cell.lang && cell.lang != lang) return -EBUSY;
    if (!cell.lang && (r = cell_start(lang, se))) return r;

    const char *broken = 0;
    int shell = lang == BB_SHELL, o_open = 1, e_open = 1, c_open = 1, shifted = 0, unread = 0; /* unread: it ended without having taken the cell, because it was dying already */
    uint32_t word = (uint32_t)len | (forked ? 1u << 31 : 0);
    const char *head = shell ? forked ? "f\n" : "\n" : (const char *)&word;
    size_t hn = shell ? forked ? 2 : 1 : sizeof word, sent = 0, total = hn + (shell ? 0 : len), want = shell ? 4 : 1, got = 0;
    char ack[5];
    r = sys(N_read, cell.control, ack, sizeof ack);
    if (!r) { cell_end(so, se); return cell_lost(bb_language(lang), se); } /* it is ending, and its exit has not been seen yet */
    if (r != -EAGAIN) broken = r > 0 ? "sent something nobody asked for" : "closed its control channel";
    if (shell && !broken) {
        r = sys(N_ftruncate, cell.script, 0);
        for (size_t at = 0; r >= 0 && at < len; at += (size_t)r) if ((r = sys(N_pwrite, cell.script, src + at, len - at, at)) == 0) r = -EINVAL;
        if (r < 0) { cell_end(so, se); return r; }
    }
    /* What a forked cell starts goes into the group of ordinary commands, and ends with it. The interpreter has to be there while it forks. */
    if (forked && !broken) { shifted = 1; if (!cell_move(0)) broken = "could not be moved"; }
    so->fd = cell.out; se->fd = cell.err;
    while (!broken && got < want) {
        long left = deadline - now_ms();
        if (left <= 0) { *late = 1; break; }
        struct pfd p[4] = {{o_open ? cell.out : -1, 1, 0}, {e_open ? cell.err : -1, 1, 0}, {c_open ? cell.control : -1, (short)(1 | (sent < total ? 4 : 0)), 0}, {sigchld, 1, 0}};
        struct ts t = {left / 1000, left % 1000 * 1000000};
        if (sent < total) { /* a new cell, or the rest of a long one while its output is read */
            struct { const char *p; size_t n; } v[2] = {{head + sent, sent < hn ? hn - sent : 0}, {src + (sent > hn ? sent - hn : 0), total - (sent > hn ? sent : hn)}};
            r = v[0].n ? sys(N_writev, cell.control, v, 2) : sys(N_write, cell.control, v[1].p, v[1].n);
            if (r > 0) { sent += (size_t)r; continue; }
            if (r != -EAGAIN && r != -EINTR) { p[2].fd = -1; c_open = 0; sent = total; unread = 1; } /* it has gone: its exit follows */
        }
        if (sys(N_ppoll, p, 4, &t, 0, 0) <= 0) continue;
        if (p[0].rev) o_open = pump(so);
        if (p[1].rev) e_open = pump(se);
        if (p[2].rev & ~4) {
            r = sys(N_read, cell.control, ack + got, sizeof ack - got);
            if (r == 0 || r == -104 /* ECONNRESET: closed with unread data */) { c_open = 0; unread = r != 0; } /* like the exec of a shell: the cell goes on until the process ends */
            else if (r > 0) { got += (size_t)r; if (sent < total || got > want) broken = "broke the protocol"; }
            else if (r != -EINTR && r != -EAGAIN) broken = "broke the protocol";
        }
        if (p[3].rev) reap_signalled();
        if (!cell.pid && got < want) { /* what it said last may still be there */
            r = c_open ? sys(N_read, cell.control, ack + got, sizeof ack - got) : 0;
            if (r == -104) unread = 1; else if (r > 0) got += (size_t)r;
            break;
        }
    }
    int code = 0;
    if (!*late && !broken && got == want) {
        if (shell) for (int i = 1; i < 4; i++) { if (ack[0] != '+' || ack[i] < '0' || ack[i] > '9') broken = "broke the protocol"; code = code * 10 + ack[i] - '0'; }
        else code = (unsigned char)ack[0];
        if (code > 255) broken = "broke the protocol";
        if (!broken && shifted) { if (cell_move(CELL)) kill_group(0, 0); else reap_signalled(); }
        if (!broken && (cell.pid || !shifted)) {
            pump_now(so); pump_now(se);
            if (!cell.pid) cell_end(so, se); /* it ended right after its answer */
            return code;
        }
    }
    code = cell_end(so, se);
    if (*late) return 124;
    if ((unread || (shell && !got)) && !broken) return cell_lost(bb_language(lang), se);
    if (broken) { feed(se, "bloodbox: the ", 14); feed(se, bb_language(lang), slen(bb_language(lang))); feed(se, " interpreter ", 13); feed(se, broken, slen(broken)); feed(se, "\n", 1); return 125; }
    if (!code && !shell) { tell(se, "the ", bb_language(lang), " interpreter ended before the cell did"); return 125; }
    return code;
}

static void do_exec(const char *data, size_t len, long timeout, size_t limit, uint64_t how)
{
    long deadline = now_ms() + timeout, r;
    uint64_t t0 = how ? now_us() : 0;
    size_t extra = how ? sizeof(struct bb_row) : 0;
    const struct bb_exec *x = (const void *)data;
    int late;
    if (len < sizeof *x || x->strs_len > len - sizeof *x || (how && !(how & BB_CAPTURE)) || how >> 1 > BB_HEAD_TAIL) { reply(-EPROTO, 0, 0, 0, 0, 0, 0); return; }
    if (limit > BB_MAX_PAYLOAD / 2) limit = BB_MAX_PAYLOAD / 2;
    size_t cap = (extra + limit * 2 + 4095) & ~4095ul, head = head_of(limit, how >> 1);
    char *buf = cap ? map(cap) : 0;
    if (cap && !buf) { reply(-ENOMEM, 0, 0, 0, 0, 0, 0); return; }
    struct stream so = {-1, buf + extra, limit, head, 0}, se = {-1, buf + extra + limit, limit, head, 0};
    const char *s = data + sizeof *x;
    r = run(x, s, s + x->strs_len, len - sizeof *x - x->strs_len, deadline, &so, &se, &late);
    if (r < 0) reply((int)r, 0, 0, 0, 0, 0, 0);
    else {
        struct bb_row w = finish(r, late, &so, &se, t0);
        if (extra) memcpy(buf, &w, sizeof w);
        reply((int)r, w.flags, buf, extra + w.out_len, se.buf, w.err_len, 0);
    }
    unmap(buf, cap);
}
static long write_file(char *path, const char *data, size_t n, int append);
static long read_part(const char *path, uint64_t off, size_t limit, char *to, uint64_t *rest);
/* A file operation in the place of a command, with the rights of the user, or a cell. */
static long other_step(const struct bb_exec *x, char *path, const char *in, long deadline, struct stream *so, struct stream *se, int *late)
{
    long r = -EPROTO;
    uint64_t off;
    if (!x->strs_len || slen(path) != x->strs_len - 1) return r;
    if (x->envc == BB_CELL_CLOSE) { cell_end(0, 0); return 0; }
    if ((x->envc & 0xff) == BB_CELL) {
        uint32_t lang = x->envc >> 8 & 0xff;
        if (!lang || lang > BB_JAVASCRIPT || x->envc >> 17) return r;
        r = run_cell(lang, x->envc >> 16 & 1, in, x->in_len, deadline, so, se, late);
        if (r == -EBUSY) tell(se, "a ", bb_language(cell.lang), " interpreter is running, end it with cell_close first");
        else if (r < 0) { char m[24]; *num(m, (uint64_t)-r) = 0; tell(se, "cannot start the interpreter: errno ", m, ""); }
        return r == -EBUSY ? 1 : r < 0 ? 126 : r;
    }
    so->head = so->limit; se->head = se->limit; /* capture is for commands */
    patience = deadline;
    sys(N_setfsgid, UID); sys(N_setfsuid, UID);
    if (x->envc == BB_WRITE) r = write_file(path, in, x->in_len, 0);
    else if (x->envc == BB_READ && x->in_len == sizeof off) { memcpy(&off, in, sizeof off); r = read_part(path, off, so->limit, so->buf, &so->total); }
    sys(N_setfsuid, 0); sys(N_setfsgid, 0);
    patience = 0;
    if (r >= 0 || r == -EPROTO) return r < 0 ? r : 0;
    const char *part[] = {"bloodbox: ", path, ": ", r == -EAGAIN ? "in use by a live process" : bb_error((int)-r), "\n"};
    for (int i = 0; i < 5; i++) feed(se, part[i], slen(part[i]));
    return r == -EAGAIN && now_ms() >= deadline ? (*late = 1, 124) : 1;
}
static void do_cell(const char *src, size_t len, long timeout, size_t limit, uint64_t how)
{
    long deadline = now_ms() + timeout, r;
    uint64_t t0 = now_us();
    uint32_t lang = how >> 4 & 15;
    int late;
    if (!(how & BB_CAPTURE) || (how >> 1 & 7) > BB_HEAD_TAIL || !lang || lang > BB_JAVASCRIPT || how >> 9 || len > BB_MAX_SOURCE || limit > BB_MAX_PAYLOAD / 2) { reply(-EPROTO, 0, 0, 0, 0, 0, 0); return; }
    size_t extra = sizeof(struct bb_row), cap = (extra + limit * 2 + 4095) & ~4095ul, head = head_of(limit, how >> 1 & 7);
    char *buf = map(cap);
    if (!buf) { reply(-ENOMEM, 0, 0, 0, 0, 0, 0); return; }
    struct stream so = {-1, buf + extra, limit, head, 0}, se = {-1, buf + extra + limit, limit, head, 0};
    r = run_cell(lang, how >> 8 & 1, src, len, deadline, &so, &se, &late);
    if (r < 0) reply((int)r, 0, 0, 0, 0, 0, cell.lang);
    else {
        struct bb_row w = finish(r, late, &so, &se, t0);
        if (cell.lang) w.flags |= BB_RESIDENT;
        memcpy(buf, &w, sizeof w);
        reply((int)r, w.flags, buf, extra + w.out_len, se.buf, w.err_len, 0);
    }
    unmap(buf, cap);
}
/* The steps of a group in order, each exactly like a command of its own: a new process, and nothing left of it before the
 * next one starts. They share one deadline. Whatever goes wrong in a step is the result of that step. files: a step may also be a file operation or a cell. */
static void do_exec_many(char *data, size_t len, long timeout, size_t limit, uint64_t how, int files)
{
    size_t steps = how >> 8, capture = how >> 1 & 3, no = 0, ne = 0, done = 0;
    long deadline = now_ms() + timeout;
    uint32_t code = 0, flags = 0;
    if (!steps || steps > BB_MAX_STEPS || !limit || capture > BB_HEAD_TAIL || steps * (sizeof(struct bb_row) + limit) > BB_GROUP_MAX) { reply(-EPROTO, 0, 0, 0, 0, 0, 0); return; }
    char *out = map(2 * BB_GROUP_MAX), *errs = out + BB_GROUP_MAX;
    if (!out) { reply(-ENOMEM, 0, 0, 0, 0, 0, 0); return; }
    for (; done < steps; done++) {
        struct bb_exec x;
        struct bb_row row;
        int late = 0;
        if (deadline <= now_ms()) { flags = BB_TIMED_OUT; break; }
        if (len < sizeof x) goto proto;
        memcpy(&x, data, sizeof x);
        data += sizeof x; len -= sizeof x;
        if (x.strs_len > len || x.in_len > len - x.strs_len) goto proto;
        size_t head = head_of(limit, capture);
        struct stream so = {-1, out + no + sizeof row, limit, head, 0}, se = {-1, errs + ne, limit, head, 0};
        uint64_t t0 = now_us();
        long r = files && !x.argc ? other_step(&x, data, data + x.strs_len, deadline, &so, &se, &late) : run(&x, data, data + x.strs_len, x.in_len, deadline, &so, &se, &late);
        if (r == -EPROTO) goto proto;
        if (r < 0) { /* most often a cwd that is not there */
            char m[64], *w = str(m, r == -ENOENT ? "bloodbox: no such cwd" : "bloodbox: cannot start command: errno ");
            if (r != -ENOENT) w = num(w, (uint64_t)-r);
            *w++ = '\n';
            feed(&se, m, (size_t)(w - m));
            r = 126;
        }
        data += x.strs_len + x.in_len; len -= x.strs_len + x.in_len;
        row = finish(r, late, &so, &se, t0);
        if (files && !x.argc && (x.envc & 0xff) == BB_CELL && cell.lang) row.flags |= BB_RESIDENT;
        memcpy(out + no, &row, sizeof row);
        no += sizeof row + row.out_len; ne += row.err_len;
        if (!code) code = row.code;
        if (late) { flags = BB_TIMED_OUT; done++; break; }
        if (r && (how & BB_STOP)) { done++; break; }
    }
    reply(flags ? 124 : (int)code, flags, out, no, errs, ne, done);
    unmap(out, 2 * BB_GROUP_MAX);
    return;
proto:
    reply(-EPROTO, 0, 0, 0, 0, 0, 0);
    unmap(out, 2 * BB_GROUP_MAX);
}

/* ---- live processes: requests ----
 * What a process has written and nobody has read stays in its pipes, and it waits when they are full. Nothing is held here or on the host, so
 * a checkpoint contains all of it. Only the root counts as "the process"; its descendants share the pipes and may keep them open for longer. */
static int live_find(uint64_t id) { for (int i = 1; i <= BB_SLOTS; i++) if (id && slots[i].id == id) return i; return 0; }
/* Notice closed pipe ends without reading anything. */
static void live_look(struct live *l)
{
    struct pfd p[3] = {{l->in, 0, 0}, {l->out, 1, 0}, {l->err, 1, 0}};
    static const struct ts now = {0, 0};
    if (sys(N_ppoll, p, 3, &now, 0, 0) <= 0) return;
    if (p[0].rev) shut(&l->in); /* POLLERR: nobody has it open for reading */
    if (p[1].rev && !(p[1].rev & 1)) shut(&l->out);
    if (p[2].rev && !(p[2].rev & 1)) shut(&l->err);
}
static struct bb_proc live_state(int i)
{
    struct live *l = &slots[i];
    return (struct bb_proc){l->id, (uint32_t)i, (uint32_t)l->pid, (l->pid ? BB_RUNNING : 0) | (l->paused ? BB_PAUSED : 0) | (l->in < 0 ? BB_IN_CLOSED : 0) |
        (l->out < 0 ? BB_OUT_EOF : 0) | (l->err < 0 ? BB_ERR_EOF : 0), l->code, l->nin, l->nout, l->nerr};
}
static void live_reply(int i)
{
    live_look(&slots[i]);
    struct bb_proc p = live_state(i);
    slots[i].told = p.flags;
    reply(0, 0, &p, sizeof p, 0, 0, 0);
}
static void live_end(int i) /* of all that belongs to it. The slot stays taken */
{
    struct live *l = &slots[i];
    kill_group(i, l->pid); /* reaps the root and so clears l->pid */
    if (l->paused) { l->paused = 0; group_set(groups[i].freeze, "0"); }
}
static void log_end(struct log *g);
static void log_free(struct log *g);
static void live_close(int i)
{
    struct live *l = &slots[i];
    live_end(i);
    if (l->log) { log_end(l->log); log_free(l->log); }
    shut(&l->in); shut(&l->out); shut(&l->err);
    memset(l, 0, sizeof *l);
    if (!--nlive) kill_all(0); /* an empty group may still have a dead process to collect, and from now on nobody would */
}
static void do_proc_start(const char *data, size_t len, uint64_t id, uint64_t slot)
{
    const struct bb_exec *x = (const void *)data;
    int in[2] = {-1, -1}, po[2] = {-1, -1}, pe[2] = {-1, -1}, i = (int)slot;
    volatile int failed = 0;
    if (len < sizeof *x || x->strs_len != len - sizeof *x || !id || id > BB_MAX_ID || slot > BB_SLOTS) { reply(-EPROTO, 0, 0, 0, 0, 0, 0); return; }
    long err = groups_open();
    if (err < 0) { reply((int)err, 0, 0, 0, 0, 0, 0); return; }
    if (live_find(id)) { reply(-EEXIST, 0, 0, 0, 0, 0, 0); return; }
    if (!i) for (i = BB_SLOTS; i && slots[i].id; i--) {}
    if (!i || slots[i].id) { reply(i ? -EBUSY : -EAGAIN, 0, 0, 0, 0, 0, 0); return; }
    if ((err = group_open(i)) < 0) { reply((int)err, 0, 0, 0, 0, 0, 0); return; }
    struct job j;
    size_t pcap;
    if ((err = prepare(x, data + sizeof *x, &j, &pcap)) < 0) goto out;
    if ((err = open_pipe(in)) < 0 || (err = open_pipe(po)) < 0 || (err = open_pipe(pe)) < 0) goto out;
    j.in = in[0]; j.out = po[1]; j.err = pe[1]; j.failed = &failed;
    nonblock(in[1]); nonblock(po[0]); nonblock(pe[0]);
    long pid = start(&j, i, 0);
    if ((err = pid) < 0) goto out;
    if (failed) {
        char m[256];
        int st = kill_group(i, pid);
        if (!nlive) kill_all(0);
        long n = sys(N_read, pe[0], m, sizeof m);
        reply((st >> 8) & 0xff ? (st >> 8) & 0xff : 126, 0, 0, 0, m, n > 0 ? (size_t)n : 0, 0);
        err = 0;
        goto out;
    }
    slots[i] = (struct live){.id = id, .pid = (int)pid, .in = in[1], .out = po[0], .err = pe[0]};
    in[1] = po[0] = pe[0] = -1;
    nlive++;
    struct bb_proc p = live_state(i);
    slots[i].told = p.flags;
    reply(0, 0, &p, sizeof p, 0, 0, 0);
out:
    if (err < 0) reply((int)err, 0, 0, 0, 0, 0, 0);
    shut(&in[0]); shut(&in[1]); shut(&po[0]); shut(&po[1]); shut(&pe[0]); shut(&pe[1]);
    unprepare(&j, pcap);
}
/* The first line in the pipe, or up to n bytes of one that is not complete, leaving the rest where it is: look at a duplicate first. */
static long read_line(int fd, char *to, size_t n)
{
    long k = sys(77 /* tee */, fd, spare[1], n, 2 /* NONBLOCK */);
    if (k <= 0) return k;
    size_t have = 0, want;
    while (have < (size_t)k) {
        long r = sys(N_read, spare[0], to + have, (size_t)k - have);
        if (r <= 0) die("bloodbox: tee");
        have += (size_t)r;
    }
    const char *nl = find(to, have, "\n", 1);
    want = nl ? (size_t)(nl - to) + 1 : have;
    return sys(N_read, fd, to, want);
}
enum { BULK = 32768 };
static void do_proc_io(const char *data, size_t len)
{
    struct bb_proc_io q;
    if (len < sizeof q) { reply(-EPROTO, 0, 0, 0, 0, 0, 0); return; }
    memcpy(&q, data, sizeof q);
    data += sizeof q; len -= sizeof q;
    if (!q.limit || q.limit > BB_PIPE_MAX || len > BB_PIPE_MAX || q.how > (BB_SHUT | BB_LINE)) { reply(-EPROTO, 0, 0, 0, 0, 0, 0); return; }
    int i = live_find(q.id);
    if (!i) { reply(-ENOENT, 0, 0, 0, 0, 0, 0); return; }
    struct live *l = &slots[i];
    long deadline = now_ms() + q.wait_ms;
    size_t lim[2] = {(q.how & BB_LINE) && q.limit > BB_LINE_MAX ? BB_LINE_MAX : q.limit, q.limit}, got[2] = {0, 0}, sent = 0, budget = q.max;
    for (int k = 0; k < 2; k++) if (lim[k] > q.max) lim[k] = q.max;
    size_t cap = (sizeof(struct bb_proc) + lim[0] + lim[1] + 4095) & ~4095ul;
    char *b = map(cap), *to[2] = {b + sizeof(struct bb_proc), b + sizeof(struct bb_proc) + lim[0]};
    if (!b) { reply(-ENOMEM, 0, 0, 0, 0, 0, 0); return; }
    /* Go on without waiting as soon as there is something to report, until nothing is ready or everything asked for has been moved.
     * That may be something that has happened since the last request, like the end of the process. A closed stdin alone is no news to
     * somebody who has nothing to send. */
    for (int stop = ((live_state(i).flags ^ l->told) & ~(uint32_t)BB_IN_CLOSED) != 0, pending = 0;;) {
        if (sent == len && (q.how & BB_SHUT)) shut(&l->in);
        int *fd[2] = {&l->out, &l->err};
        struct pfd p[4] = {{l->in, sent < len ? 4 /* POLLOUT */ : 0, 0}, {-1, 1, 0}, {-1, 1, 0}, {sigchld, 1, 0}};
        for (int k = 0; k < 2; k++) if (!q.max || (got[k] < lim[k] && budget)) p[1 + k].fd = *fd[k];
        int over = l->paused || (!l->pid && l->out < 0 && l->err < 0);
        long left = stop || over ? 0 : deadline - now_ms();
        struct ts t = {left > 0 ? left / 1000 : 0, left > 0 ? left % 1000 * 1000000 : 0};
        /* In the middle of a large transfer give the process a moment for the next piece: requests cost more than that. */
        if (stop && !over && !pending && q.wait_ms && (sent < len || got[0] + got[1] >= BULK)) t.ns = 300000;
        long r = sys(N_ppoll, p, 4, &t, 0, 0);
        if (r == -EINTR) continue;
        if (r <= 0 || pending) {
            struct bb_proc s = live_state(i);
            l->told = s.flags;
            memcpy(b, &s, sizeof s);
            /* out follows the state; what lies between it and err is not sent */
            reply(0, pending ? BB_PENDING : 0, b, sizeof s + got[0], to[1], got[1], sent);
            break;
        }
        if (p[3].rev) { int was = l->pid; reap_signalled(); if (was != l->pid) stop = 1; }
        if (p[0].rev && l->in >= 0) {
            r = sent < len ? sys(N_write, l->in, data + sent, len - sent) : -EPERM; /* without input it is an error that has been reported */
            if (r > 0) { sent += (size_t)r; l->nin += (uint64_t)r; }
            else if (r != -EINTR && r != -EAGAIN) { shut(&l->in); if (sent < len) stop = 1; }
        }
        size_t room = budget;
        if (p[1].rev && p[2].rev && q.max) { /* a full stdout must not keep stderr from getting through */
            int n = 0;
            sys(N_ioctl, l->err, 0x541b /* FIONREAD */, &n);
            size_t share = (size_t)n < budget / 2 ? (size_t)n : budget / 2;
            room = budget - share;
        }
        for (int k = 0; k < 2; k++, room = budget) {
            if (!p[1 + k].rev) continue;
            if (!q.max) { if (p[1 + k].rev & 1) pending = 1; else shut(fd[k]); stop = 1; continue; }
            size_t n = lim[k] - got[k] < room ? lim[k] - got[k] : room;
            if (!n) continue;
            r = !k && (q.how & BB_LINE) ? read_line(*fd[k], to[k] + got[k], n) : sys(N_read, *fd[k], to[k] + got[k], n);
            if (r == -EINTR || r == -EAGAIN) continue;
            stop = 1;
            if (r <= 0) { shut(fd[k]); continue; }
            got[k] += (size_t)r; budget -= (size_t)r;
            *(k ? &l->nerr : &l->nout) += (uint64_t)r;
            if (!k && (q.how & BB_LINE)) lim[0] = got[0]; /* one per request */
        }
    }
    unmap(b, cap);
}
static int live_pause(int i, uint64_t timeout)
{
    struct live *l = &slots[i];
    long deadline = now_ms() + (long)timeout;
    struct ts nap = {0, 20000};
    group_set(groups[i].freeze, "1");
    while (!group_is(i, "frozen 1")) {
        if (now_ms() >= deadline) { group_set(groups[i].freeze, "0"); return -62 /* ETIME */; }
        sys(101 /* nanosleep */, &nap, 0);
        if (nap.ns < 1000000) nap.ns *= 2;
    }
    l->paused = 1;
    reap_signalled(); /* it may have been the last moment of its life */
    return 0;
}
static void live_resume(int i) { if (slots[i].paused) { slots[i].paused = 0; group_set(groups[i].freeze, "0"); } }
static void do_proc_signal(uint64_t id, uint64_t action, uint64_t timeout)
{
    int i = live_find(id);
    if (!i) { reply(-ENOENT, 0, 0, 0, 0, 0, 0); return; }
    struct live *l = &slots[i];
    reap_signalled();
    /* Whatever arrives after the end of the process changes nothing; only kill still reaches descendants. */
    if (action == BB_KILL) {
        kill_group(i, l->pid);
        if (l->paused) { l->paused = 0; group_set(groups[i].freeze, "0"); }
    } else if (l->pid && (action == BB_INTERRUPT || action == BB_TERMINATE)) sys(N_kill, l->pid, action == BB_INTERRUPT ? 2 : 15);
    else if (l->pid && action == BB_RESUME) live_resume(i);
    else if (l->pid && action == BB_PAUSE && !l->paused && live_pause(i, timeout)) { reply(-62, BB_TIMED_OUT, 0, 0, 0, 0, 0); return; }
    live_reply(i);
}
static void do_proc_list(void)
{
    struct bb_proc p[BB_SLOTS];
    size_t n = 0;
    if (nlive) reap_signalled();
    for (int i = 1; i <= BB_SLOTS; i++) if (slots[i].id && slots[i].id != JOB) { live_look(&slots[i]); p[n++] = live_state(i); }
    reply(0, 0, p, n * sizeof *p, 0, 0, 0);
}
/* ---- jobs ----
 * The output of a job must go on being read while we wait for something else, which is most of the time. So each job has a thread of ours that does nothing
 * but move what is in the two pipes into two rings. It shares our memory and descriptors, takes no part in anything else, and exists only as
 * long as the job: without jobs there is one thread, as before. A checkpoint contains it like the rest. */
struct log {
    uint64_t total[2];
    int fd[2], quit; /* quit: an eventfd. After it the thread takes what is in the pipes at that time, and ends */
    volatile int tid; /* 0 once the thread has gone, by the kernel */
    volatile int want, busy; /* we want to look at the rings. It is changing them */
    int over;
    char ring[2][BB_LOG_MAX], stack[8192] __attribute__((aligned(16)));
};
enum { N_futex = 98, N_sched_yield = 124, WAIT = 0, WAKE = 1 };
long thread(long flags, void *stack, volatile int *tid, struct log *g, volatile int *same_tid, void (*fn)(struct log *));
__asm__(".globl thread\nthread:\n hint #34\n stp x3, x5, [x1, #-16]!\n mov x3, xzr\n mov x8, #220\n svc 0\n cbz x0, 1f\n ret\n"
        "1: ldp x0, x1, [sp], #16\n mov x29, xzr\n mov x30, xzr\n blr x1\n brk #1\n");
static long log_take(struct log *g, int k, int fd) /* whoever does this keeps the other from it */
{
    size_t at = g->total[k] % BB_LOG_MAX;
    long r = sys(N_read, fd, g->ring[k] + at, BB_LOG_MAX - at);
    if (r > 0) __atomic_store_n(&g->total[k], g->total[k] + (uint64_t)r, __ATOMIC_RELAXED);
    return r;
}
static __attribute__((noreturn)) void log_thread(struct log *g)
{
    int fd[2] = {g->fd[0], g->fd[1]};
    size_t last = 2u << 20; /* somebody else may have been given a pipe end and never stop: two pipes cannot hold more */
    while (fd[0] >= 0 || fd[1] >= 0) {
        struct pfd p[3] = {{fd[0], 1, 0}, {fd[1], 1, 0}, {g->quit, 1, 0}};
        if (sys(N_ppoll, p, 3, 0, 0, 0) <= 0) continue;
        if (p[2].rev && ((!p[0].rev && !p[1].rev) || !last)) break;
        for (int k = 0; k < 2; k++) {
            if (!p[k].rev) continue;
            for (;;) {
                __atomic_store_n(&g->busy, 1, __ATOMIC_SEQ_CST);
                if (!__atomic_load_n(&g->want, __ATOMIC_SEQ_CST)) break;
                __atomic_store_n(&g->busy, 0, __ATOMIC_SEQ_CST);
                sys(N_futex, &g->want, WAIT, 1, 0);
            }
            long r = log_take(g, k, fd[k]);
            if (r <= 0 && r != -EAGAIN && r != -EINTR) fd[k] = -1;
            __atomic_store_n(&g->busy, 0, __ATOMIC_SEQ_CST);
            if (p[2].rev && r > 0) last -= (size_t)r < last ? (size_t)r : last;
        }
    }
    for (;;) sys(N_exit, 0);
}
/* From here until log_go the rings are ours, with everything in them that was written before: the thread may not have had its turn yet. */
static void log_hold(struct log *g)
{
    if (g->over) return;
    __atomic_store_n(&g->want, 1, __ATOMIC_SEQ_CST);
    while (__atomic_load_n(&g->busy, __ATOMIC_SEQ_CST)) sys(N_sched_yield);
    for (int k = 0; k < 2; k++) for (size_t n = 0; n < 1u << 20; ) { long r = log_take(g, k, g->fd[k]); if (r <= 0) break; n += (size_t)r; } /* one that never stops writing gets no more than a full pipe */
}
static void log_go(struct log *g) { if (g->over) return; __atomic_store_n(&g->want, 0, __ATOMIC_SEQ_CST); sys(N_futex, &g->want, WAKE, 1); }
static void log_end(struct log *g) /* once nothing of the job lives: everything it has written is in the rings afterwards */
{
    static const uint64_t one = 1;
    if (g->over) return;
    sys(N_write, g->quit, &one, 8);
    for (int t; (t = __atomic_load_n(&g->tid, __ATOMIC_ACQUIRE)); ) sys(N_futex, &g->tid, WAIT, t, 0);
    shut(&g->fd[0]); shut(&g->fd[1]); shut(&g->quit);
    g->over = 1;
}
static void log_free(struct log *g) { unmap(g, (sizeof *g + 4095) & ~4095ul); }
/* The last n bytes at most. */
static size_t log_tail(const struct log *g, int k, char *to, size_t n)
{
    if (n > g->total[k]) n = (size_t)g->total[k];
    size_t at = (g->total[k] - n) % BB_LOG_MAX, one = BB_LOG_MAX - at < n ? BB_LOG_MAX - at : n;
    memcpy(to, g->ring[k] + at, one);
    memcpy(to + one, g->ring[k], n - one);
    return n;
}
/* A file in memory with these bytes, open at its start for reading only: the job may take its time, and we need not feed it. */
static long input_file(const char *d, size_t n)
{
    char path[40], *w = str(path, "/proc/self/fd/");
    long f = sys(N_memfd_create, "stdin", 1 /* CLOEXEC */), r = f < 0 ? f : sys(N_fchmod, f, 0444);
    for (size_t at = 0; r >= 0 && at < n; at += (size_t)r) if ((r = sys(N_write, f, d + at, n - at)) == 0) r = -EINVAL;
    if (f < 0) return f;
    *num(w, (uint64_t)f) = 0;
    if (r >= 0) r = sys(N_openat, AT_FDCWD, path, O_CLOEXEC);
    sys(N_close, f);
    return r;
}
static struct bb_job job_state(int i)
{
    struct live *l = &slots[i];
    return (struct bb_job){(uint32_t)i, (uint32_t)l->pid, (l->pid ? BB_RUNNING : 0) | (l->paused ? BB_PAUSED : 0), l->code, l->log->total[0], l->log->total[1]};
}
static void job_reply(int i)
{
    log_hold(slots[i].log);
    struct bb_job s = job_state(i);
    log_go(slots[i].log);
    reply(0, 0, &s, sizeof s, 0, 0, 0);
}
static void do_job_start(const char *data, size_t len, uint64_t slot)
{
    const struct bb_exec *x = (const void *)data;
    int po[2] = {-1, -1}, pe[2] = {-1, -1}, i = (int)slot;
    volatile int failed = 0;
    if (len < sizeof *x || x->strs_len > len - sizeof *x || !slot || slot > BB_SLOTS) { reply(-EPROTO, 0, 0, 0, 0, 0, 0); return; }
    size_t in_len = len - sizeof *x - x->strs_len;
    long err = groups_open();
    if (err >= 0) err = slots[i].id ? -EBUSY : group_open(i);
    if (err < 0) { reply((int)err, 0, 0, 0, 0, 0, 0); return; }
    struct job j;
    size_t pcap;
    struct log *g = 0;
    long in = 0;
    if ((err = prepare(x, data + sizeof *x, &j, &pcap)) < 0) goto out;
    if ((err = open_pipe(po)) < 0 || (err = open_pipe(pe)) < 0) goto out;
    if (in_len && (err = in = input_file(data + sizeof *x + x->strs_len, in_len)) < 0) goto out;
    if (!(g = map((sizeof *g + 4095) & ~4095ul))) { err = -ENOMEM; goto out; }
    if ((err = g->quit = (int)sys(19 /* eventfd2 */, 0, O_CLOEXEC | O_NONBLOCK)) < 0) goto out;
    j.in = (int)in; j.out = po[1]; j.err = pe[1]; j.failed = &failed;
    nonblock(po[0]); nonblock(pe[0]);
    long pid = start(&j, i, 0);
    if ((err = pid) < 0) goto out;
    if (failed) {
        char m[256];
        int code = exit_code((uint32_t)kill_group(i, pid));
        if (!nlive) kill_all(0);
        long n = sys(N_read, pe[0], m, sizeof m);
        reply(code ? code : 126, 0, 0, 0, m, n > 0 ? (size_t)n : 0, 0);
        err = 0;
        goto out;
    }
    g->fd[0] = po[0]; g->fd[1] = pe[0];
    err = thread(0x100 | 0x200 | 0x400 | 0x800 | 0x10000 | 0x40000 /* VM, FS, FILES, SIGHAND, THREAD, SYSVSEM */ | 0x100000 | 0x200000 /* PARENT_SETTID, CHILD_CLEARTID */,
                 g->stack + sizeof g->stack, &g->tid, g, &g->tid, log_thread);
    if (err < 0) { kill_group(i, pid); if (!nlive) kill_all(0); goto out; }
    slots[i] = (struct live){.id = JOB, .log = g, .pid = (int)pid, .in = -1, .out = -1, .err = -1};
    po[0] = pe[0] = -1;
    g = 0;
    nlive++;
    job_reply(i);
    err = 0;
out:
    if (err < 0) reply((int)err, 0, 0, 0, 0, 0, 0);
    if (g) { shut(&g->quit); log_free(g); }
    if (in > 0) sys(N_close, in);
    shut(&po[0]); shut(&po[1]); shut(&pe[0]); shut(&pe[1]);
    unprepare(&j, pcap);
}
/* Every other request for one job. */
static void do_job(uint32_t op, uint64_t slot, uint64_t ms, size_t limit)
{
    int i = (int)slot;
    if (!slot || slot > BB_SLOTS) { reply(-EPROTO, 0, 0, 0, 0, 0, 0); return; }
    struct live *l = &slots[i];
    if (l->id != JOB) { reply(-ENOENT, 0, 0, 0, 0, 0, 0); return; }
    reap_signalled();
    if (op == BB_JOB_PAUSE || op == BB_JOB_RESUME) {
        if (!l->pid) { reply(-3 /* ESRCH */, 0, 0, 0, 0, 0, 0); return; }
        if (op == BB_JOB_RESUME) live_resume(i);
        else if (!l->paused && live_pause(i, ms)) { reply(-62, BB_TIMED_OUT, 0, 0, 0, 0, 0); return; }
        job_reply(i);
        return;
    }
    long deadline = now_ms() + (long)ms, left;
    while (op == BB_JOB_POLL && l->pid && !l->paused && (left = deadline - now_ms()) > 0) {
        struct pfd p = {sigchld, 1, 0};
        struct ts t = {left / 1000, left % 1000 * 1000000};
        if (sys(N_ppoll, &p, 1, &t, 0, 0) > 0) reap_signalled();
    }
    struct log *g = l->log;
    if (!g->over && (!l->pid || op == BB_JOB_STOP)) { live_end(i); log_end(g); }
    if (limit > BB_LOG_MAX) limit = BB_LOG_MAX;
    size_t cap = (sizeof(struct bb_job) + 2 * limit + 4095) & ~4095ul, no, ne;
    char *b = map(cap);
    if (!b) { if (op == BB_JOB_STOP) live_close(i); reply(-ENOMEM, 0, 0, 0, 0, 0, 0); return; }
    log_hold(g);
    struct bb_job s = job_state(i);
    memcpy(b, &s, sizeof s);
    no = log_tail(g, 0, b + sizeof s, limit);
    ne = log_tail(g, 1, b + sizeof s + limit, limit);
    log_go(g);
    if (op == BB_JOB_STOP) live_close(i);
    reply(0, 0, b, sizeof s + no, b + sizeof s + limit, ne, 0);
    unmap(b, cap);
}
static void do_job_list(void)
{
    struct bb_job p[BB_SLOTS];
    size_t n = 0;
    if (nlive) reap_signalled();
    for (int i = 1; i <= BB_SLOTS; i++) if (slots[i].id == JOB) { log_hold(slots[i].log); p[n++] = job_state(i); log_go(slots[i].log); }
    reply(0, 0, p, n * sizeof *p, 0, 0, 0);
}
static void do_advance(uint64_t ms)
{
    long deadline = now_ms() + (long)ms, left;
    while ((left = deadline - now_ms()) > 0) {
        struct pfd p = {sigchld, 1, 0}; /* no descriptor before the first of all that lives: then this only waits */
        struct ts t = {left / 1000, left % 1000 * 1000000};
        if (sys(N_ppoll, &p, 1, &t, 0, 0) > 0) reap_signalled();
    }
    reply(0, 0, 0, 0, 0, 0, 0);
}
/* ---- the terminal ----
 * What it has written and nobody has read stays in the kernel's buffers of the pseudoterminal, and the command waits when they are full. The agent keeps the other end
 * open too: the output of a command that has ended, or has closed its own, cannot get lost, and "empty" is the only end there is. */
static void add_term(struct job *j)
{
    size_t i = 0;
    for (; j->env[i]; i++) if (slen(j->env[i]) >= 5 && eq(j->env[i], "TERM=", 5)) return;
    j->env[i] = "TERM=xterm-256color"; j->env[i + 1] = 0;
}
static void term_end(void)
{
    if (!term.on) return;
    if (!term.over) kill_group(TERM, term.pid);
    shut(&term.master); shut(&term.slave);
    term.on = 0;
    if (!--nlive) kill_all(0); /* see live_close */
}
static long term_size(const struct bb_term *q, int def)
{
    struct { uint16_t rows, cols, x, y; } w = {(uint16_t)q->rows, (uint16_t)q->cols, 0, 0};
    if (!q->rows && !def) return 0;
    if (!q->rows) { w.rows = 24; w.cols = 80; }
    return sys(N_ioctl, term.master, 0x5414 /* TIOCSWINSZ */, &w); /* tells the program in the foreground, if it is a change */
}
static long term_start(const struct bb_term *q, const struct bb_exec *x, const char *s)
{
    struct job j;
    size_t pcap;
    int unlock = 0;
    long err = groups_open();
    if (err < 0 || (err = group_open(TERM)) < 0) return err;
    term.master = term.slave = -1;
    if ((err = prepare(x, s, &j, &pcap)) < 0) goto out;
    add_term(&j);
    sys(N_setfsgid, UID); sys(N_setfsuid, UID); /* it belongs to the user, who may open /dev/tty and /dev/stdout */
    err = term.master = (int)sys(N_openat, AT_FDCWD, "/dev/pts/ptmx", O_RDWR | O_NONBLOCK | O_CLOEXEC | 0400 /* NOCTTY */);
    sys(N_setfsuid, 0); sys(N_setfsgid, 0);
    if (err < 0 || (err = sys(N_ioctl, term.master, 0x40045431 /* TIOCSPTLCK */, &unlock)) < 0) goto out;
    if ((err = term.slave = (int)sys(N_ioctl, term.master, 0x5441 /* TIOCGPTPEER */, O_RDWR | O_CLOEXEC | 0400)) < 0 || (err = term_size(q, 1)) < 0) goto out;
    j.in = j.out = j.err = term.slave; j.tty = 1;
    if ((err = start(&j, TERM, 0)) < 0) goto out;
    term.pid = (int)err; term.over = 0; term.on = 1;
    nlive++;
    err = 0;
out:
    if (err < 0) { shut(&term.master); shut(&term.slave); }
    unprepare(&j, pcap);
    return err;
}
static char few[32768]; /* spares small replies a mapping */
static void do_term(const char *data, size_t len, int open)
{
    struct bb_term q;
    struct bb_exec x;
    size_t got = 0, sent = 0;
    long r = 0, deadline = now_ms();
    if (len < sizeof q + (open ? sizeof x : 0)) goto proto;
    memcpy(&q, data, sizeof q); data += sizeof q; len -= sizeof q;
    if (!q.limit || q.limit > BB_TTY_MAX || !q.rows != !q.cols || q.rows > 65535 || q.cols > 65535) goto proto;
    const char *s = data + sizeof x;
    if (open) {
        memcpy(&x, data, sizeof x); data = s; len -= sizeof x;
        if (x.strs_len > len) goto proto;
        data += x.strs_len; len -= x.strs_len;
    }
    if (len > BB_TTY_INPUT) goto proto;
    if (open ? term.on : !term.on) { reply(open ? -EBUSY : -25 /* ENOTTY */, 0, 0, 0, 0, 0, 0); return; }
    char *b = q.limit <= sizeof few ? few : map(q.limit);
    if (!b) { reply(-ENOMEM, 0, 0, 0, 0, 0, 0); return; }
    if ((r = open ? term_start(&q, &x, s) : term_size(&q, 0)) < 0) { reply((int)r, term.on ? BB_TTY : 0, 0, 0, 0, 0, 0); goto out; }
    deadline += q.wait_ms;
    reap_signalled();
    for (;;) {
        /* Once the command has ended, whatever it had started ends too. Only then is "empty" the end of the output. */
        if (!term.pid && !term.over) { kill_group(TERM, 0); term.over = 1; }
        if (!term.over && sent < len && (r = sys(N_write, term.master, data + sent, len - sent)) > 0) sent += (size_t)r;
        r = sys(N_read, term.master, b + got, q.limit - got);
        if (r == -EINTR) continue;
        if (r > 0) { if ((got += (size_t)r) == q.limit) break; continue; }
        if (r != -EAGAIN) die("bloodbox: terminal");
        if (term.over) {
            term_end();
            reply(exit_code(term.status), 0, b, got, 0, 0, sent);
            goto out;
        }
        long left = deadline - now_ms();
        if (left <= 0 || (got && sent == len)) break;
        struct pfd p[2] = {{term.master, (short)(1 | (sent < len ? 4 /* POLLOUT */ : 0)), 0}, {sigchld, 1, 0}};
        struct ts t = {left / 1000, left % 1000 * 1000000};
        if (sys(N_ppoll, p, 2, &t, 0, 0) > 0 && p[1].rev) reap_signalled();
    }
    reply(0, BB_TTY, b, got, 0, 0, sent);
out:
    if (b != few) unmap(b, q.limit);
    return;
proto:
    reply(-EPROTO, 0, 0, 0, 0, 0, 0);
}
/* ---- loopback ----
 * Connections belong to the agent and end in 127.0.0.1. Bytes that nobody has read stay in their sockets, so that a checkpoint contains both ends with everything between. */
enum { N_connect = 203, N_sendto = 206, N_recvfrom = 207, N_setsockopt = 208, N_getsockopt = 209, N_shutdown = 210, EPIPE = 32, EADDRNOTAVAIL = 99, ECONNRESET = 104, ETIMEDOUT = 110, ECONNREFUSED = 111, EINPROGRESS = 115 };
enum { NODELAY = 1, QUICKACK = 12 };
struct conn { uint64_t id, sent, received; uint32_t port, flags; int fd, err; }; /* id 0: free. err: why it is broken */
static struct conn conns[BB_CONNS];
static void sock_opt(long s, int level, int o) { static const int on = 1; sys(N_setsockopt, s, level, o, &on, sizeof on); }
static int again(long r) { return r == -EAGAIN || r == -EINTR; }

/* Connect, trying again as long as nobody listens. Returns the socket, -ETIMEDOUT or another error. */
static long dial(uint32_t port, long deadline)
{
    const struct { uint16_t family, port; uint32_t addr; uint64_t pad; } to = {2, (uint16_t)(port >> 8 | port << 8), 0x0100007f, 0};
    struct ts nap = {0, 100000};
    for (;;) {
        long s = sys(198 /* socket */, 2, 1 | O_CLOEXEC | O_NONBLOCK, 6), left;
        if (s < 0) return s;
        /* A socket that gets the port it is looking for as its own connects to itself. So take it from the half of the range that does not contain it. */
        uint32_t half = port < 46884 ? 46884u | 60999u << 16 : 32768u | 46883u << 16;
        if (port >= 32768) sys(N_setsockopt, s, 0 /* IP */, 51 /* LOCAL_PORT_RANGE */, &half, sizeof half);
        sock_opt(s, 1 /* SOCKET */, 2 /* REUSEADDR */); /* a server that comes later may want the port that this one gets */
        sock_opt(s, 6 /* TCP */, NODELAY);
        long r = sys(N_connect, s, &to, 16);
        if (r == -EINPROGRESS) {
            struct pfd p = {(int)s, 4, 0};
            int e = ETIMEDOUT, n = sizeof e;
            do {
                left = deadline - now_ms();
                struct ts t = {left > 0 ? left / 1000 : 0, left > 0 ? left % 1000 * 1000000 : 0};
                r = sys(N_ppoll, &p, 1, &t, 0, 0);
            } while (r == -EINTR);
            if (r > 0) r = sys(N_getsockopt, s, 1 /* SOCKET */, 4 /* ERROR */, &e, &n);
            if (r >= 0) r = -e;
        }
        if (!r) return s;
        sys(N_close, s);
        left = deadline - now_ms();
        if (left <= 0) return -ETIMEDOUT;
        /* EADDRNOTAVAIL: so many short connections that every port waits for its second of rest */
        if (r != -ECONNREFUSED && r != -EADDRNOTAVAIL && r != -ECONNRESET && r != -EINTR) return r;
        if (left < 3 && nap.ns > left * 1000000) nap.ns = left * 1000000;
        sys(101 /* nanosleep */, &nap, 0);
        if (nap.ns < 2000000) nap.ns *= 2;
    }
}
static long tcp_send(long s, const char *d, size_t n) { return sys(N_sendto, s, d, n, 0x4000 /* NOSIGNAL */, 0, 0); }
static long tcp_recv(long s, char *d, size_t n)
{
    long r = sys(N_recvfrom, s, d, n, 0, 0, 0);
    if (r > 0) sock_opt(s, 6, QUICKACK); /* a server that writes twice before it reads waits for this, up to 40 ms */
    return r;
}
static void tcp_wait(long s, int out, int in, long left)
{
    struct pfd p = {(int)s, (short)((in ? 1 : 0) | (out ? 4 : 0)), 0};
    struct ts t = {left / 1000, left % 1000 * 1000000};
    sys(N_ppoll, &p, 1, &t, 0, 0);
}
static void do_tcp(const char *data, size_t len, uint64_t timeout, uint64_t limit, uint64_t how)
{
    long deadline = now_ms() + (long)timeout, r, broken = 0;
    size_t got = 0, sent = 0;
    int over = 0, shut_wr = 0;
    uint32_t port = how & 0xffff;
    if (!port || how >> 17 || !limit || limit > BB_NET_MAX || len > BB_TCP_INPUT) { reply(-EPROTO, 0, 0, 0, 0, 0, 0); return; }
    char *b = limit <= sizeof few ? few : map(limit), extra;
    if (!b) { reply(-ENOMEM, 0, 0, 0, 0, 0, 0); return; }
    long s = dial(port, deadline);
    if ((r = s) < 0) goto done;
    if (how & BB_ONLY_CONNECT) { r = 0; goto done; }
    for (;;) {
        /* A server may answer and close before it has read everything. Its answer is still worth reading. */
        if (sent < len && !broken) { r = tcp_send(s, data + sent, len - sent); if (r > 0) sent += (size_t)r; else if (!again(r)) broken = r; }
        if (sent == len && !shut_wr) { sys(N_shutdown, s, 1); shut_wr = 1; }
        r = tcp_recv(s, got < limit ? b + got : &extra, got < limit ? limit - got : 1);
        if (r > 0) {
            if (got == limit) { over = 1; r = 0; break; }
            got += (size_t)r;
            continue;
        }
        if (!r) { r = broken ? broken : sent < len ? -EPIPE : 0; break; }
        if (!again(r)) break;
        long left = deadline - now_ms();
        if (left <= 0) { r = -ETIMEDOUT; break; }
        tcp_wait(s, sent < len && !broken, 1, left);
    }
done:
    if (s >= 0) sys(N_close, s);
    reply(r == -ETIMEDOUT ? 124 : (int)r, (r == -ETIMEDOUT ? BB_TIMED_OUT : 0) | (over ? BB_OUT_TRUNC : 0), b, got, 0, 0, sent);
    if (b != few) unmap(b, limit);
}
static struct conn *conn_find(uint64_t id) { for (int i = 0; i < BB_CONNS; i++) if (conns[i].id == id) return &conns[i]; return 0; }
static void do_connect(uint64_t timeout, uint64_t port, uint64_t id)
{
    long deadline = now_ms() + (long)timeout, s = -EPROTO;
    struct conn *c = conn_find(0);
    if (id && id <= BB_MAX_ID && port && port <= 65535) s = conn_find(id) ? -EEXIST : !c ? -24 /* EMFILE */ : dial((uint32_t)port, deadline);
    if (s >= 0) *c = (struct conn){.id = id, .port = (uint32_t)port, .fd = (int)s};
    reply(s == -ETIMEDOUT ? 124 : s < 0 ? (int)s : 0, s >= 0 ? BB_OPEN : s == -ETIMEDOUT ? BB_TIMED_OUT : 0, 0, 0, 0, 0, 0);
}
static void do_stream(const char *data, size_t len, uint64_t wait, uint64_t limit, uint64_t how)
{
    long deadline = now_ms() + (long)wait, r, left;
    uint64_t id = how & BB_MAX_ID;
    int read = !(how & BB_NO_READ), bad = 0;
    size_t got = 0, sent = 0;
    if (!id || how >> 50 || !limit || limit > BB_NET_MAX || len > BB_NET_MAX) { reply(-EPROTO, 0, 0, 0, 0, 0, 0); return; }
    struct conn *c = conn_find(id);
    if (!c) { reply(-ENOENT, 0, 0, 0, 0, 0, 0); return; }
    if (len && (c->flags & BB_SENT_EOF)) { reply(-EPIPE, BB_OPEN | c->flags, 0, 0, 0, 0, 0); return; }
    char *b = limit <= sizeof few ? few : map(limit);
    if (!b) { reply(-ENOMEM, BB_OPEN | c->flags, 0, 0, 0, 0, 0); return; }
    for (;;) {
        if (sent < len && !c->err) {
            r = tcp_send(c->fd, data + sent, len - sent);
            if (r > 0) { sent += (size_t)r; c->sent += (uint64_t)r; } else if (!again(r)) c->err = (int)r;
        }
        if (sent == len && (how & BB_SEND_EOF) && !(c->flags & BB_SENT_EOF)) { sys(N_shutdown, c->fd, 1); c->flags |= BB_SENT_EOF; }
        if (read && !(c->flags & BB_EOF)) {
            r = tcp_recv(c->fd, b + got, limit - got);
            if (r > 0) { got += (size_t)r; c->received += (uint64_t)r; if (got < limit) continue; }
            else if (!r && c->err != -ECONNRESET) c->flags |= BB_EOF; /* after a reset the kernel reports it once, and then an end that there never was */
            else if (!r || !again(r)) { bad = 1; if (!c->err) c->err = (int)r; }
        }
        if (bad || (sent < len && c->err)) break;
        int more = read && !(c->flags & BB_EOF);
        if (got == limit || (sent == len && (got || !more))) break;
        if ((left = deadline - now_ms()) <= 0) break;
        tcp_wait(c->fd, sent < len, more, left);
    }
    r = (bad || (sent < len && c->err)) && !got && !sent ? c->err : 0;
    reply((int)r, BB_OPEN | c->flags, b, got, 0, 0, sent);
    if (b != few) unmap(b, limit);
}
static void do_disconnect(uint64_t id)
{
    struct conn *c = id ? conn_find(id) : 0;
    if (c) { sys(N_close, c->fd); memset(c, 0, sizeof *c); }
    reply(0, 0, 0, 0, 0, 0, 0);
}
static void do_connections(void)
{
    struct bb_conn l[BB_CONNS];
    size_t n = 0;
    for (int i = 0; i < BB_CONNS; i++) if (conns[i].id) l[n++] = (struct bb_conn){conns[i].id, conns[i].sent, conns[i].received, conns[i].port, conns[i].flags};
    reply(0, 0, l, n * sizeof *l, 0, 0, 0);
}
/* Between requests nobody else collects what exits. */
static void live_idle(void)
{
    while (nlive) {
        struct pfd p[2] = {{chan, 1, 0}, {sigchld, 1, 0}};
        if (sys(N_ppoll, p, 2, 0, 0, 0) <= 0) continue;
        if (p[1].rev) reap_signalled();
        if (p[0].rev) return;
    }
}

/* ---- idle memory ---- */
static void put_file(const char *path, const char *v)
{
    long fd = sys(N_openat, AT_FDCWD, path, O_WRONLY | O_CLOEXEC);
    if (fd >= 0) { sys(N_write, fd, v, slen(v)); sys(N_close, fd); }
}
static uint64_t meminfo(const char *b, size_t n, const char *key)
{
    const char *p = find(b, n, key, slen(key));
    uint64_t v = 0;
    if (!p) return 0;
    for (p += slen(key); *p == ' '; p++) {}
    for (; *p >= '0' && *p <= '9'; p++) v = v * 10 + (uint64_t)(*p - '0');
    return v;
}
/* Free pages reach the host through free page reporting; clean cache has to be freed first. */
static void do_trim(uint64_t keep, int saved)
{
    static uint64_t base; /* what came with the snapshot. Its VMs share these pages, so dropping them returns nothing */
    char b[2048];
    long fd = sys(N_openat, AT_FDCWD, "/proc/meminfo", O_CLOEXEC), n = sys(N_read, fd, b, sizeof b - 1);
    sys(N_close, fd);
    b[n > 0 ? n : 0] = 0;
    uint64_t cached = n > 0 ? meminfo(b, (size_t)n, "\nCached:") - meminfo(b, (size_t)n, "\nShmem:") : 0;
    if (saved) base = cached;
    else if (cached > (keep ? keep + base : 0)) {
        base = 0; /* read again, they are private */
        sys(N_sync);
        put_file("/proc/sys/vm/drop_caches", "1");
        put_file("/proc/sys/vm/compact_memory", "1");
    }
    reply(0, 0, 0, 0, 0, 0, cached);
}

/* ---- files: performed with the unprivileged fsuid, resolved strictly beneath /workspace ---- */
static void mkparents(char *path)
{
    for (char *p = path + 1; *p; p++) {
        if (*p != '/') continue;
        *p = 0;
        long fd = open_at(path, O_PATH | O_DIRECTORY, 0);
        if (fd >= 0) sys(N_close, fd);
        else {
            /* create beneath the resolved parent so symlinks cannot lead outside */
            char *base = p;
            while (base > path && base[-1] != '/') base--;
            long dir = -1;
            if (base > path) { char c = base[-1]; base[-1] = 0; dir = open_at(path, O_PATH | O_DIRECTORY, 0); base[-1] = c; }
            else dir = open_at(".", O_PATH | O_DIRECTORY, 0);
            if (dir >= 0) { sys(N_mkdirat, dir, base, 0755); sys(N_close, dir); }
        }
        *p = '/';
    }
}
struct kstat { uint64_t dev, ino; uint32_t mode, nlink, uid, gid; uint64_t rdev, pad; int64_t size; int32_t blk, pad2; int64_t blocks; long t[6]; int pad3[2]; };
static long open_reg(const char *path, uint64_t flags, struct kstat *st)
{
    long fd = open_at(path, flags | O_NONBLOCK, (flags & O_CREAT) ? 0644 : 0);
    if (fd < 0) return fd;
    long r = sys(N_fstat, fd, st);
    if (r >= 0 && (st->mode & 0170000) != 0100000) r = (st->mode & 0170000) == 0040000 ? -EISDIR : -EINVAL;
    if (r < 0) { sys(N_close, fd); return r; }
    return fd;
}
static long write_all(long fd, const char *d, size_t n)
{
    while (n) {
        long r = sys(N_write, fd, d, n);
        if (r == -EINTR) continue;
        if (r <= 0) return r ? r : -EINVAL;
        d += r; n -= (size_t)r;
    }
    return 0;
}
static long read_all(long fd, char *d, size_t n, uint64_t off)
{
    size_t got = 0;
    while (got < n) {
        long r = sys(N_pread, fd, d + got, n - got, off + got);
        if (r == -EINTR) continue;
        if (r < 0) return r;
        if (!r) break;
        got += (size_t)r;
    }
    return (long)got;
}

static void do_read(const char *path, uint64_t off, uint64_t limit)
{
    struct kstat st;
    long fd = open_reg(path, 0, &st);
    if (fd < 0) { reply((int)fd, 0, 0, 0, 0, 0, 0); return; }
    if (limit > BB_MAX_PAYLOAD) limit = BB_MAX_PAYLOAD;
    /* +1 detects data past the limit, also for files whose size changes underneath us */
    uint64_t want = (uint64_t)st.size > off ? (uint64_t)st.size - off : 0;
    if (want > limit) want = limit;
    size_t cap = (want + 1 + 4095) & ~4095ul;
    char *b = map(cap);
    long n = b ? read_all(fd, b, want, off) : -ENOMEM;
    sys(N_close, fd);
    if (n < 0) reply((int)n, 0, 0, 0, 0, 0, 0);
    else reply(0, (uint64_t)st.size > off + (uint64_t)n ? BB_OUT_TRUNC : 0, b, (size_t)n, 0, 0, (uint64_t)st.size);
    unmap(b, cap);
}
/* Up to limit bytes from off on. *rest: how many there are, which is more than returned only when all of limit is. */
static long read_part(const char *path, uint64_t off, size_t limit, char *to, uint64_t *rest)
{
    struct kstat st;
    long fd = open_reg(path, 0, &st), n;
    if (fd < 0) return fd;
    uint64_t left = (uint64_t)st.size > off ? (uint64_t)st.size - off : 0;
    size_t want = left < limit ? left : limit;
    n = read_all(fd, to, want, off);
    sys(N_close, fd);
    if (n >= 0) *rest = (size_t)n == want ? left : (uint64_t)n; /* it may have shrunk meanwhile */
    return n;
}
static void do_read_many(const char *p, size_t len, uint64_t count, uint64_t limit)
{
    uint64_t nul = 0, head = count * sizeof(struct bb_file);
    for (size_t i = 0; i < len; i++) nul += !p[i];
    if (!count || count > BB_MAX_FILES || nul != count || p[len - 1]) { reply(-EPROTO, 0, 0, 0, 0, 0, 0); return; }
    if (limit > BB_MAX_PAYLOAD) limit = BB_MAX_PAYLOAD;
    uint64_t room = count * limit; /* data budget shared by all files, handed out in order */
    if (room > BB_MAX_PAYLOAD - head) room = BB_MAX_PAYLOAD - head;
    size_t cap = (head + room + 4095) & ~4095ul, used = 0;
    char *b = map(cap);
    if (!b) { reply(-ENOMEM, 0, 0, 0, 0, 0, 0); return; }
    for (; count--; p += slen(p) + 1) {
        struct kstat st;
        struct bb_file f = {0, 0, 0};
        long fd = open_reg(p, 0, &st), n = fd;
        if (fd >= 0) {
            uint64_t want = (uint64_t)st.size < limit ? (uint64_t)st.size : limit;
            n = read_all(fd, b + used + sizeof f, want < room ? want : room, 0);
            sys(N_close, fd);
            f.size = (uint64_t)st.size;
        }
        if (n < 0) f.code = (int32_t)n; else { f.len = (uint32_t)n; room -= (uint64_t)n; }
        memcpy(b + used, &f, sizeof f);
        used += sizeof f + f.len;
    }
    reply(0, 0, b, used, 0, 0, 0);
    unmap(b, cap);
}
/* Replace the content of a file in one step: the data goes to an unnamed file in the same directory, which takes over the
 * name only once it is complete. Whatever fails before that leaves the old file as it was and nothing behind, and a crash
 * shows either the old or the new content. old: the existing file, open, or -1 to create one.
 * Returns 1 where a new file could not stand in for the old one, for the caller to write in place: hard links, extended
 * attributes, a foreign owner, or a directory in which the user may not create files. */
static long replace(const char *path, long old, const struct kstat *st, const char *data, size_t n)
{
    static const char ws[] = "/workspace/";
    static uint32_t serial;
    char real[4352], proc[40], tmp[40], *base = real, *w;
    long r = (long)slen(path), dir, fd;
    if (old >= 0) {
        if (st->nlink != 1 || st->uid != UID || st->gid != UID || sys(N_flistxattr, old, 0, 0) != 0) return 1;
        w = str(proc, "/proc/self/fd/"); *num(w, (uint64_t)old) = 0; /* the name behind any symbolic links */
        r = sys(N_readlinkat, AT_FDCWD, proc, real, sizeof real - 1);
        if (r <= (long)sizeof ws - 1 || r >= (long)sizeof real - 1 || !eq(real, ws, sizeof ws - 1)) return 1;
        base = real + sizeof ws - 1;
        real[r] = 0;
    } else {
        if (r >= (long)sizeof real) return 1;
        memcpy(real, path, (size_t)r + 1);
    }
    char *name = base + slen(base);
    while (name > base && name[-1] != '/') name--;
    if (!*name || (name[0] == '.' && (!name[1] || (name[1] == '.' && !name[2])))) return 1;
    if (name == base) dir = open_at(".", O_PATH | O_DIRECTORY, 0);
    else { name[-1] = 0; dir = open_at(base, O_PATH | O_DIRECTORY, 0); }
    if (dir < 0) return 1;
    fd = sys(N_openat, dir, ".", O_TMPFILE | O_WRONLY | O_CLOEXEC, 0644);
    if (fd < 0) { sys(N_close, dir); return fd == -EACCES || fd == -EPERM || fd == -EOPNOTSUPP ? 1 : fd; }
    r = write_all(fd, data, n);
    if (r >= 0 && old >= 0) r = sys(N_fchmod, fd, st->mode & 0777);
    if (r >= 0) {
        w = str(proc, "/proc/self/fd/"); *num(w, (uint64_t)fd) = 0;
        if (old < 0) {
            r = sys(N_linkat, AT_FDCWD, proc, dir, name, 0x400 /* AT_SYMLINK_FOLLOW */);
            if (r == -EEXIST) r = 1; /* a dangling symbolic link */
        } else {
            do {
                w = str(tmp, ".bloodbox-"); *num(w, ++serial) = 0;
                r = sys(N_linkat, AT_FDCWD, proc, dir, tmp, 0x400);
            } while (r == -EEXIST);
            if (r >= 0 && (r = sys(N_renameat2, dir, tmp, dir, name, 0)) < 0) sys(N_unlinkat, dir, tmp, 0);
        }
    }
    sys(N_close, fd); sys(N_close, dir);
    return r;
}
static long write_file(char *path, const char *data, size_t n, int append)
{
    struct kstat st;
    uint64_t fl = O_WRONLY | (append ? O_APPEND : 0);
    long fd = open_reg(path, fl, &st), r = 1;
    if (fd == -ENOENT) {
        mkparents(path);
        r = replace(path, -1, 0, data, n);
        if (r == 1) fd = open_reg(path, fl | O_CREAT, &st);
    } else if (fd >= 0 && !append) r = replace(path, fd, &st, data, n);
    if (r == 1 && fd >= 0) {
        r = append ? 0 : sys(N_ftruncate, fd, 0);
        if (r >= 0) r = write_all(fd, data, n);
        if (r < 0 && append) sys(N_ftruncate, fd, st.size); /* all or nothing */
    } else if (r == 1) r = fd;
    long c = fd >= 0 ? sys(N_close, fd) : 0;
    return r < 0 ? r : c;
}
static void do_edit(const char *path, const char *old, size_t on, const char *new, size_t nn, int all)
{
    struct kstat st;
    long fd = open_reg(path, O_RDWR, &st);
    if (fd < 0) { reply((int)fd, 0, 0, 0, 0, 0, 0); return; }
    long r = 0;
    uint64_t hits = 0;
    char *b = 0, *o = 0;
    size_t cap = 0, ocap = 0;
    if (!on) r = -EINVAL;
    else if (st.size > BB_MAX_PAYLOAD) r = -EFBIG;
    else if (!(b = map(cap = ((size_t)st.size + 4096) & ~4095ul))) r = -ENOMEM;
    else r = read_all(fd, b, (size_t)st.size, 0);
    if (r >= 0) {
        size_t len = (size_t)r, left = len;
        const char *p = b, *q;
        while ((q = find(p, left, old, on))) { hits++; left -= (size_t)(q - p) + on; p = q + on; }
        r = 0;
        /* ambiguous edits are refused and nothing is written; value reports the match count */
        if (!hits) r = -ENOENT;
        else if (hits > 1 && !all) r = -EEXIST;
        else {
            size_t olen = len - hits * on + hits * nn;
            if (olen > 4ul * BB_MAX_PAYLOAD) r = -EFBIG;
            else if (!(o = map(ocap = (olen + 4096) & ~4095ul))) r = -ENOMEM;
            else {
                char *w = o;
                p = b; left = len;
                while ((q = find(p, left, old, on))) {
                    size_t k = (size_t)(q - p);
                    memcpy(w, p, k); w += k; memcpy(w, new, nn); w += nn;
                    left -= k + on; p = q + on;
                }
                memcpy(w, p, left);
                r = replace(path, fd, &st, o, olen);
                if (r == 1) {
                    sys(N_lseek, fd, 0, 0);
                    r = write_all(fd, o, olen);
                    if (r >= 0) r = sys(N_ftruncate, fd, olen);
                }
            }
        }
    }
    sys(N_close, fd);
    unmap(b, cap); unmap(o, ocap);
    /* distinguish "file missing" from "text not found": the latter has flags=1 */
    reply((int)r, r < 0 && (r == -ENOENT || r == -EEXIST), 0, 0, 0, 0, hits);
}

/* ---- info ---- */
static void do_info(void)
{
    static char uts[6][65];
    struct { long uptime; unsigned long load[3], total, free, shared, buffer, stotal, sfree; unsigned short procs, pad;
             unsigned long th, fh; unsigned int unit; char f[8]; } si;
    char b[512], *w = b;
    sys(N_uname, uts); sys(N_sysinfo, &si);
    struct ts t; sys(N_clock_gettime, 7 /* BOOTTIME */, &t);
    w = str(w, "kernel="); w = str(w, uts[2]);
    w = str(w, "\narch="); w = str(w, uts[4]);
    w = str(w, "\nuptime_us="); w = num(w, (uint64_t)t.s * 1000000 + (uint64_t)t.ns / 1000);
    w = str(w, "\nmem_total="); w = num(w, si.total * si.unit);
    w = str(w, "\nmem_free="); w = num(w, si.free * si.unit);
    w = str(w, "\nprocs="); w = num(w, si.procs);
    if (engine.on) w = str(w, engine.pid ? "\ndocker_engine=running" : "\ndocker_engine=ended");
    reply(0, 0, b, (size_t)(w - b), 0, 0, 0);
}

static int do_seed(const char *d, size_t n, uint64_t s, uint64_t ns)
{
    struct { int bits, len; char b[64]; } e;
    struct ts t = {(long)s, (long)ns};
    if (n > sizeof e.b) n = sizeof e.b;
    e.bits = (int)n * 8; e.len = (int)n;
    memcpy(e.b, d, n);
    long fd = sys(N_openat, AT_FDCWD, "/dev/urandom", O_RDWR | O_CLOEXEC);
    long r = fd < 0 ? fd : sys(N_ioctl, fd, 0x40085203 /* RNDADDENTROPY */, &e);
    if (r >= 0) r = sys(N_ioctl, fd, 0x5207 /* RNDRESEEDCRNG */, 0);
    sys(N_close, fd);
    memset(&e, 0, sizeof e);
    long c = sys(N_clock_settime, 0, &t);
    return (int)(r < 0 ? r : c < 0 ? c : 0);
}

/* Why the engine did not start: the end of its log. */
static void do_engine_log(int e)
{
    static char b[2048];
    long fd = sys(N_openat, AT_FDCWD, ENGINE_LOG, O_CLOEXEC), n = 0;
    if (fd >= 0) {
        long size = sys(N_lseek, fd, 0, 2 /* END */);
        n = sys(N_pread, fd, b, sizeof b, size > (long)sizeof b ? size - (long)sizeof b : 0);
        sys(N_close, fd);
    }
    reply(e, 0, b, n > 0 ? (size_t)n : 0, 0, 0, 0);
}

/* ---- boot ---- */
static void must(long r, const char *why) { if (r < 0) die(why); }
#define MS_NOSUID 2
#define MS_NODEV 4
#define MS_NOEXEC 8
#define MS_NOATIME 1024

/* Find the agent port through sysfs-free probing: port 1 on the only virtio-serial device. */
static void open_channel(void)
{
    struct ts nap = {0, 200000};
    for (int i = 0; i < 25000; i++) {
        long fd = sys(N_openat, AT_FDCWD, "/dev/vport0p1", O_RDWR | O_CLOEXEC);
        if (fd >= 0) { chan = (int)fd; return; }
        sys(101 /* nanosleep */, &nap, 0);
    }
    die("bloodbox: no agent port");
}

static void loopback_up(void)
{
    struct { char name[16]; short flags; char pad[22]; } ifr = {"lo", 0, {0}};
    long s = sys(198 /* socket */, 2, 2 | O_CLOEXEC, 0);
    if (s < 0) return;
    ifr.flags = 1 | 64;
    can_loop = sys(N_ioctl, s, 0x8914 /* SIOCSIFFLAGS */, &ifr) >= 0;
    sys(N_close, s);
}

static void boot(void)
{
    char cmd[1024];
    sys(N_mkdirat, AT_FDCWD, "/dev", 0755); sys(N_mkdirat, AT_FDCWD, "/proc", 0755);
    sys(N_mkdirat, AT_FDCWD, "/sys", 0755); sys(N_mkdirat, AT_FDCWD, "/mnt", 0755);
    must(sys(N_mount, "dev", "/dev", "devtmpfs", MS_NOSUID, 0), "bloodbox: devtmpfs");
    /* There is no console: occupy fds 0-2 so that no working descriptor lands where child() dups. */
    for (int i = 0; i < 3; i++) must(sys(N_openat, AT_FDCWD, "/dev/null", O_RDWR), "bloodbox: /dev/null");
    must(sys(N_mount, "proc", "/proc", "proc", MS_NOSUID | MS_NODEV | MS_NOEXEC, 0), "bloodbox: proc");
    long fd = sys(N_openat, AT_FDCWD, "/proc/cmdline", O_CLOEXEC);
    long n = sys(N_read, fd, cmd, sizeof cmd - 1);
    sys(N_close, fd);
    build_mode = n > 0 && find(cmd, (size_t)n, "bb.build", 8) != 0;
    engine.on = n > 0 && find(cmd, (size_t)n, "bb.docker", 9) != 0;
    loopback_up();
    if (build_mode) { workfd = (int)sys(N_openat, AT_FDCWD, "/", O_PATH | O_DIRECTORY | O_CLOEXEC); open_channel(); return; }

    /* The kernel derives 8 MiB of read-ahead for this disk. A program that touches a large file here and there, like node its own
     * binary, then loads far more than it uses. 1 MiB is as fast for whole files. Without the setting everything still works. */
    long disk = sys(N_openat, AT_FDCWD, "/dev/vda", O_CLOEXEC);
    if (disk >= 0) { sys(29 /* ioctl */, disk, 0x1262 /* BLKRASET */, 2048ul /* sectors */); sys(N_close, disk); }
    /* When a file is truncated or replaced, ext4 writes the new data out at once, so that a crash cannot leave an empty file. A disposable
     * disk is gone after a crash, and a checkpoint has the memory with it: there the data can wait like any other. */
    const char *how = n > 0 && find(cmd, (size_t)n, "bb.scratch", 10) ? "noinit_itable,noauto_da_alloc" : "noinit_itable";
    must(sys(N_mount, "/dev/vda", "/mnt", "ext4", MS_NOSUID | MS_NODEV | MS_NOATIME, how), "bloodbox: cannot mount root disk");
    sys(N_mkdirat, AT_FDCWD, "/mnt/dev", 0755); sys(N_mkdirat, AT_FDCWD, "/mnt/proc", 0555);
    sys(N_mkdirat, AT_FDCWD, "/mnt/sys", 0555); sys(N_mkdirat, AT_FDCWD, "/mnt/tmp", 01777);
    must(sys(N_mount, "/dev", "/mnt/dev", 0, 8192 /* MOVE */, 0), "bloodbox: move /dev");
    must(sys(N_mount, "/proc", "/mnt/proc", 0, 8192, 0), "bloodbox: move /proc");
    must(sys(N_chdir, "/mnt"), "bloodbox: chdir");
    must(sys(N_mount, ".", "/", 0, 8192, 0), "bloodbox: move root");
    must(sys(N_chroot, "."), "bloodbox: chroot");
    must(sys(N_chdir, "/"), "bloodbox: chdir /");
    sys(N_mount, "sys", "/sys", "sysfs", MS_NOSUID | MS_NODEV | MS_NOEXEC | 1 /* RO */, 0);
    sys(N_mount, "tmp", "/tmp", "tmpfs", MS_NOSUID | MS_NODEV, "mode=1777");
    sys(N_mkdirat, AT_FDCWD, "/dev/pts", 0755); sys(N_mkdirat, AT_FDCWD, "/dev/shm", 01777);
    sys(N_mount, "pts", "/dev/pts", "devpts", MS_NOSUID | MS_NOEXEC, "mode=620,ptmxmode=666");
    sys(N_mount, "shm", "/dev/shm", "tmpfs", MS_NOSUID | MS_NODEV, "mode=1777");
    sys(36 /* symlinkat */, "/proc/self/fd", AT_FDCWD, "/dev/fd");
    sys(36, "/proc/self/fd/0", AT_FDCWD, "/dev/stdin");
    sys(36, "/proc/self/fd/1", AT_FDCWD, "/dev/stdout");
    sys(36, "/proc/self/fd/2", AT_FDCWD, "/dev/stderr");
    sys(N_sethostname, "bloodbox", 8);
    if (sys(N_mkdirat, AT_FDCWD, "/workspace", 0755) >= 0) sys(N_fchownat, AT_FDCWD, "/workspace", UID, UID, 0);
    workfd = (int)sys(N_openat, AT_FDCWD, "/workspace", O_PATH | O_DIRECTORY | O_CLOEXEC);
    must(workfd, "bloodbox: /workspace");
    long cg = sys(430 /* fsopen */, "cgroup2", 1 /* CLOEXEC */);
    if (cg >= 0) { can_live = 1; sys(N_close, cg); }
    long pt = can_live ? sys(N_openat, AT_FDCWD, "/dev/pts/ptmx", O_PATH | O_CLOEXEC) : -1;
    if (pt >= 0) { can_pty = 1; sys(N_close, pt); }
    open_channel();
}

__attribute__((used, noreturn)) void agent_main(void)
{
    static struct bb_req q;
    static const unsigned long chld = 1ul << (17 - 1);
    sys(135 /* rt_sigprocmask */, 0 /* BLOCK */, &chld, 0, 8); /* see kill_all */
    boot();
    for (;;) {
        live_idle();
        get(&q, sizeof q);
        seq = q.seq;
        if (q.magic != BB_MAGIC || q.len > 3 * BB_MAX_PAYLOAD) die("bloodbox: protocol error");
        size_t cap = (q.len + 1 + 4095ul) & ~4095ul;
        static char small[16384] __attribute__((aligned(16)));
        char *p = cap <= sizeof small ? small : map(cap);
        if (!p) die("bloodbox: out of memory");
        get(p, q.len);
        p[q.len] = 0;
        int file = q.op == BB_READ || q.op == BB_READ_MANY || q.op == BB_WRITE || q.op == BB_EDIT;
        if (file) { sys(N_setfsgid, UID); sys(N_setfsuid, UID); }
        switch (q.op) {
        case BB_PING: reply(0, 0, 0, 0, 0, 0, 0); break;
        case BB_EXEC: do_exec(p, q.len, (long)q.a, q.b, q.c); break;
        case BB_EXEC_MANY: do_exec_many(p, q.len, (long)q.a, q.b, q.c, 0); break;
        case BB_RUN_STEPS: do_exec_many(p, q.len, (long)q.a, q.b, q.c, 1); break;
        case BB_CELL: do_cell(p, q.len, (long)q.a, q.b, q.c); break;
        case BB_CELL_CLOSE: cell_end(0, 0); reply(0, 0, 0, 0, 0, 0, 0); break;
        case BB_TERM_OPEN: do_term(p, q.len, 1); break;
        case BB_TERM_IO: do_term(p, q.len, 0); break;
        case BB_TERM_CLOSE: term_end(); reply(0, 0, 0, 0, 0, 0, 0); break;
        case BB_TCP: do_tcp(p, q.len, q.a, q.b, q.c); break;
        case BB_CONNECT: do_connect(q.a, q.b, q.c); break;
        case BB_STREAM: do_stream(p, q.len, q.a, q.b, q.c); break;
        case BB_DISCONNECT: do_disconnect(q.c); break;
        case BB_CONNECTIONS: do_connections(); break;
        case BB_TRIM: do_trim(q.a, q.b); break;
        case BB_READ: do_read(p, q.a, q.b); break;
        case BB_READ_MANY: do_read_many(p, q.len, q.a, q.b); break;
        case BB_WRITE:
            /* layout: path NUL data */
            if (q.a >= q.len || p[q.a]) { reply(-EPROTO, 0, 0, 0, 0, 0, 0); break; }
            reply((int)write_file(p, p + q.a + 1, q.len - q.a - 1, (int)q.b), 0, 0, 0, 0, 0, q.len - q.a - 1); break;
        case BB_EDIT:
            /* layout: path NUL old new */
            if (q.a >= q.len || p[q.a] || q.b > q.len - q.a - 1) { reply(-EPROTO, 0, 0, 0, 0, 0, 0); break; }
            do_edit(p, p + q.a + 1, q.b, p + q.a + 1 + q.b, q.len - q.a - 1 - q.b, (int)q.c); break;
        case BB_INFO: do_info(); break;
        case BB_SEED: {
            int e = do_seed(p, q.len, q.a, q.b);
            if (!e && engine.on == 1) { /* the first time */
                engine.on = 2;
                if ((e = engine_start())) { do_engine_log(e); break; }
            }
            reply(e, 0, 0, 0, 0, 0, BB_CAN_CAPTURE | BB_CAN_STEPS | (can_live ? BB_CAN_PROCESS | BB_CAN_CELLS | BB_CAN_JOBS : 0) | (can_pty ? BB_CAN_PTY : 0) | (can_loop ? BB_CAN_LOOPBACK : 0) | (term.on ? BB_HAS_TTY : 0) | (engine.on ? BB_IS_DOCKER : 0)); break;
        }
        case BB_PROC_START: do_proc_start(p, q.len, q.a, q.b); break;
        case BB_PROC_IO: do_proc_io(p, q.len); break;
        case BB_PROC_SIGNAL: do_proc_signal(q.a, q.b, q.c); break;
        case BB_PROC_CLOSE: { int i = live_find(q.a); if (i) live_close(i); reply(0, 0, 0, 0, 0, 0, 0); break; }
        case BB_PROC_LIST: do_proc_list(); break;
        case BB_JOB_START: do_job_start(p, q.len, q.a); break;
        case BB_JOB_POLL: case BB_JOB_STOP: case BB_JOB_PAUSE: case BB_JOB_RESUME: do_job(q.op, q.a, q.b, q.c); break;
        case BB_JOB_LIST: do_job_list(); break;
        case BB_ADVANCE: do_advance(q.a); break;
        case BB_SYNC:
            for (int i = 1; i <= BB_SLOTS; i++) if (slots[i].id) live_close(i);
            cell_end(0, 0);
            term_end();
            engine_stop();
            kill_all(0);
            sys(N_sync);
            reply(q.c ? (int)sys(N_mount, 0, "/", 0, 32 | 1 /* REMOUNT|RDONLY */, 0) : 0, 0, 0, 0, 0, 0, 0); break;
        default: reply(-ENOSYS, 0, 0, 0, 0, 0, 0);
        }
        if (file) { sys(N_setfsuid, 0); sys(N_setfsgid, 0); }
        if (p != small) unmap(p, cap);
    }
}

__asm__(".globl _start\n_start:\n mov x29, xzr\n mov x30, xzr\n mov x0, sp\n and sp, x0, #-16\n b agent_main\n");
