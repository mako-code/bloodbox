/* bloodbox command line: disposable Linux microVMs on Apple silicon. */
#include "json.h"
#include "proto.h"
#include "vmm.h"
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <mach/mach.h>
#include <mach-o/dyld.h>
#include <libproc.h>
#include <malloc/malloc.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/clonefile.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define VERSION "0.1.14"
#define CMDLINE "quiet panic=-1 rcupdate.rcu_expedited=1 random.trust_bootloader=on page_reporting.page_reporting_order=9"
#define SCRATCH " bb.scratch" /* the disk does not outlive the VM, see boot() in the agent */
#define LOG " earlycon=pl011,mmio32,0x09000000 keep_bootcon loglevel=8 ignore_loglevel"
#define MAX_LINE (64u << 20)
#define TRIM_KIB (32 << 10) /* page cache an idle guest may keep */
#define TRIM_DOCKER_KIB (384 << 10) /* the same with an engine, whose programs alone are more. Dropping them would only turn pages shared with other VMs into own ones */
#define MAX_MARKS 16
#define MAX_LEVELS 16
#define IDLE_MS 1000 /* serve: quiet time before the guest is asked to give up its page cache */
#define GRACE_MS 10000 /* beyond the command timeout: the agent itself gives up on unkillable processes after 5 s */

void fatal(const char *fmt, ...)
{
    va_list a;
    va_start(a, fmt);
    fputs("bloodbox: ", stderr); vfprintf(stderr, fmt, a); fputc('\n', stderr);
    va_end(a);
    _exit(125);
}
uint64_t now_ns(void) { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW); }

static char home[PATH_MAX];
static uint64_t t_start, t_vm, t_ready;
static struct { uint64_t mem; int cpus; long timeout; long limit; const char *disk; const char *from; bool snapshot, stats, console, checkpoints, docker; int template[CK_FDS], ntemplate, controller; bool templates, receive; } opt = {.mem = 256, .cpus = 1, .timeout = -1, .limit = -1, .controller = -1};

/* Upper bound: macOS charges a guest page twice once both the guest and this process have touched it. */
static uint64_t footprint(void)
{
    task_vm_info_data_t i;
    mach_msg_type_number_t n = TASK_VM_INFO_COUNT;
    return task_info(mach_task_self(), TASK_VM_INFO, (task_info_t)&i, &n) ? 0 : i.phys_footprint;
}

/* ---- agent calls ---- */
struct part { const void *p; size_t n; };
static uint32_t seq;
static uint8_t *rbuf;
static size_t rbuf_len;
/* One round trip. On success *out points at r->out_len + r->err_len bytes, valid until the next call. */
static bool call(uint32_t op, uint64_t a, uint64_t b, uint64_t c, const struct part *v, int nv, uint64_t wait_ms, struct bb_rsp *r, uint8_t **out)
{
    struct bb_req q = {BB_MAGIC, op, ++seq, 0, a, b, c};
    uint8_t small[2048];
    size_t len = 0;
    for (int i = 0; i < nv; i++) len += v[i].n;
    q.len = (uint32_t)len;
    if (sizeof q + len <= sizeof small) { /* one buffer, one interrupt */
        size_t w = sizeof q;
        memcpy(small, &q, sizeof q);
        for (int i = 0; i < nv; i++) { if (v[i].n) memcpy(small + w, v[i].p, v[i].n); w += v[i].n; }
        if (!chan_send(small, w)) return false;
    } else {
        if (!chan_send(&q, sizeof q)) return false;
        for (int i = 0; i < nv; i++) if (v[i].n && !chan_send(v[i].p, v[i].n)) return false;
    }
    uint64_t deadline = now_ns() + wait_ms * 1000000ull;
    if (!chan_recv(r, sizeof *r, deadline)) return false;
    size_t total = (size_t)r->out_len + r->err_len;
    if (r->magic != BB_MAGIC || r->seq != seq || total > BB_MAX_PAYLOAD + sizeof(struct bb_row)) { vm_die("guest agent protocol violation"); return false; }
    free(rbuf);
    if (!(rbuf = malloc(total + 1))) fatal("out of memory");
    rbuf_len = total;
    if (total && !chan_recv(rbuf, total, now_ns() + 30000000000ull)) return false;
    rbuf[total] = 0;
    if (out) *out = rbuf;
    return true;
}
static void need(bool ok) { if (!ok) fatal("%s", vm.why ? vm.why : "guest is gone"); }

/* strs: cwd, argv..., NAME=value..., all NUL terminated. */
static bool call_exec(uint32_t argc, uint32_t envc, const struct part *strs, int ns, struct part in, int64_t timeout, int64_t limit, struct bb_rsp *r, uint8_t **out)
{
    struct bb_exec x = {argc, envc, 0, 0};
    struct part v[8] = {{&x, sizeof x}};
    int n = 1;
    for (int i = 0; i < ns; i++) { x.strs_len += (uint32_t)strs[i].n; v[n++] = strs[i]; }
    v[n++] = in;
    return call(BB_EXEC, (uint64_t)timeout, (uint64_t)limit, 0, v, n, (uint64_t)timeout + GRACE_MS, r, out);
}
static const char SHELL[] = "/bin/sh\0-c"; /* argv[0..1] of a cmd request */
static bool call_shell(const char *cmd, int64_t timeout, int64_t limit, struct bb_rsp *r, uint8_t **out)
{
    struct part s[] = {{"", 1}, {SHELL, sizeof SHELL}, {cmd, strlen(cmd) + 1}};
    return call_exec(3, 0, s, 3, (struct part){"", 0}, timeout, limit, r, out);
}

/* ---- setup ---- */
#define DOCKER "docker" /* the image of the Docker profile. Neither goes without the other, so all its checkpoints are of this profile too */
static void name_ok(const char *n)
{
    size_t l = strlen(n);
    if (!l || l > 64 || *n == '.') fatal("bad image name");
    for (; *n; n++) if (!((*n >= 'a' && *n <= 'z') || (*n >= 'A' && *n <= 'Z') || (*n >= '0' && *n <= '9') || strchr("._-", *n))) fatal("bad image name");
}
static char *path(const char *fmt, ...)
{
    char *p, *s;
    va_list a;
    va_start(a, fmt); vasprintf(&s, fmt, a); va_end(a);
    asprintf(&p, "%s/%s", home, s);
    free(s);
    return p;
}
/* Before a VM of this image starts. */
static void profile_ok(const char *image)
{
    name_ok(image);
    if (opt.docker && strcmp(image, DOCKER)) fatal("--docker needs the image " DOCKER ", made by scripts/setup-docker.sh");
    if (!opt.docker && !strcmp(image, DOCKER)) fatal("the image " DOCKER " runs a Docker engine as guest root: use it with --docker");
    if (opt.docker && access(path("Image.docker"), R_OK)) fatal("no kernel for --docker: run scripts/setup-docker.sh");
}
static int clone_disk(const char *src, const char *dst) { return clonefile(src, dst, CLONE_NOFOLLOW); }
/* The shared base plus an empty private file for writes, unlinked at once so that no exit path leaks it. */
static void scratch_disk(struct vm_config *c, const char *src)
{
    if ((c->disk_fd[0] = open(src, O_RDONLY | O_CLOEXEC)) < 0) fatal("%s: %s", src, strerror(errno));
    int fd = ck_scratch(home);
    if (fd < 0) fatal("%s/tmp: %s", home, strerror(errno));
    cow_open(fd);
}
/* Descriptors leaked by whoever started us would be within reach of a guest escape. */
static bool wanted(int fd)
{
    for (int i = 0; i < opt.ntemplate; i++) if (opt.template[i] == fd) return true;
    return fd == opt.controller;
}
static void close_inherited(void)
{
    struct proc_fdinfo f[512];
    int n;
    do {
        n = proc_pidinfo(getpid(), PROC_PIDLISTFDS, 0, f, sizeof f) / (int)sizeof *f;
        for (int i = 0; i < n; i++) if (f[i].proc_fd > 2 && !wanted(f[i].proc_fd)) close(f[i].proc_fd);
    } while (n == 512);
}
static uint64_t can; /* what the agent now in the VM offers; one from an older checkpoint may offer less */
static bool tty; /* a terminal is open in the VM. Told by the agent after every start and restore, so it is right for any checkpoint */
static void seed(void)
{
    uint8_t s[64];
    struct timespec t;
    struct bb_rsp r;
    arc4random_buf(s, sizeof s);
    clock_gettime(CLOCK_REALTIME, &t);
    struct part p = {s, sizeof s};
    uint8_t *o;
    need(call(BB_SEED, (uint64_t)t.tv_sec, (uint64_t)t.tv_nsec, 0, &p, 1, opt.docker ? 60000 : 20000, &r, &o));
    if (r.code && opt.docker && r.out_len) { /* the end of a log, and from the guest: no control characters */
        for (uint32_t i = 0; i < r.out_len; i++) if (o[i] != '\n' && (o[i] < 32 || o[i] > 126)) o[i] = '?';
        o[r.out_len] = 0;
        fatal("the Docker engine did not start (%d):\n%s", r.code, (char *)o);
    }
    if (!r.code && !(r.value & BB_IS_DOCKER) != !opt.docker) fatal(opt.docker ? "this VM has no Docker engine" : "this VM has a Docker engine: use --docker");
    if (r.code) fatal("guest seeding failed: %d", r.code);
    can = r.value;
    tty = (can & BB_CAN_PTY) && (can & BB_HAS_TTY);
}

static int open_in(const char *dir, const char *f, int flags)
{
    char p[PATH_MAX];
    snprintf(p, sizeof p, "%s/%s", dir, f);
    int fd = open(p, flags | O_CLOEXEC, 0600);
    if (fd < 0) fatal("%s: %s", p, strerror(errno));
    return fd;
}
static void restore_dir(const struct vm_config *c, const char *dir)
{
    int s = open_in(dir, "state", O_RDONLY), m = open_in(dir, "ram", O_RDONLY);
    vm_restore(c, s, m, NULL, 0, 0);
    close(s); close(m);
}

/* ---- templates ----
 * The files of a snapshot that never had a name, passed as descriptors. The last bytes of the state say which files belong
 * together, so that a wrong, missing or swapped one is noticed before anything starts. */
struct seal { char magic[8]; uint64_t n; struct { uint64_t dev, ino, size; } file[CK_FDS]; };
#define SEAL_MAGIC "BBTMPL1"
static bool seal_of(const int *fd, int n, struct seal *t) /* the state file itself, whose size still changes, has size 0 */
{
    struct stat s;
    *t = (struct seal){.magic = SEAL_MAGIC, .n = (uint64_t)n};
    for (int i = 0; i < n; i++) {
        if (fstat(fd[i], &s)) return false;
        t->file[i].dev = (uint64_t)s.st_dev; t->file[i].ino = s.st_ino; t->file[i].size = i ? (uint64_t)s.st_size : 0;
    }
    return true;
}
static bool from_template; /* also after opt.ntemplate has gone back to 0 */
static void check_template(void)
{
    struct seal want, got;
    struct stat s;
    for (int i = 0; i < opt.ntemplate; i++) {
        int fd = opt.template[i], fl = fcntl(fd, F_GETFL);
        if (fl < 0 || fstat(fd, &s) || !S_ISREG(s.st_mode)) fatal("--from-template: descriptor %d is not an open file", fd);
        if ((fl & O_ACCMODE) != O_RDONLY) fatal("--from-template: descriptor %d is not read-only", fd);
        fcntl(fd, F_SETFD, FD_CLOEXEC);
    }
    if (fstat(opt.template[0], &s) || s.st_size < (off_t)sizeof got || pread(opt.template[0], &got, sizeof got, s.st_size - (off_t)sizeof got) != (ssize_t)sizeof got ||
        !seal_of(opt.template, opt.ntemplate, &want) || memcmp(&got, &want, sizeof got)) fatal("--from-template: these are not the files of one template, complete and in order");
    const char *why = vm_check(opt.template[0]);
    if (why) fatal("--from-template: %s", why);
    from_template = true;
}

static char *cmdline(const char *more)
{
    char *s;
    asprintf(&s, "%s%s%s%s", CMDLINE, opt.console ? LOG : "", opt.docker ? " bb.docker" : "", more);
    return s;
}
static void start(const char *image)
{
    struct vm_config c = {.kernel = path(opt.docker ? "Image.docker" : "Image"), .initrd = path("initramfs.cpio"), .mem = opt.mem << 20, .cpus = opt.cpus,
        .disk_fd = {-1, -1}, .durable = opt.disk != NULL, .lockdown = true, .sandbox = path("sandbox"), .console = opt.console,
        .cmdline = cmdline(opt.disk ? "" : SCRATCH)};
    profile_ok(image);
    if (opt.snapshot) {
        char *dir = path("snapshots/%s", image), *d = path("snapshots/%s/disk.img", image);
        if (access(d, R_OK)) fatal("no snapshot for %s: run `bloodbox snapshot %s`", image, image);
        scratch_disk(&c, d);
        restore_dir(&c, dir);
    } else if (opt.from || opt.ntemplate) {
        int fd[CK_FDS], n = opt.ntemplate, e = 0, blocks;
        if (n) memcpy(fd, opt.template, sizeof fd); else e = ck_open(home, image, opt.from, fd, &n);
        if (e) fatal("checkpoint %s of %s: %s", opt.from, image, strerror(e));
        if ((blocks = ck_scratch(home)) < 0) fatal("%s/tmp: %s", home, strerror(errno));
        cow_open(blocks);
        c.disk_fd[0] = fd[2];
        vm_restore(&c, fd[0], fd[1], fd + 3, n - 3, opt.ntemplate ? sizeof(struct seal) : 0);
        for (int i = 0; i < n && !opt.ntemplate; i++) if (i != 2) close(fd[i]);
        if (opt.ntemplate && (c.disk_fd[0] = vm.cfg.disk_fd[0] = fcntl(fd[2], F_DUPFD_CLOEXEC, 3)) < 0) fatal("%s", strerror(errno)); /* a template stays open for rewind */
    } else {
        char *img = path("images/%s.img", image);
        if (access(img, R_OK)) fatal("unknown image %s: run %s or `bloodbox images`", image, opt.docker ? "scripts/setup-docker.sh" : "scripts/setup.sh");
        if (opt.disk) {
            if (access(opt.disk, F_OK) && clone_disk(img, opt.disk)) fatal("%s: %s (must be on the same APFS volume as the images)", opt.disk, strerror(errno));
            c.disk_fd[0] = open(opt.disk, O_RDWR | O_CLOEXEC | O_NOFOLLOW);
            if (c.disk_fd[0] < 0) fatal("%s: %s", opt.disk, strerror(errno));
            if (flock(c.disk_fd[0], LOCK_EX | LOCK_NB)) fatal("%s is in use by another VM", opt.disk);
        } else scratch_disk(&c, img);
        vm_boot(&c);
    }
    t_vm = now_ns();
    if (opt.snapshot || opt.from || opt.ntemplate) vm_sealed(); /* the programs of a restored guest go on at once */
    vm_start();
    seed();
    vm_sealed();
    malloc_zone_pressure_relief(NULL, 0); /* compiling the sandbox profile leaves megabytes of free heap */
    t_ready = now_ns();
}
static void finish(void)
{
    if (opt.disk && !vm.dead) {
        struct bb_rsp r;
        call(BB_SYNC, 0, 0, 1, NULL, 0, opt.docker ? 45000 : 30000, &r, NULL);
        fcntl(vm.cfg.disk_fd[0], F_FULLFSYNC);
    }
    if (opt.stats)
        fprintf(stderr, "{\"setup_us\":%llu,\"ready_us\":%llu,\"total_us\":%llu,\"footprint_bytes\":%llu,\"vm_exits\":%llu}\n",
            (t_vm - t_start) / 1000, (t_ready - t_start) / 1000, (now_ns() - t_start) / 1000, footprint(), vm.exits);
}

/* ---- run ---- */
static void out_all(int fd, const uint8_t *p, size_t n)
{
    while (n) { ssize_t w = write(fd, p, n); if (w < 0 && errno == EINTR) continue; if (w <= 0) return; p += w; n -= (size_t)w; }
}
static int cmd_run(const char *image, const char *script)
{
    struct bb_rsp r;
    uint8_t *o;
    long t = opt.timeout < 0 ? 600000 : opt.timeout, l = opt.limit < 0 ? BB_MAX_PAYLOAD / 2 : opt.limit;
    start(image);
    need(call_shell(script, t, l, &r, &o));
    if (r.code < 0) fatal("exec failed in guest: errno %d", -r.code);
    out_all(1, o, r.out_len);
    out_all(2, o + r.out_len, r.err_len);
    if (r.flags & BB_TIMED_OUT) fprintf(stderr, "bloodbox: timed out after %ld ms\n", t);
    if (r.flags & (BB_OUT_TRUNC | BB_ERR_TRUNC)) fprintf(stderr, "bloodbox: output truncated at %ld bytes per stream\n", l);
    finish();
    return r.code;
}

/* ---- serve ---- */
static const char *guest_err(int code) { return bb_error(-code); }
static struct buf ob;
static void fail(const char *msg, int code)
{
    b_lit(&ob, "\"ok\":false,\"error\":"); b_str(&ob, msg, strlen(msg));
    if (code) { b_lit(&ob, ",\"errno\":"); b_int(&ob, -(int64_t)code); }
}
static int64_t intarg(struct jobj *o, const char *k, int64_t def, int64_t lo, int64_t hi, const char **err)
{
    struct jval *v = json_get(o, k);
    if (!v) return def;
    if (v->type != J_NUM || v->num < lo || v->num > hi) { *err = k; return def; }
    return v->num;
}
static bool boolarg(struct jobj *o, const char *k) { struct jval *v = json_get(o, k); return v && v->type == J_BOOL && v->num; }
/* Like boolarg, but a value of any other type is an error instead of false. */
static bool flag(struct jobj *o, const char *k, const char **err)
{
    struct jval *v = json_get(o, k);
    if (v && v->type != J_BOOL) *err = "base64 and stdin_base64 must be booleans";
    return v && v->type == J_BOOL && v->num;
}
static struct jval *strarg(struct jobj *o, const char *k, const char *alt)
{
    struct jval *v = json_get(o, k);
    if (!v && alt) v = json_get(o, alt);
    return v && v->type == J_STR ? v : NULL;
}

/* ---- commands ----
 * What exec takes, and each step of exec_many: checked, and as strings for the agent (cwd, argv..., NAME=value...). */
struct command { uint32_t argc, envc, strs_len; int n; struct part strs[4], in; };
static const char *command(struct jobj *o, struct command *c, size_t max_cmd, size_t max_in)
{
    struct jval *cmd = json_get(o, "cmd"), *argv = json_get(o, "argv"), *env = json_get(o, "env"), *cwd = json_get(o, "cwd"), *in = json_get(o, "stdin");
    const char *e = NULL;
    static char m[64];
    bool in64 = flag(o, "stdin_base64", &e);
    if (e) return e;
    if (!cmd == !argv) return "exec needs exactly one of cmd or argv";
    if (cmd && (cmd->type != J_STR || memchr(cmd->s, 0, cmd->len))) return "cmd must be a string without NUL";
    if (cmd && cmd->len > max_cmd) { snprintf(m, sizeof m, "cmd longer than %zu bytes", max_cmd); return m; }
    if (argv && (argv->type != J_ARR || !argv->num || !argv->s[0])) return "argv must be a non-empty array of strings naming a program";
    if (argv && argv->num > BB_MAX_ARGS) return "too many arguments";
    if (env && env->type != J_OBJ) return "env must be an object of strings";
    if (env && env->num > BB_MAX_ENV) return "too many environment variables";
    if (cwd && (cwd->type != J_STR || memchr(cwd->s, 0, cwd->len) || cwd->len > 4095)) return "bad cwd";
    if (cwd && cwd->s[0] == '/') return "cwd must be relative to /workspace";
    if (in && in->type != J_STR) return "stdin must be a string";
    if (in64 && !in) return "stdin_base64 without stdin";
    if (in64 && !b64_decode(in->s, &in->len)) return "invalid base64 in stdin";
    if (in && in->len > max_in) { snprintf(m, sizeof m, "stdin larger than %zu KiB", max_in >> 10); return m; }
    if ((argv ? argv->len : 0) + (env ? env->len : 0) > 2u << 20) return "argv and env larger than 2 MiB";
    *c = (struct command){.argc = cmd ? 3 : (uint32_t)argv->num, .envc = env ? (uint32_t)env->num : 0, .in = {in ? in->s : "", in ? in->len : 0}};
    c->strs[c->n++] = cwd ? (struct part){cwd->s, cwd->len + 1} : (struct part){"", 1};
    if (cmd) { c->strs[c->n++] = (struct part){SHELL, sizeof SHELL}; c->strs[c->n++] = (struct part){cmd->s, cmd->len + 1}; }
    else c->strs[c->n++] = (struct part){argv->s, argv->len};
    if (env && env->num) c->strs[c->n++] = (struct part){env->s, env->len};
    for (int i = 0; i < c->n; i++) c->strs_len += (uint32_t)c->strs[i].n;
    return NULL;
}

/* Which part of longer output to keep: -1 when not asked, -2 when it is none of the three. */
static int capture_arg(struct jobj *o)
{
    static const char *const modes[] = {"head", "tail", "head_tail"};
    struct jval *v = json_get(o, "capture");
    if (!v) return -1;
    for (int i = 0; i < 3; i++) if (v->type == J_STR && v->len == strlen(modes[i]) && !strcmp(v->s, modes[i])) return i;
    return -2;
}
static const char BAD_CAPTURE[] = "capture must be head, tail or head_tail";
static void key(const char *name, const char *suffix) { b_lit(&ob, ",\""); b_add(&ob, name, strlen(name)); b_add(&ob, suffix, strlen(suffix)); b_lit(&ob, "\":"); }
static void bool_json(const char *name, bool v) { key(name, ""); b_lit(&ob, v ? "true" : "false"); }
static bool forged(void) { vm_die("guest agent protocol violation"); return false; }
static void cut_json(const char *name, uint32_t n, uint64_t total, int64_t split)
{
    if (total > n) { key(name, "_total_bytes"); b_int(&ob, (int64_t)total); }
    if (total > n && split >= 0) { key(name, "_split"); b_int(&ob, split); }
}
static void capture_json(const char *name, const uint8_t *p, uint32_t n, uint64_t total, bool b64, int64_t split)
{
    key(name, ""); if (b64) b_b64(&ob, p, n); else b_str(&ob, p, n);
    key(name, "_bytes"); b_int(&ob, n);
    key(name, "_truncated"); b_lit(&ob, total > n ? "true" : "false");
    cut_json(name, n, total, split);
}
/* What the guest claims about one command, with room for the output that has arrived. */
static bool row_ok(const struct bb_row *w, size_t out_room, size_t err_room, int64_t limit, bool cell)
{
    bool cut = w->flags & BB_OUT_TRUNC, err_cut = w->flags & BB_ERR_TRUNC;
    return w->code <= 255 && (w->flags & ~(cell ? BB_RESIDENT : 0)) <= 7 && !((w->flags & BB_TIMED_OUT) && (w->flags & BB_RESIDENT)) && w->out_len <= out_room && w->err_len <= err_room && w->out_len <= limit && w->err_len <= limit &&
        w->out_total >= w->out_len && w->err_total >= w->err_len && cut == (w->out_total != w->out_len) && err_cut == (w->err_total != w->err_len) &&
        !(cut && w->out_len != limit) && !(err_cut && w->err_len != limit) && w->out_total <= INT64_MAX && w->err_total <= INT64_MAX && w->elapsed_us <= INT64_MAX &&
        !((w->flags & BB_TIMED_OUT) && w->code != 124);
}

/* ---- checkpoints ----
 * A mark is volatile and lives in this process: guest memory and the map of disk blocks, both shared copy-on-write with
 * the running VM. A snapshot is the same content as files in a directory. Restoring replaces the VM inside this process.
 * What is captured is exactly the guest kernel, its memory (with /tmp, and live processes with their pipes) and
 * the disk. Between requests no other command is running. Memory and disk must be from the same instant: the VM stays paused until both are safe. */
static struct mark { char name[CK_NAME]; struct vm_image image; int base; } marks[MAX_MARKS];
/* Savepoints: a stack of marks without names, which only its newest end can be taken off. It is nowhere but here, so a snapshot or a template
 * does not know of it. As long as there is a level, nothing may put the VM into a state from before it, except for going back to it. */
static struct level { int64_t ticket; struct mark at; } levels[MAX_LEVELS];
static int depth;
static int64_t tickets; /* handed out so far. No rewind or restore changes that */
static char restored[CK_NAME]; /* the named snapshot this VM last came from */

static struct mark *find_mark(const char *n) { for (int i = 0; i < MAX_MARKS; i++) if (!strcmp(marks[i].name, n)) return &marks[i]; return NULL; }
static void drop_fds(int *fd, int n) { while (n--) close(fd[n]); }

static int keep(struct mark *m, int as)
{
    int e = 0;
    if (!vm_pause()) return EIO;
    if ((m->base = fcntl(vm.cfg.disk_fd[0], F_DUPFD_CLOEXEC, 3)) < 0) e = errno;
    else if ((e = vm_keep(&m->image, as))) close(m->base);
    vm_resume();
    return e;
}
/* To the image, which is used up when it is a level, or when that is NULL to the n files of a snapshot. On error before the switch the running VM and
 * the image are untouched. Once the old VM is gone, every failure ends the process: there is never a VM with a part of its state. */
static const char *switch_to(struct vm_image *image, int disk, const int *fd, int n, size_t extra)
{
    int base;
    const char *why = image ? NULL : vm_check(fd[0]);
    if (why) return why;
    if (!image && !cow_room(n - 3)) return "too many snapshots are in use by marks";
    if ((base = fcntl(disk, F_DUPFD_CLOEXEC, 3)) < 0) return strerror(errno);
    if (!vm_pause()) { close(base); return "guest is gone"; }
    vm_teardown(image && image->level);
    struct vm_config c = vm.cfg;
    close(c.disk_fd[0]);
    c.disk_fd[0] = base; c.lockdown = false; /* already in force */
    if (image) vm_rewind(&c, image); else vm_restore(&c, fd[0], fd[1], fd + 3, n - 3, extra);
    vm_start();
    seed(); /* fresh entropy and the current time before any command */
    return NULL;
}
/* Everything as files: a named snapshot, or without a name a template for the controller. *files: how many there are. */
static int snapshot(const char *name, int *files)
{
    int in[1 + COW_FILES] = {vm.cfg.disk_fd[0]}, clones, fd[CK_FDS], n = CK_FDS, e;
    uint8_t *map = NULL;
    size_t len = 0;
    if (!vm_pause()) return EIO;
    bool move = cow_plan(in + 1, &clones);
    if ((e = broker_call(name ? CK_CREATE : CK_TEMPLATE, name, in, 1 + clones, fd, &n))) { vm_resume(); return e; }
    struct cow_holes *holes = clones ? cow_holes(clones, fd + 2) : NULL; /* before the size of the files is sealed */
    if (!(e = cow_export(clones, clones ? -1 : fd[2], &map, &len))) e = vm_save(fd[0], fd[1], map, len, name != NULL);
    if (!e && move) cow_import(map, len, &fd[name ? 2 : 3], 1); /* on failure nothing changes. Of a template this is the read-only one */
    free(map);
    if (!e && !name) {
        int part[CK_FDS] = {fd[0], fd[1], in[0]}, k = 3;
        struct seal t;
        struct stat s;
        for (int i = clones ? 2 : 3; i < n; i++) part[k++] = fd[i];
        if (!seal_of(part, k, &t) || fstat(fd[0], &s)) e = errno;
        else { errno = 0; if (pwrite(fd[0], &t, sizeof t, s.st_size) != (ssize_t)sizeof t) e = errno ? errno : ENOSPC; }
        *files = k;
    }
    if (clones) { /* also after an error: the file has been cloned */
        int fresh, one = 1;
        if (!broker_call(CK_SCRATCH, NULL, NULL, 0, &fresh, &one)) cow_switch(fresh);
    }
    vm_resume();
    if (clones) { int x = cow_cut(holes, fd + 2); if (!e) e = x; } /* nobody has the files yet */
    if (name && !e && (fsync(fd[0]) || fsync(fd[1]))) e = errno;
    drop_fds(fd, n);
    int f = broker_call(e ? CK_ABORT : name ? CK_COMMIT : CK_SEND, name, NULL, 0, NULL, NULL);
    return e ? e : f;
}
static const char *unknown(const struct jobj *o, const char *const *may, size_t n);
/* Open a level, or take the newest one off: rollback with going back to it, release without. Returns false once the VM is gone. */
static bool savepoint(struct jobj *o, const char *op)
{
    static const char *const fields[] = {"op", "id", "ticket"};
    bool open = !strcmp(op, "savepoint"), back = !strcmp(op, "rollback");
    struct level *l = &levels[open ? depth : depth ? depth - 1 : 0];
    struct jval *v = json_get(o, "ticket");
    int64_t t0 = (int64_t)now_ns(), ticket;
    if (!opt.checkpoints) { fail("start serve with --checkpoints to use this", 0); return true; }
    if (unknown(o, fields, open ? 2 : 3)) { fail(open ? "savepoint has no fields" : back ? "rollback has only ticket" : "release has only ticket", 0); return true; }
    if (open) {
        if (depth == MAX_LEVELS) { fail("too many savepoints, 16 are open", 0); return true; }
        if (tickets == INT32_MAX) { fail("no savepoint tickets left in this session", 0); return true; }
        int e = keep(&l->at, AS_LEVEL);
        if (e) { if (vm.dead) return false; fail(strerror(e), 0); return true; }
        l->ticket = ticket = ++tickets;
        depth++;
        pthread_mutex_lock(&vm.mu); cow_same(true); pthread_mutex_unlock(&vm.mu);
    } else {
        if (!v || v->type != J_NUM || v->num < 1 || v->num > INT32_MAX) { fail("ticket must be an integer from 1 to 2147483647", 0); return true; }
        if (!depth || v->num != l->ticket) { fail("not the ticket of the newest savepoint", 0); return true; }
        ticket = l->ticket;
        const char *why = back ? switch_to(&l->at.image, l->at.base, NULL, 0, 0) : NULL;
        if (vm.dead) return false;
        if (why) { fail(why, 0); return true; } /* nothing has changed, and the level is still there */
        vm_drop(&l->at.image); close(l->at.base);
        *l = (struct level){0};
        if (!--depth) { pthread_mutex_lock(&vm.mu); cow_same(false); pthread_mutex_unlock(&vm.mu); }
    }
    b_lit(&ob, "\"ok\":true,\"ticket\":"); b_int(&ob, ticket);
    key("savepoint_depth", ""); b_int(&ob, depth);
    if (back) { key("rewind_us", ""); b_int(&ob, ((int64_t)now_ns() - t0) / 1000); }
    return true;
}
static bool template(struct jobj *o)
{
    int n = 0, e;
    if (!opt.templates) { fail("templates need serve --checkpoints and a socket in BLOODBOX_TEMPLATE_CHAN_FD", 0); return true; }
    if (json_get(o, "name")) { fail("a template has no name", 0); return true; }
    e = snapshot(NULL, &n);
    if (vm.dead) return false;
    if (e) fail(e == ENOBUFS || e == EAGAIN ? "the template socket is full, receive the earlier ones first" : e == EPIPE || e == ECONNRESET || e == ECONNREFUSED || e == ENOTCONN || e == EDESTADDRREQ ? "the template socket is closed" : strerror(e), 0);
    else { b_lit(&ob, "\"ok\":true,\"fd_count\":"); b_int(&ob, n); }
    return true;
}
static void checkpoint(const char *op, struct jval *arg)
{
    bool durable = !strcmp(op, "snapshot") || !strcmp(op, "restore") || !strcmp(op, "delete");
    const char *name = arg && arg->type == J_STR ? arg->s : "mark", *why = NULL;
    int fd[CK_FDS], e;
    uint64_t t0 = now_ns();
    if (!opt.checkpoints) { fail("start serve with --checkpoints to use this", 0); return; }
    if ((durable && !arg) || (arg && (arg->type != J_STR || memchr(arg->s, 0, arg->len) || !ck_name_ok(arg->s)))) { fail("expected a name of 1-48 letters, digits, _ or -", 0); return; }
    if (depth && strcmp(op, "snapshot") && strcmp(op, "delete")) { fail("savepoints are open: until they are released or rolled back mark, rewind, unmark and restore are not possible", -16); return; }
    struct mark *m = find_mark(name);
    if (!strcmp(op, "mark")) {
        struct mark *slot = find_mark("");
        if (m) { fail("a mark already exists, unmark it first", 0); return; }
        if (!slot) { fail("too many marks", 0); return; }
        if ((e = keep(slot, AS_MARK))) why = strerror(e); else snprintf(slot->name, CK_NAME, "%s", name);
    } else if (!strcmp(op, "unmark")) {
        if (!m) { fail("no such mark", 0); return; }
        vm_drop(&m->image);
        close(m->base);
        m->name[0] = 0;
    } else if (!strcmp(op, "rewind") && m) {
        why = switch_to(&m->image, m->base, NULL, 0, 0);
    } else if (!strcmp(op, "snapshot")) {
        e = snapshot(name, NULL);
        if (vm.dead) return;
        if (e) why = e == EEXIST ? "snapshot exists, choose another name" : strerror(e);
    } else if (!strcmp(op, "delete")) {
        if ((e = broker_call(CK_DELETE, name, NULL, 0, NULL, NULL))) why = e == ENOENT ? "no such snapshot" : strerror(e);
    } else if (!strcmp(op, "rewind") && !arg && !*restored && opt.ntemplate) { /* to the template this VM came from */
        why = switch_to(NULL, opt.template[2], opt.template, opt.ntemplate, sizeof(struct seal));
    } else { /* restore, or rewind to the snapshot this VM came from */
        if (!strcmp(op, "rewind")) {
            if (arg || !*restored) { fail("no such mark", 0); return; }
            name = restored;
        }
        int n = CK_FDS;
        if ((e = broker_call(CK_OPEN, name, NULL, 0, fd, &n))) why = e == ENOENT ? "no such snapshot" : strerror(e);
        else {
            why = switch_to(NULL, fd[2], fd, n, 0);
            drop_fds(fd, n);
            if (!why && name != restored) {
                snprintf(restored, sizeof restored, "%s", name);
                while (opt.ntemplate) close(opt.template[--opt.ntemplate]); /* no longer where this VM came from */
            }
        }
    }
    if (why) { fail(why, 0); return; }
    b_lit(&ob, "\"ok\":true");
    if (!strcmp(op, "rewind")) { key("elapsed_us", ""); b_int(&ob, (int64_t)((now_ns() - t0) / 1000)); }
}

/* Many whole files in one guest round trip. Results keep the order of paths; one failure does not affect others. */
static bool read_many(struct jobj *o)
{
    struct jval *p = json_get(o, "paths");
    struct bb_rsp r;
    uint8_t *d;
    const char *bad = NULL;
    int64_t limit = intarg(o, "limit", 16384, 0, BB_MAX_PAYLOAD, &bad);
    bool b64 = flag(o, "base64", &bad), all = true;
    if (bad) { fail("limit out of range or base64 not a boolean", 0); return true; }
    if (!p || p->type != J_ARR || p->num < 1 || p->num > BB_MAX_FILES) { fail("paths must be an array of 1-128 strings", 0); return true; }
    size_t len = p->len;
    for (const char *s = p->s; s < p->s + len; s += strlen(s) + 1)
        if (!*s || *s == '/' || strlen(s) > 4095) { fail("each path must be relative to /workspace", 0); return true; }
    struct part x = {p->s, len};
    if (!call(BB_READ_MANY, (uint64_t)p->num, (uint64_t)limit, 0, &x, 1, 60000, &r, &d)) return false;
    if (r.code) { fail(guest_err(r.code), r.code); return true; }
    struct buf list = {0};
    const uint8_t *at = d, *end = d + r.out_len;
    const char *s = p->s;
    for (int64_t i = 0; i < p->num; i++, s += strlen(s) + 1) {
        struct bb_file f;
        if ((size_t)(end - at) < sizeof f) { vm_die("guest agent protocol violation"); break; }
        memcpy(&f, at, sizeof f); at += sizeof f;
        if (f.len > (size_t)(end - at)) { vm_die("guest agent protocol violation"); break; }
        b_lit(&list, i ? ",{\"path\":" : "{\"path\":"); b_str(&list, s, strlen(s));
        if (f.code) { all = false; b_lit(&list, ",\"error\":"); b_str(&list, guest_err(f.code), strlen(guest_err(f.code))); b_lit(&list, ",\"errno\":"); b_int(&list, -(int64_t)f.code); }
        else {
            b_lit(&list, ",\"stdout\":");
            if (b64) b_b64(&list, at, f.len); else b_str(&list, at, f.len);
            b_lit(&list, ",\"size\":"); b_int(&list, (int64_t)f.size);
            b_lit(&list, f.size > f.len ? ",\"truncated\":true" : ",\"truncated\":false");
            if (!b64 && !utf8_ok(at, f.len)) b_lit(&list, ",\"lossy\":true");
        }
        b_lit(&list, "}");
        at += f.len;
    }
    if (!vm.dead) { b_lit(&ob, all ? "\"ok\":true,\"files\":[" : "\"ok\":false,\"files\":["); b_add(&ob, list.p, list.n); b_lit(&ob, "]"); }
    free(list.p);
    return !vm.dead;
}

/* ---- exec_many and run_steps ----
 * One request, one trip into the guest. run_steps differs only in that each step names its op, which may also be read or write. */
static const char *step_error(bool mixed, int64_t i, const char *why)
{
    static char m[160];
    snprintf(m, sizeof m, "%s[%lld]: %s", mixed ? "steps" : "commands", (long long)i, why);
    return m;
}
/* path: beneath /workspace even before the guest resolves it. */
static bool climbs(const char *p)
{
    for (; p; p = strchr(p, '/') ? strchr(p, '/') + 1 : NULL) if (!strncmp(p, "..", 2) && (!p[2] || p[2] == '/')) return true;
    return false;
}
/* A field that is not in the list, or else NULL. */
static const char *unknown(const struct jobj *o, const char *const *may, size_t n)
{
    for (int i = 0; i < o->n; i++) {
        size_t k = 0;
        while (k < n && strcmp(o->key[i], may[k])) k++;
        if (k == n) return o->key[i];
    }
    return NULL;
}
/* ---- cells ---- */
static const char OLD_CELLS[] = "interpreter cells need an updated guest agent and a fresh snapshot";
static uint32_t language(const struct jval *v) /* 0: none of them */
{
    for (uint32_t l = BB_SHELL; v && v->type == J_STR && l <= BB_JAVASCRIPT; l++) if (v->len == strlen(bb_language(l)) && !strcmp(v->s, bb_language(l))) return l;
    return 0;
}
/* source and forked of a cell. */
static const char *cell(struct jobj *o, uint32_t lang, struct part *src, bool *forked)
{
    struct jval *s = json_get(o, "source"), *f = json_get(o, "forked");
    if (!s || s->type != J_STR) return "a cell needs source as a string";
    if (s->len > BB_MAX_SOURCE) return "source larger than 1024 KiB";
    if (lang == BB_SHELL && memchr(s->s, 0, s->len)) return "shell source must not contain NUL";
    if (f && f->type != J_BOOL) return "forked must be a boolean";
    if (f && f->num && lang == BB_JAVASCRIPT) return "forked is for shell and python";
    *src = (struct part){s->s, s->len};
    *forked = f && f->num;
    return NULL;
}
/* A read or write step, in the form of a command. */
static const char *file_step(struct jobj *o, uint32_t op, struct command *c, uint64_t *offset)
{
    struct jval *p = json_get(o, "path"), *data = json_get(o, "data");
    const char *e = NULL;
    *offset = (uint64_t)intarg(o, "offset", 0, 0, INT64_MAX, &e);
    if (e) return "offset must be an integer from 0";
    if (!p || p->type != J_STR || !p->len) return "path must be a non-empty string";
    if (memchr(p->s, 0, p->len) || p->len > 4095) return "bad path";
    if (p->s[0] == '/' || climbs(p->s)) return "path must be relative to /workspace and not contain ..";
    *c = (struct command){.envc = op, .n = 1, .strs = {{p->s, p->len + 1}}, .strs_len = (uint32_t)p->len + 1, .in = {offset, sizeof *offset}};
    if (op == BB_READ) return NULL;
    bool b64 = flag(o, "base64", &e);
    if (e) return "base64 must be a boolean";
    if (!data || data->type != J_STR) return "write needs data as a string";
    if (b64 && !b64_decode(data->s, &data->len)) return "invalid base64 in data";
    c->in = (struct part){data->s, data->len};
    return NULL;
}
/* Everything that can be wrong with a group is found here, before anything runs. kind: BB_EXEC, BB_READ, BB_WRITE, BB_CELL or BB_CELL_CLOSE for each step. */
static const char *group(struct jval *list, bool mixed, struct buf *b, int64_t *count, uint8_t *kind)
{
    static const char *const known[] = {"op", "cmd", "argv", "env", "cwd", "stdin", "stdin_base64"}, *const reads[] = {"op", "path", "offset"}, *const writes[] = {"op", "path", "data", "base64"}, *const cells[] = {"op", "source", "forked"};
    static struct jobj o;
    const char *e, *shape = mixed ? "steps must be an array of 1-128 objects" : "commands must be an array of 1-128 objects";
    bool done;
    if (!list || list->type != J_LIST) return shape;
    for (*count = 0; ; ++*count) {
        struct command c;
        uint64_t offset;
        if ((e = json_next(list, &o, &done))) return step_error(mixed, *count, e);
        if (done) return *count ? NULL : shape;
        if (*count == BB_MAX_STEPS) return shape;
        uint32_t op = BB_EXEC, lang = 0;
        bool forked = false;
        if (mixed) {
            struct jval *v = strarg(&o, "op", NULL);
            if (!v || strlen(v->s) != v->len) return step_error(mixed, *count, "each step needs an op");
            op = !strcmp(v->s, "exec") ? BB_EXEC : !strcmp(v->s, "read") ? BB_READ : !strcmp(v->s, "write") ? BB_WRITE : !strcmp(v->s, "cell_close") ? BB_CELL_CLOSE : (lang = language(v)) ? BB_CELL : 0;
            if (!op) return step_error(mixed, *count, "op must be exec, read, write, shell, python, javascript or cell_close");
            if ((op == BB_CELL || op == BB_CELL_CLOSE) && !(can & BB_CAN_CELLS)) return step_error(mixed, *count, OLD_CELLS);
        }
        kind[*count] = (uint8_t)op;
        if (op == BB_READ ? unknown(&o, reads, 3) : op == BB_WRITE ? unknown(&o, writes, 4) : op == BB_CELL ? unknown(&o, cells, lang == BB_JAVASCRIPT ? 2 : 3) : op == BB_CELL_CLOSE ? unknown(&o, cells, 1) : unknown(&o, known + !mixed, 6 + (size_t)mixed))
            return step_error(mixed, *count, op == BB_READ ? "read has only path and offset" : op == BB_WRITE ? "write has only path, data and base64" : op == BB_CELL ? lang == BB_JAVASCRIPT ? "javascript has only source" : "a cell has only source and forked" :
                op == BB_CELL_CLOSE ? "cell_close has no fields" : "a command has only cmd or argv, env, cwd, stdin and stdin_base64");
        if (op == BB_CELL || op == BB_CELL_CLOSE) {
            c = (struct command){.envc = op, .n = 1, .strs = {{"", 1}}, .strs_len = 1};
            if (op == BB_CELL && (e = cell(&o, lang, &c.in, &forked))) return step_error(mixed, *count, e);
            if (op == BB_CELL) c.envc |= lang << 8 | (uint32_t)forked << 16;
        } else if ((e = op == BB_EXEC ? command(&o, &c, 65535, BB_GROUP_MAX) : file_step(&o, op, &c, &offset))) return step_error(mixed, *count, e);
        if (climbs(c.strs[0].p)) return step_error(mixed, *count, "cwd must not contain ..");
        struct bb_exec x = {c.argc, c.envc, c.strs_len, (uint32_t)c.in.n};
        if (b->n + sizeof x + c.strs_len + c.in.n > BB_GROUP_MAX) return mixed ? "commands, environments, stdin, paths, data and sources of a group are limited to 256 KiB together" : "commands, environments and stdin of a group are limited to 256 KiB together";
        b_add(b, &x, sizeof x);
        for (int i = 0; i < c.n; i++) b_add(b, c.strs[i].p, c.strs[i].n);
        b_add(b, c.in.p, c.in.n);
    }
}
/* The reply comes from the guest: every size, count and reason to stop is checked. */
static bool rows_json(const struct bb_rsp *r, const uint8_t *d, const uint8_t *kind, int64_t steps, int64_t limit, bool stop, int capture, bool b64)
{
    const uint8_t *at = d, *end = d + r->out_len, *err = end, *err_end = end + r->err_len;
    uint32_t status = 0;
    bool late = false, expired = r->flags == BB_TIMED_OUT;
    if (r->value > (uint64_t)steps || (r->flags && !expired)) return false;
    for (uint64_t i = 0; i < r->value; i++) {
        struct bb_row w;
        if ((size_t)(end - at) < sizeof w) return false;
        memcpy(&w, at, sizeof w); at += sizeof w;
        late = w.flags & BB_TIMED_OUT;
        if (!row_ok(&w, (size_t)(end - at), (size_t)(err_end - err), limit, kind[i] == BB_CELL) || ((late || (w.code && stop)) && i + 1 != r->value)) return false;
        bool file = kind[i] == BB_READ || kind[i] == BB_WRITE;
        if (kind[i] == BB_CELL_CLOSE && (w.code || w.out_total || w.err_total)) return false;
        if (file && (w.code ? w.out_len || w.out_total : w.err_len || w.err_total || (kind[i] == BB_WRITE && w.out_total))) return false;
        if (!status) status = w.code;
        int64_t split = capture == BB_HEAD_TAIL && !file ? limit / 2 : -1;
        b_lit(&ob, i ? ",{\"ok\":" : "{\"ok\":"); b_lit(&ob, w.code ? "false" : "true");
        b_lit(&ob, ",\"code\":"); b_int(&ob, w.code);
        b_lit(&ob, ",\"elapsed_us\":"); b_int(&ob, (int64_t)w.elapsed_us);
        b_lit(&ob, late ? ",\"timed_out\":true" : ",\"timed_out\":false");
        capture_json("stdout", at, w.out_len, w.out_total, b64, split);
        capture_json("stderr", err, w.err_len, w.err_total, b64, split);
        if (kind[i] == BB_CELL || kind[i] == BB_CELL_CLOSE) bool_json("running", w.flags & BB_RESIDENT);
        b_lit(&ob, "}");
        at += w.out_len; err += w.err_len;
    }
    bool skipped = r->value < (uint64_t)steps; /* the time may also run out just before a step */
    return at == end && err == err_end && (!late || expired) && !(expired && !late && (!skipped || (status && stop))) &&
        !(skipped && !expired && (!status || !stop)) && r->code == (expired ? 124 : (int)status);
}
static bool exec_many(struct jobj *o, bool mixed)
{
    struct buf req = {0};
    uint8_t kind[BB_MAX_STEPS];
    struct jval *v;
    struct bb_rsp r;
    uint8_t *d;
    const char *bad = NULL, *e = NULL;
    int64_t steps = 0, t = intarg(o, "timeout_ms", 10000, 1, 120000, &bad), limit = intarg(o, "limit", 16384, 1, BB_GROUP_MAX, &bad);
    int capture = capture_arg(o);
    bool on[4] = {true, true, false, false};
    static const char *const names[] = {"stop_on_error", "atomic", "dry_run", "base64"};
    if (mixed && !(can & BB_CAN_STEPS)) { fail("run_steps needs an updated guest agent and a fresh snapshot", 0); return true; }
    if (bad) { fail(!strcmp(bad, "limit") ? "limit must be 1-262144" : "timeout_ms must be 1-120000", 0); return true; }
    for (int i = 0; i < 4; i++) if ((v = json_get(o, names[i]))) { if (v->type != J_BOOL) { fail("stop_on_error, atomic, dry_run and base64 must be booleans", 0); return true; } on[i] = v->num; }
    bool stop = on[0], atomic = on[1], dry = on[2], b64 = on[3];
    if (capture == -2) { fail(BAD_CAPTURE, 0); return true; }
    if (capture < 0) capture = BB_HEAD;
    if (dry && !atomic) { fail("dry_run needs atomic", 0); return true; }
    if (atomic && !cow_on()) { fail("rollback needs a disposable disk: pass atomic:false with --disk", 0); return true; }
    if ((e = group(json_get(o, mixed ? "steps" : "commands"), mixed, &req, &steps, kind))) { free(req.p); fail(e, 0); return true; }
    if (limit > (int64_t)BB_GROUP_MAX / steps - (int64_t)sizeof(struct bb_row)) limit = BB_GROUP_MAX / steps - (int64_t)sizeof(struct bb_row);

    struct mark before = {.base = -1}; /* apart from the user's marks */
    uint64_t t0 = now_ns(), mark_ns = 0, rewind_ns = 0;
    if (atomic) {
        int err = keep(&before, AS_ATTEMPT);
        if (err) { free(req.p); if (vm.dead) return false; fail(strerror(err), 0); return true; }
        mark_ns = now_ns() - t0;
    }
    struct part x = {req.p, req.n};
    if (!call(mixed ? BB_RUN_STEPS : BB_EXEC_MANY, (uint64_t)t, (uint64_t)limit, (stop ? BB_STOP : 0) | (uint64_t)capture << 1 | (uint64_t)steps << 8, &x, 1, (uint64_t)t + GRACE_MS, &r, &d)) return false; /* the process ends */
    free(req.p);
    size_t start = ob.n;
    b_lit(&ob, r.code ? "\"ok\":false" : "\"ok\":true");
    b_lit(&ob, ",\"code\":"); b_int(&ob, r.code);
    b_lit(&ob, r.flags ? ",\"timed_out\":true" : ",\"timed_out\":false");
    b_lit(&ob, ",\"stream_limit\":"); b_int(&ob, limit);
    b_lit(&ob, ",\"results\":[");
    if (r.code >= 0 && !rows_json(&r, d, kind, steps, limit, stop, capture, b64)) { vm_die("guest agent protocol violation"); return false; }
    b_lit(&ob, "]");
    bool undo = atomic && (dry || r.code);
    if (atomic) {
        t0 = now_ns();
        const char *why = undo ? switch_to(&before.image, before.base, NULL, 0, 0) : NULL;
        vm_drop(&before.image); close(before.base);
        if (vm.dead) return false;
        if (why) { vm_die(why); return false; } /* neither the old nor the promised state */
        rewind_ns = now_ns() - t0;
    }
    if (r.code < 0) { ob.n = start; fail(guest_err(r.code), r.code); return true; }
    b_lit(&ob, undo ? ",\"rolled_back\":true" : ",\"rolled_back\":false");
    if (atomic) { b_lit(&ob, ",\"mark_us\":"); b_int(&ob, (int64_t)(mark_ns / 1000)); }
    if (undo) { b_lit(&ob, ",\"rewind_us\":"); b_int(&ob, (int64_t)(rewind_ns / 1000)); }
    return true;
}

/* ---- live processes ----
 * The guest owns them, with their pipes and ids: nothing is remembered here that a rewind would have to undo. */
static const char *proc_error(int code)
{
    switch (-code) {
    case 2: return "no such process";
    case 11: return "all 8 process slots are in use";
    case 16: return "process slot is in use";
    case 17: return "process id is in use";
    case 62: return "process did not stop in time";
    case 95: return "live processes need a newer guest kernel";
    default: return guest_err(code);
    }
}
static bool proc_ok(const struct bb_proc *p)
{
    bool run = p->flags & BB_RUNNING;
    return p->id && p->id <= BB_MAX_ID && p->slot >= 1 && p->slot <= BB_SLOTS && p->flags < 32 && p->code <= 255 && p->pid <= INT32_MAX && run == !!p->pid && !(run && p->code) &&
        (run || ((p->flags & BB_IN_CLOSED) && !(p->flags & BB_PAUSED))) && p->in <= INT64_MAX && p->out <= INT64_MAX && p->err <= INT64_MAX;
}
static void proc_flags(uint32_t f)
{
    bool_json("running", f & BB_RUNNING); bool_json("paused", f & BB_PAUSED); bool_json("stdin_closed", f & BB_IN_CLOSED);
    bool_json("stdout_eof", f & BB_OUT_EOF); bool_json("stderr_eof", f & BB_ERR_EOF);
}
static void text_json(const char *name, const uint8_t *p, size_t n, bool b64)
{
    key(name, ""); if (b64) b_b64(&ob, p, n); else b_str(&ob, p, n);
    key(name, "_bytes"); b_int(&ob, (int64_t)n);
}
static bool proc_list(void)
{
    struct bb_rsp r;
    uint8_t *d;
    struct bb_proc p[BB_SLOTS];
    if (!call(BB_PROC_LIST, 0, 0, 0, NULL, 0, 10000, &r, &d)) return false;
    size_t n = r.out_len / sizeof *p;
    if (r.code || r.flags || r.value || r.err_len || r.out_len % sizeof *p || n > BB_SLOTS) return forged();
    memcpy(p, d, r.out_len);
    for (size_t i = 0; i < n; i++) {
        if (!proc_ok(&p[i]) || (i && p[i].slot <= p[i - 1].slot)) return forged();
        for (size_t k = 0; k < i; k++) if (p[k].id == p[i].id) return forged();
    }
    b_lit(&ob, "\"ok\":true,\"processes\":[");
    for (size_t i = 0; i < n; i++) {
        b_lit(&ob, i ? ",{\"process\":" : "{\"process\":"); b_int(&ob, (int64_t)p[i].id);
        key("slot", ""); b_int(&ob, p[i].slot);
        key(p[i].pid ? "pid" : "code", ""); b_int(&ob, p[i].pid ? p[i].pid : p[i].code);
        proc_flags(p[i].flags);
        key("stdin", "_bytes"); b_int(&ob, (int64_t)p[i].in);
        key("stdout", "_bytes"); b_int(&ob, (int64_t)p[i].out);
        key("stderr", "_bytes"); b_int(&ob, (int64_t)p[i].err);
        b_lit(&ob, "}");
    }
    b_lit(&ob, "]");
    return true;
}
static bool process(struct jobj *o, const char *op)
{
    static const char *const ops[] = {"process_start", "process_io", "process_signal", "process_close"};
    static const char *const actions[] = {"pause", "resume", "kill", "interrupt", "terminate"};
    enum { START, IO, SIGNAL, CLOSE } kind = START;
    const char *bad = NULL, *e = NULL;
    struct bb_rsp r;
    uint8_t *d;
    /* Closing a handle always works: after the restore of a checkpoint that knows no processes, there is nothing to close. */
    if (!(can & BB_CAN_PROCESS) && strcmp(op, "process_close")) { fail("live processes need an updated guest kernel and agent", 0); return true; }
    if (!strcmp(op, "processes")) return proc_list();
    while (kind < CLOSE && strcmp(op, ops[kind])) kind++;
    if (strcmp(op, ops[kind])) { fail("unknown op", 0); return true; }
    int64_t id = intarg(o, "process", 0, 1, (int64_t)BB_MAX_ID, &bad), slot = intarg(o, "slot", 0, 0, BB_SLOTS, &bad), t = intarg(o, "timeout_ms", 5000, 1, 120000, &bad),
        wait = intarg(o, "wait_ms", 25, 0, 120000, &bad), limit = intarg(o, "limit", 65536, 1, BB_PIPE_MAX, &bad), max = intarg(o, "max_bytes", 2 * BB_PIPE_MAX, 0, 1 << 30, &bad);
    if (!id || bad) { fail(!id ? "process must be an id from 1 to 281474976710655" : "slot must be 0-8, timeout_ms 1-120000, wait_ms 0-120000, limit 1-262144 and max_bytes 0-1073741824", 0); return true; }
    if (max > 2 * BB_PIPE_MAX) max = 2 * BB_PIPE_MAX;
    static const char *const flags[] = {"base64", "stdin_base64", "shutdown", "readline"};
    bool on[4] = {false};
    for (int i = 0; i < 4; i++) { struct jval *v = json_get(o, flags[i]); if (v && v->type != J_BOOL) e = "base64, stdin_base64, shutdown and readline must be booleans"; on[i] = v && v->type == J_BOOL && v->num; }
    bool b64 = on[0], in64 = on[1], shutdown = on[2], line = on[3];
    struct jval *in = json_get(o, "stdin"), *act = json_get(o, "action");
    if (!e && kind != IO && ((in && (in->type != J_STR || in->len)) || in64 || shutdown || line)) e = "only process_io takes stdin, shutdown and readline";
    if (e) { fail(e, 0); return true; }

    struct bb_proc p;
    bool sent = false;
    size_t in_len = 0;
    if (kind == START) {
        struct command c;
        if ((e = command(o, &c, 131071, 0))) { fail(e, 0); return true; }
        struct bb_exec x = {c.argc, c.envc, c.strs_len, 0};
        struct part part[8] = {{&x, sizeof x}};
        for (int i = 0; i < c.n; i++) part[1 + i] = c.strs[i];
        sent = call(BB_PROC_START, (uint64_t)id, (uint64_t)slot, 0, part, 1 + c.n, 10000 + GRACE_MS, &r, &d);
    } else if (kind == IO) {
        if (in && in->type != J_STR) { fail("stdin must be a string", 0); return true; }
        if (in64 && !in) { fail("stdin_base64 without stdin", 0); return true; }
        if (in64 && !b64_decode(in->s, &in->len)) { fail("invalid base64 in stdin", 0); return true; }
        in_len = in ? in->len : 0;
        if (in_len > BB_PIPE_MAX) { fail("send at most 262144 bytes per process_io", 0); return true; }
        struct bb_proc_io q = {(uint64_t)id, (uint32_t)wait, (uint32_t)limit, (uint32_t)max, (shutdown ? BB_SHUT : 0) | (line ? BB_LINE : 0)};
        struct part part[] = {{&q, sizeof q}, {in_len ? in->s : "", in_len}};
        sent = call(BB_PROC_IO, 0, 0, 0, part, 2, (uint64_t)wait + GRACE_MS, &r, &d);
    } else if (kind == SIGNAL) {
        uint64_t a = 0;
        for (uint64_t i = 0; i < 5; i++) if (act && act->type == J_STR && act->len == strlen(actions[i]) && !strcmp(act->s, actions[i])) a = i + 1;
        if (!a) { fail("action must be pause, resume, kill, interrupt or terminate", 0); return true; }
        sent = call(BB_PROC_SIGNAL, (uint64_t)id, a, (uint64_t)t, NULL, 0, (uint64_t)t + GRACE_MS, &r, &d);
    } else if (!(can & BB_CAN_PROCESS)) { b_lit(&ob, "\"ok\":true"); return true; }
    else sent = call(BB_PROC_CLOSE, (uint64_t)id, 0, 0, NULL, 0, GRACE_MS, &r, &d);
    if (!sent) return false;

    if (r.code) { /* nothing has been started, moved or changed */
        if (r.code > 255 || (r.code > 0 && kind != START) || (r.code < 0 && r.err_len) || r.out_len || r.err_len > 4096 || (r.flags && (r.code != -62 || kind != SIGNAL || r.flags != BB_TIMED_OUT))) return forged();
        if (r.code < 0) fail(kind == START && r.code == -2 ? "no such cwd" : proc_error(r.code), r.code);
        else { fail(r.code == 127 ? "command not found" : "command cannot be started", 0); key("code", ""); b_int(&ob, r.code); text_json("stderr", d, r.err_len, b64); }
        if (r.flags) b_lit(&ob, ",\"timed_out\":true");
        return true;
    }
    if (kind == CLOSE) {
        if (r.out_len || r.err_len || r.flags || r.value) return forged();
        b_lit(&ob, "\"ok\":true");
        return true;
    }
    if (r.out_len < sizeof p) return forged();
    memcpy(&p, d, sizeof p); d += sizeof p; r.out_len -= sizeof p;
    bool pending = r.flags == BB_PENDING;
    if (!proc_ok(&p) || p.id != (uint64_t)id || (r.flags && !(pending && kind == IO && !max)) || r.value > in_len || r.out_len > limit || r.err_len > limit || (int64_t)r.out_len + r.err_len > (kind == IO ? max : 0) ||
        (kind == START && (!(p.flags & BB_RUNNING) || (slot && p.slot != slot)))) return forged();
    if (line && r.out_len && (r.out_len > BB_LINE_MAX || memchr(d, '\n', r.out_len - 1))) return forged();
    b_lit(&ob, "\"ok\":true");
    key("code", ""); b_int(&ob, p.code);
    key("process", ""); b_int(&ob, id);
    key("slot", ""); b_int(&ob, p.slot);
    proc_flags(p.flags);
    key("input", "_bytes"); b_int(&ob, (int64_t)r.value);
    if (pending) bool_json("output_pending", true);
    text_json("stdout", d, r.out_len, b64);
    text_json("stderr", d + r.out_len, r.err_len, b64);
    return true;
}

/* ---- jobs ----
 * Numbered slots of the guest, which it shares with live processes. Here too nothing is remembered: after going back, slot 3 means what it meant then. */
static const char *job_error(int code)
{
    switch (-code) {
    case 2: return "no job in this slot";
    case 3: return "the job has ended";
    case 16: return "slot is in use";
    case 62: return "job did not stop in time";
    case 95: return "jobs need a newer guest kernel";
    default: return guest_err(code);
    }
}
static bool job_ok(const struct bb_job *j)
{
    bool run = j->flags & BB_RUNNING;
    return j->slot >= 1 && j->slot <= BB_SLOTS && !(j->flags & ~(BB_RUNNING | BB_PAUSED)) && j->pid <= INT32_MAX && run == !!j->pid && j->code <= 255 && !(run && j->code) && !(!run && (j->flags & BB_PAUSED)) &&
        j->out <= INT64_MAX && j->err <= INT64_MAX;
}
static void job_flags(const struct bb_job *j)
{
    b_int(&ob, j->slot);
    bool_json("running", j->flags & BB_RUNNING); bool_json("paused", j->flags & BB_PAUSED);
    key(j->pid ? "pid" : "code", ""); b_int(&ob, j->pid ? j->pid : j->code);
}
static void tail_json(const char *name, const uint8_t *p, size_t n, uint64_t total, bool b64)
{
    text_json(name, p, n, b64);
    key(name, "_total_bytes"); b_int(&ob, (int64_t)total);
    key(name, "_truncated"); b_lit(&ob, total > n ? "true" : "false");
}
static bool job(struct jobj *o, const char *op)
{
    static const struct { const char *name, *fields[11]; int n; uint32_t op; const char *help; } ops[] = {
        {"job_start", {"op", "id", "slot", "cmd", "argv", "cwd", "env", "stdin", "stdin_base64", "base64"}, 10, BB_JOB_START, "job_start has only slot, cmd or argv, cwd, env, stdin, stdin_base64 and base64"},
        {"job_poll", {"op", "id", "slot", "wait_ms", "limit", "base64"}, 6, BB_JOB_POLL, "job_poll has only slot, wait_ms, limit and base64"},
        {"job_stop", {"op", "id", "slot", "limit", "base64"}, 5, BB_JOB_STOP, "job_stop has only slot, limit and base64"},
        {"job_pause", {"op", "id", "slot", "timeout_ms"}, 4, BB_JOB_PAUSE, "job_pause has only slot and timeout_ms"},
        {"job_resume", {"op", "id", "slot"}, 3, BB_JOB_RESUME, "job_resume has only slot"},
        {"jobs", {"op", "id"}, 2, BB_JOB_LIST, "jobs has no fields"},
        {"advance", {"op", "id", "timeout_ms"}, 3, BB_ADVANCE, "advance has only timeout_ms"},
    };
    const char *e = NULL, *bad = NULL;
    struct bb_rsp r;
    uint8_t *d;
    size_t k = 0;
    while (k < sizeof ops / sizeof *ops && strcmp(op, ops[k].name)) k++;
    if (k == sizeof ops / sizeof *ops) { fail("unknown op", 0); return true; }
    uint32_t what = ops[k].op;
    if (!(can & BB_CAN_JOBS)) { fail("background jobs need an updated guest agent and a fresh snapshot", 0); return true; }
    if (unknown(o, ops[k].fields, (size_t)ops[k].n)) { fail(ops[k].help, 0); return true; }
    int64_t slot = intarg(o, "slot", 1, 1, BB_SLOTS, &bad), wait = intarg(o, "wait_ms", 0, 0, 120000, &bad), limit = intarg(o, "limit", 16384, 1, BB_MAX_PAYLOAD / 2, &bad),
        t = intarg(o, "timeout_ms", what == BB_ADVANCE ? 0 : 5000, 1, 120000, &bad);
    if (bad || !t) { fail(what == BB_ADVANCE ? "advance needs timeout_ms from 1 to 120000" : "slot must be 1-8, wait_ms 0-120000, timeout_ms 1-120000 and limit 1-8388608", 0); return true; }
    bool b64 = flag(o, "base64", &e);
    if (e) { fail(e, 0); return true; }
    if (limit > BB_LOG_MAX) limit = BB_LOG_MAX; /* more is not kept */

    if (what == BB_ADVANCE) {
        if (!call(what, (uint64_t)t, 0, 0, NULL, 0, (uint64_t)t + GRACE_MS, &r, &d)) return false;
        if (r.code || r.flags || r.value || r.out_len || r.err_len) return forged();
        b_lit(&ob, "\"ok\":true");
        return true;
    }
    if (what == BB_JOB_LIST) {
        struct bb_job j[BB_SLOTS];
        if (!call(what, 0, 0, 0, NULL, 0, GRACE_MS, &r, &d)) return false;
        size_t n = r.out_len / sizeof *j;
        if (r.code || r.flags || r.value || r.err_len || r.out_len % sizeof *j || n > BB_SLOTS) return forged();
        memcpy(j, d, r.out_len);
        for (size_t i = 0; i < n; i++) if (!job_ok(&j[i]) || (i && j[i].slot <= j[i - 1].slot)) return forged();
        b_lit(&ob, "\"ok\":true,\"jobs\":[");
        for (size_t i = 0; i < n; i++) {
            b_lit(&ob, i ? ",{\"slot\":" : "{\"slot\":"); job_flags(&j[i]);
            key("stdout", "_bytes"); b_int(&ob, (int64_t)j[i].out);
            key("stderr", "_bytes"); b_int(&ob, (int64_t)j[i].err);
            b_lit(&ob, "}");
        }
        b_lit(&ob, "]");
        return true;
    }
    bool sent, tails = what == BB_JOB_POLL || what == BB_JOB_STOP;
    if (what == BB_JOB_START) {
        struct command c;
        if ((e = command(o, &c, 131071, BB_MAX_PAYLOAD))) { fail(e, 0); return true; }
        struct bb_exec x = {c.argc, c.envc, c.strs_len, 0};
        struct part part[8] = {{&x, sizeof x}};
        for (int i = 0; i < c.n; i++) part[1 + i] = c.strs[i];
        part[1 + c.n] = c.in;
        sent = call(what, (uint64_t)slot, 0, 0, part, 2 + c.n, 10000 + GRACE_MS, &r, &d);
    } else sent = call(what, (uint64_t)slot, (uint64_t)(what == BB_JOB_POLL ? wait : t), (uint64_t)limit, NULL, 0, (uint64_t)(what == BB_JOB_POLL ? wait : t) + GRACE_MS, &r, &d);
    if (!sent) return false;
    if (r.code) { /* without "running": there is no job of which this could be said */
        if (r.code > 255 || (r.code > 0 && what != BB_JOB_START) || (r.code < 0 && r.err_len) || r.out_len || r.err_len > 4096 || r.value || (r.flags && (r.code != -62 || what != BB_JOB_PAUSE || r.flags != BB_TIMED_OUT))) return forged();
        if (r.code < 0) fail(what == BB_JOB_START && r.code == -2 ? "no such cwd" : job_error(r.code), r.code);
        else { fail(r.code == 127 ? "command not found" : "command cannot be started", 0); key("code", ""); b_int(&ob, r.code); text_json("stderr", d, r.err_len, b64); }
        if (r.flags) b_lit(&ob, ",\"timed_out\":true");
        return true;
    }
    struct bb_job j;
    if (r.out_len < sizeof j) return forged();
    memcpy(&j, d, sizeof j); d += sizeof j; r.out_len -= sizeof j;
    uint64_t want_out = tails ? j.out < (uint64_t)limit ? j.out : (uint64_t)limit : 0, want_err = tails ? j.err < (uint64_t)limit ? j.err : (uint64_t)limit : 0;
    if (!job_ok(&j) || j.slot != slot || r.flags || r.value || r.out_len != want_out || r.err_len != want_err || (what == BB_JOB_START && !(j.flags & BB_RUNNING)) || (what == BB_JOB_STOP && (j.flags & BB_RUNNING))) return forged();
    b_lit(&ob, "\"ok\":true,\"slot\":"); job_flags(&j);
    if (tails) { bool_json("timed_out", false); tail_json("stdout", d, r.out_len, j.out, b64); tail_json("stderr", d + r.out_len, r.err_len, j.err, b64); }
    return true;
}

/* ---- the terminal ---- */
static void term_fail(const char *msg, int code) { fail(msg, code); bool_json("running", tty); }
static bool terminal(struct jobj *o, const char *op)
{
    static const char *const open_f[] = {"op", "id", "stdin", "stdin_base64", "base64", "rows", "cols", "wait_ms", "limit", "cmd", "argv", "cwd", "env"};
    bool opens = !strcmp(op, "term_open"), closes = !strcmp(op, "term_close");
    const char *bad = NULL, *e = NULL;
    struct bb_rsp r;
    uint8_t *d;
    if (!opens && !closes && strcmp(op, "term_io")) { fail("unknown op", 0); return true; }
    if (unknown(o, open_f, closes ? 2 : opens ? 13 : 9)) {
        term_fail(closes ? "term_close has no fields" : opens ? "term_open has only cmd or argv, cwd, env, stdin, stdin_base64, base64, rows, cols, wait_ms and limit" : "term_io has only stdin, stdin_base64, base64, rows, cols, wait_ms and limit", 0);
        return true;
    }
    if (closes) {
        if (can & BB_CAN_PTY) { /* a guest from before terminals has none to close */
            if (!call(BB_TERM_CLOSE, 0, 0, 0, NULL, 0, 2 * GRACE_MS, &r, &d)) return false;
            if (r.code || r.flags || r.value || r.out_len || r.err_len) return forged();
        }
        tty = false;
        b_lit(&ob, "\"ok\":true,\"code\":0,\"running\":false,\"input_bytes\":0,\"stdout\":\"\",\"stdout_bytes\":0,\"stderr\":\"\"");
        return true;
    }
    if (!(can & BB_CAN_PTY)) { term_fail("terminals need an updated guest agent and a fresh snapshot", 0); return true; }
    int64_t rows = intarg(o, "rows", 0, 0, 65535, &bad), cols = intarg(o, "cols", 0, 0, 65535, &bad), wait = intarg(o, "wait_ms", 25, 0, 120000, &bad), limit = intarg(o, "limit", 16384, 1, BB_TTY_MAX, &bad);
    if (!bad && !rows != !cols) bad = "rows";
    if (bad) { term_fail(!strcmp(bad, "wait_ms") ? "wait_ms must be 0-120000" : !strcmp(bad, "limit") ? "limit must be 1-262144" : "rows and cols must both be 1-65535, or both 0 or missing", 0); return true; }
    bool b64 = flag(o, "base64", &e), in64 = flag(o, "stdin_base64", &e);
    struct bb_term q = {(uint32_t)wait, (uint32_t)limit, (uint32_t)rows, (uint32_t)cols};
    struct command c = {0};
    struct part part[8] = {{&q, sizeof q}};
    struct bb_exec x;
    int n = 1;
    if (opens) {
        if (!e && !(e = command(o, &c, 131071, BB_TTY_INPUT)) && climbs(c.strs[0].p)) e = "cwd must not contain ..";
        if (!e && tty) { term_fail("a terminal is open already", -16); return true; }
        x = (struct bb_exec){c.argc, c.envc, c.strs_len, 0};
        part[n++] = (struct part){&x, sizeof x};
        for (int i = 0; i < c.n; i++) part[n++] = c.strs[i];
    } else {
        struct jval *in = json_get(o, "stdin");
        if (e) {}
        else if (in && in->type != J_STR) e = "stdin must be a string";
        else if (in64 && !in) e = "stdin_base64 without stdin";
        else if (in64 && !b64_decode(in->s, &in->len)) e = "invalid base64 in stdin";
        else if (in && in->len > BB_TTY_INPUT) e = "stdin larger than 1024 KiB";
        else if (!tty) { term_fail("no terminal is open", -25); return true; }
        c.in = (struct part){in && !e ? in->s : "", in && !e ? in->len : 0};
    }
    if (e) { term_fail(e, 0); return true; }
    part[n++] = c.in;
    if (!call(opens ? BB_TERM_OPEN : BB_TERM_IO, 0, 0, 0, part, n, (uint64_t)wait + GRACE_MS, &r, &d)) return false;
    bool on = r.flags == BB_TTY;
    if ((r.flags && !on) || r.err_len || r.out_len > limit || r.value > c.in.n || r.code > 255 || (on && r.code > 0) || (r.code < 0 && (r.out_len || r.value || on == opens))) return forged();
    tty = on;
    if (r.code < 0) { term_fail(opens && r.code == -2 ? "no such cwd" : guest_err(r.code), r.code); return true; }
    b_lit(&ob, "\"ok\":true,\"code\":"); b_int(&ob, r.code);
    bool_json("running", on);
    key("input", "_bytes"); b_int(&ob, (int64_t)r.value);
    text_json("stdout", d, r.out_len, b64);
    if (!b64 && !utf8_ok(d, r.out_len)) bool_json("lossy", true);
    b_lit(&ob, ",\"stderr\":\"\"");
    return true;
}
/* ---- loopback ----
 * To servers in the guest. Nothing here opens a socket on the host: these are requests to the agent like any other. */
static const char *net_error(int code)
{
    switch (-code) {
    case 2: return "no such connection";
    case 17: return "connection id is in use";
    case 24: return "all 16 connections are in use";
    default: return guest_err(code);
    }
}
static bool connections(void)
{
    struct bb_rsp r;
    uint8_t *d;
    struct bb_conn c[BB_CONNS];
    if (!call(BB_CONNECTIONS, 0, 0, 0, NULL, 0, 10000, &r, &d)) return false;
    size_t n = r.out_len / sizeof *c;
    if (r.code || r.flags || r.value || r.err_len || r.out_len % sizeof *c || n > BB_CONNS) return forged();
    memcpy(c, d, r.out_len);
    for (size_t i = 0; i < n; i++) {
        if (!c[i].id || c[i].id > BB_MAX_ID || !c[i].port || c[i].port > 65535 || (c[i].flags & ~(BB_EOF | BB_SENT_EOF)) || c[i].sent > INT64_MAX || c[i].received > INT64_MAX) return forged();
        for (size_t k = 0; k < i; k++) if (c[k].id == c[i].id) return forged();
    }
    b_lit(&ob, "\"ok\":true,\"code\":0,\"connections\":[");
    for (size_t i = 0; i < n; i++) {
        b_lit(&ob, i ? ",{\"connection\":" : "{\"connection\":"); b_int(&ob, (int64_t)c[i].id);
        key("port", ""); b_int(&ob, c[i].port);
        key("sent", ""); b_int(&ob, (int64_t)c[i].sent);
        key("received", ""); b_int(&ob, (int64_t)c[i].received);
        bool_json("read_eof", c[i].flags & BB_EOF); bool_json("write_closed", c[i].flags & BB_SENT_EOF);
        b_lit(&ob, "}");
    }
    b_lit(&ob, "]");
    return true;
}
static bool loopback(struct jobj *o, const char *op)
{
    enum { WAIT, TCP, CONNECT, STREAM, DISCONNECT, CONNECTIONS } kind = WAIT;
    static const struct { const char *op, *only, *field[11]; size_t n; } ops[] = {
        {"wait_port", "wait_port has only port and timeout_ms", {"op", "id", "port", "timeout_ms"}, 4},
        {"tcp", "tcp has only port, stdin, stdin_base64, base64, limit and timeout_ms", {"op", "id", "port", "stdin", "stdin_base64", "base64", "limit", "timeout_ms"}, 8},
        {"connect", "connect has only connection, port and timeout_ms", {"op", "id", "connection", "port", "timeout_ms"}, 5},
        {"stream", "stream has only connection, stdin, stdin_base64, base64, shutdown, receive, limit and wait_ms", {"op", "id", "connection", "stdin", "stdin_base64", "base64", "shutdown", "receive", "limit", "wait_ms"}, 10},
        {"disconnect", "disconnect has only connection", {"op", "id", "connection"}, 3},
        {"connections", "connections has no fields", {"op", "id"}, 2}};
    const char *bad = NULL, *e = NULL;
    struct bb_rsp r;
    uint8_t *d;
    while (strcmp(op, ops[kind].op)) kind++; /* the caller knows that it is one of them */
    if (unknown(o, ops[kind].field, ops[kind].n)) { fail(ops[kind].only, 0); return true; }
    int64_t id = intarg(o, "connection", 0, 1, (int64_t)BB_MAX_ID, &bad), port = intarg(o, "port", 0, 1, 65535, &bad), t = intarg(o, "timeout_ms", kind == TCP ? 10000 : 5000, 1, 120000, &bad),
        wait = intarg(o, "wait_ms", 25, 0, 120000, &bad), limit = intarg(o, "limit", 16384, 1, BB_NET_MAX, &bad);
    if ((kind == CONNECT || kind == STREAM || kind == DISCONNECT) && !id) e = "connection must be an id from 1 to 281474976710655";
    else if (kind <= CONNECT && !port) e = "port must be 1-65535";
    else if (bad) e = !strcmp(bad, "limit") ? "limit must be 1-262144" : !strcmp(bad, "wait_ms") ? "wait_ms must be 0-120000" : "timeout_ms must be 1-120000";
    bool b64 = flag(o, "base64", &e), in64 = flag(o, "stdin_base64", &e);
    struct jval *in = json_get(o, "stdin"), *shut = json_get(o, "shutdown"), *receive = json_get(o, "receive");
    if (e) {}
    else if ((shut && shut->type != J_BOOL) || (receive && receive->type != J_BOOL)) e = "shutdown and receive must be booleans";
    else if (in && in->type != J_STR) e = "stdin must be a string";
    else if (in64 && !in) e = "stdin_base64 without stdin";
    else if (in64 && !b64_decode(in->s, &in->len)) e = "invalid base64 in stdin";
    else if (in && in->len > (kind == TCP ? BB_TCP_INPUT : BB_NET_MAX)) e = kind == TCP ? "stdin larger than 1024 KiB" : "send at most 262144 bytes per stream call";
    if (e) { fail(e, 0); return true; }
    /* Closing always works: after the restore of a checkpoint that knows no connections, there is nothing to close. */
    if (!(can & BB_CAN_LOOPBACK) && kind != DISCONNECT) { fail("loopback needs an updated guest agent and a fresh snapshot", 0); return true; }
    if (kind == CONNECTIONS) return connections();
    if (kind == DISCONNECT) {
        if (can & BB_CAN_LOOPBACK) {
            if (!call(BB_DISCONNECT, 0, 0, (uint64_t)id, NULL, 0, 10000, &r, &d)) return false;
            if (r.code || r.flags || r.value || r.out_len || r.err_len) return forged();
        }
        b_lit(&ob, "\"ok\":true,\"code\":0,\"running\":false");
        return true;
    }
    struct part input = {in ? in->s : "", in ? in->len : 0};
    bool sent = kind == WAIT || kind == TCP ? call(BB_TCP, (uint64_t)t, (uint64_t)limit, (uint64_t)port | (kind == WAIT ? BB_ONLY_CONNECT : 0), &input, 1, (uint64_t)t + GRACE_MS, &r, &d)
        : kind == CONNECT ? call(BB_CONNECT, (uint64_t)t, (uint64_t)port, (uint64_t)id, NULL, 0, (uint64_t)t + GRACE_MS, &r, &d)
        : call(BB_STREAM, (uint64_t)wait, (uint64_t)limit, (uint64_t)id | (shut && shut->num ? BB_SEND_EOF : 0) | (receive && !receive->num ? BB_NO_READ : 0), &input, 1, (uint64_t)wait + GRACE_MS, &r, &d);
    if (!sent) return false;
    /* What each may say: at the end of its time, with an error, and otherwise. */
    bool late = r.flags & BB_TIMED_OUT, open = r.flags & BB_OPEN, moves = kind == TCP || kind == STREAM;
    uint32_t may = kind == STREAM ? BB_OPEN | BB_EOF | BB_SENT_EOF : kind == CONNECT ? BB_OPEN | BB_TIMED_OUT : kind == TCP ? BB_TIMED_OUT | BB_OUT_TRUNC : BB_TIMED_OUT;
    if ((r.flags & ~may) || r.err_len || late != (r.code == 124) || (r.code > 0 && !late) || r.value > input.n || r.out_len > limit || (!moves && (r.out_len || r.value)) ||
        ((r.flags & BB_OUT_TRUNC) && (r.code || r.out_len != limit)) || (kind == TCP && !r.code && !(r.flags & BB_OUT_TRUNC) && r.value != input.n) ||
        (kind == STREAM && (r.code ? r.out_len || r.value || open == (r.code == -2) : !open || (receive && !receive->num && r.out_len))) || (kind == CONNECT && open != !r.code)) return forged();
    if (r.code < 0) fail(net_error(r.code), r.code); else { b_lit(&ob, "\"ok\":true,\"code\":"); b_int(&ob, r.code); }
    if (kind != STREAM) bool_json("timed_out", late);
    if (kind == CONNECT || kind == STREAM) bool_json("running", open || (kind == CONNECT && r.code == -17));
    if (!moves) return true;
    key("input", "_bytes"); b_int(&ob, (int64_t)r.value);
    text_json("stdout", d, r.out_len, b64);
    if (!b64 && !utf8_ok(d, r.out_len)) bool_json("lossy", true);
    b_lit(&ob, ",\"stderr\":\"\"");
    if (kind == TCP) bool_json("stdout_truncated", r.flags & BB_OUT_TRUNC);
    else { bool_json("timed_out", false); bool_json("read_eof", r.flags & BB_EOF); bool_json("write_closed", r.flags & BB_SENT_EOF); }
    return true;
}
static bool is_loopback(const char *op)
{
    static const char *const ops[] = {"wait_port", "tcp", "connect", "stream", "disconnect", "connections"};
    for (size_t i = 0; i < sizeof ops / sizeof *ops; i++) if (!strcmp(op, ops[i])) return true;
    return false;
}
/* While a terminal is open nothing else may run or change files in the guest: it is the one thing that goes on there. */
static bool beside_terminal(const char *op)
{
    static const char *const may[] = {"ping", "info", "template", "mark", "rewind", "unmark", "snapshot", "restore", "delete", "savepoint", "rollback", "release"};
    for (size_t i = 0; i < sizeof may / sizeof *may; i++) if (!strcmp(op, may[i])) return true;
    return !strncmp(op, "term_", 5);
}

/* Put the VM back to a mark, whose own one is dropped then. The output of the command has been written to ob before: going back reuses its
 * buffer. If this fails, the VM is neither in the old nor in a known state, and ends. */
static bool undo(struct mark *m, bool own)
{
    uint64_t t0 = now_ns();
    const char *why = switch_to(&m->image, m->base, NULL, 0, 0);
    if (own) { vm_drop(&m->image); close(m->base); }
    if (vm.dead) return false;
    if (why) { vm_die(why); return false; }
    key("rewind_us", ""); b_int(&ob, (int64_t)((now_ns() - t0) / 1000));
    return true;
}
/* A command or a cell, and as a trial the same with everything undone before the reply. */
static bool exec(struct jobj *o, bool trial, uint32_t lang)
{
    struct bb_rsp r;
    uint8_t *d;
    const char *bad = NULL;
    int64_t t = intarg(o, "timeout_ms", opt.timeout < 0 ? 30000 : opt.timeout, 1, 86400000, &bad);
    int64_t l = intarg(o, "limit", opt.limit < 0 ? 65536 : opt.limit, 0, BB_MAX_PAYLOAD / 2, &bad);
    if (bad) { fail(!strcmp(bad, "limit") ? "limit out of range" : "timeout_ms out of range", 0); return true; }
    const char *e = NULL;
    struct command c = {0};
    bool out64 = flag(o, "base64", &e);
    int capture = capture_arg(o);
    if (trial) {
        struct jval *v = json_get(o, "language");
        lang = language(v);
        if (!opt.checkpoints) e = "start serve with --checkpoints to use this";
        else if (!lang && (!v || v->type != J_STR || v->len != 4 || strcmp(v->s, "exec"))) e = "language must be exec, shell, python or javascript";
        if (e) { fail(e, 0); return true; }
    }
    static const char *const fields[] = {"op", "id", "source", "capture", "timeout_ms", "limit", "base64", "forked", "language", "to_mark"};
    static const char *const once[] = {"op", "id", "source", "capture", "timeout_ms", "limit", "base64", "language", "to_mark"};
    struct part src = {"", 0};
    bool forked = false;
    if (lang && !e && (trial ? unknown(o, once, 9) : unknown(o, fields, 8))) e = trial ? "a trial of a cell has only language, source, to_mark, capture, timeout_ms, limit and base64" : "a cell has only source, forked, capture, timeout_ms, limit and base64";
    if (lang && !e) e = can & BB_CAN_CELLS ? cell(o, lang, &src, &forked) : OLD_CELLS;
    if (e || (e = capture == -2 ? BAD_CAPTURE : lang ? NULL : command(o, &c, 131071, BB_MAX_PAYLOAD))) { fail(e, 0); return true; }
    if (!(can & BB_CAN_CAPTURE)) {
        if (capture > BB_HEAD) { fail("capture other than head needs an updated guest agent and a fresh snapshot", 0); return true; }
        capture = -1;
    }
    struct mark before = {.base = -1}, *to = &before;
    if (trial) {
        struct jval *mark = json_get(o, "to_mark");
        if (mark && mark->type != J_BOOL) e = "to_mark must be a boolean";
        else if (mark && mark->num && !(to = find_mark("mark"))) e = "to_mark needs a mark without a name";
        else if (to != &before && depth) e = "savepoints are open: to_mark would discard them";
        if (e) { fail(e, 0); return true; }
        int err = to == &before ? keep(&before, AS_ATTEMPT) : 0; /* apart from the user's marks */
        if (err) { if (vm.dead) return false; fail(strerror(err), 0); return true; }
    }
    struct bb_exec x = {c.argc, c.envc, c.strs_len, 0};
    struct part part[8] = {{&x, sizeof x}};
    int n = 1;
    if (lang) { part[0] = src; if (capture < 0) capture = BB_HEAD; }
    else { for (int i = 0; i < c.n; i++) part[n++] = c.strs[i]; part[n++] = c.in; }
    if (!call(lang ? BB_CELL : BB_EXEC, (uint64_t)t, (uint64_t)l, capture < 0 ? 0 : BB_CAPTURE | (uint64_t)capture << 1 | (uint64_t)lang << 4 | (uint64_t)forked << 8, part, n, (uint64_t)t + GRACE_MS, &r, &d)) return false;
    if (r.code < 0) {
        if (lang && (r.value > BB_JAVASCRIPT || r.out_len || r.err_len || r.flags || (r.code == -16 && (!r.value || r.value == lang)))) return forged();
        if (lang && r.code == -16) { char m[96]; snprintf(m, sizeof m, "a %s interpreter is running, end it with cell_close first", bb_language(r.value)); fail(m, r.code); }
        else fail(guest_err(r.code), r.code);
        if (lang) bool_json("running", r.value);
        return !trial || undo(to, to == &before);
    }
    struct bb_row w;
    if (capture >= 0) {
        if (r.out_len < sizeof w) { vm_die("guest agent protocol violation"); return false; }
        memcpy(&w, d, sizeof w); d += sizeof w; r.out_len -= sizeof w;
        if (!row_ok(&w, r.out_len, r.err_len, l, lang) || w.out_len != r.out_len || w.err_len != r.err_len || (int)w.code != r.code || w.flags != r.flags) { vm_die("guest agent protocol violation"); return false; }
    }
    b_lit(&ob, "\"ok\":true,\"code\":"); b_int(&ob, r.code);
    b_lit(&ob, ",\"stdout\":"); if (out64) b_b64(&ob, d, r.out_len); else b_str(&ob, d, r.out_len);
    b_lit(&ob, ",\"stderr\":"); if (out64) b_b64(&ob, d + r.out_len, r.err_len); else b_str(&ob, d + r.out_len, r.err_len);
    b_lit(&ob, r.flags & BB_TIMED_OUT ? ",\"timed_out\":true" : ",\"timed_out\":false");
    b_lit(&ob, r.flags & BB_OUT_TRUNC ? ",\"stdout_truncated\":true" : ",\"stdout_truncated\":false");
    b_lit(&ob, r.flags & BB_ERR_TRUNC ? ",\"stderr_truncated\":true" : ",\"stderr_truncated\":false");
    if (capture >= 0) {
        int64_t split = capture == BB_HEAD_TAIL ? l / 2 : -1;
        b_lit(&ob, ",\"elapsed_us\":"); b_int(&ob, (int64_t)w.elapsed_us);
        key("stdout", "_bytes"); b_int(&ob, w.out_len); cut_json("stdout", w.out_len, w.out_total, split);
        key("stderr", "_bytes"); b_int(&ob, w.err_len); cut_json("stderr", w.err_len, w.err_total, split);
    }
    if (lang) bool_json("running", w.flags & BB_RESIDENT);
    return !trial || undo(to, to == &before);
}

/* Appends the response fields for one request. Returns false once the VM is gone. */
static bool handle(struct jobj *o)
{
    struct jval *op = strarg(o, "op", NULL), *id = json_get(o, "id"), *v;
    struct bb_rsp r;
    uint8_t *d;
    const char *bad = NULL;
    if (id && id->type == J_NUM) { b_lit(&ob, "\"id\":"); b_add(&ob, id->raw, id->raw_len); b_lit(&ob, ","); }
    if (id && id->type == J_STR) { b_lit(&ob, "\"id\":"); b_str(&ob, id->s, id->len); b_lit(&ob, ","); }
    if (!op) { fail("missing op", 0); return true; }
    if (!strcmp(op->s, "ping")) {
        if (!call(BB_PING, 0, 0, 0, NULL, 0, 10000, &r, NULL)) return false;
        b_lit(&ob, "\"ok\":true");
        return true;
    }
    if (tty && !beside_terminal(op->s)) { fail("a terminal is open: until it ends or term_close only term_io, info, ping and checkpoints are possible", -16); return true; }
    if (!strncmp(op->s, "term_", 5)) return terminal(o, op->s);
    if (is_loopback(op->s)) return loopback(o, op->s);
    if (!strcmp(op->s, "exec")) return exec(o, false, 0);
    if (language(op)) return exec(o, false, language(op));
    if (!strcmp(op->s, "trial")) return exec(o, true, 0);
    if (!strcmp(op->s, "cell_close")) {
        static const char *const fields[] = {"op", "id"};
        if (unknown(o, fields, 2)) { fail("cell_close has no fields", 0); return true; }
        if (can & BB_CAN_CELLS) { /* a guest from before cells has none to close */
            if (!call(BB_CELL_CLOSE, 0, 0, 0, NULL, 0, 2 * GRACE_MS, &r, &d)) return false;
            if (r.code || r.flags || r.value || r.out_len || r.err_len) return forged();
        }
        b_lit(&ob, "\"ok\":true"); bool_json("running", false);
        return true;
    }
    if (!strcmp(op->s, "template")) return template(o);
    if (!strcmp(op->s, "savepoint") || !strcmp(op->s, "rollback") || !strcmp(op->s, "release")) return savepoint(o, op->s);
    if (!strcmp(op->s, "info")) {
        if (!call(BB_INFO, 0, 0, 0, NULL, 0, 10000, &r, &d)) return false;
        b_lit(&ob, "\"ok\":true,\"version\":\"" VERSION "\",\"backend\":\"hypervisor.framework\",\"network\":false,\"host_shares\":false,\"workspace\":\"/workspace\"");
        b_lit(&ob, opt.snapshot ? ",\"start\":\"snapshot\"" : from_template ? ",\"start\":\"template\"" : opt.from ? ",\"start\":\"checkpoint\"" : ",\"start\":\"cold\"");
        b_lit(&ob, ",\"ready_us\":"); b_int(&ob, (int64_t)((t_ready - t_start) / 1000));
        b_lit(&ob, can & BB_CAN_CAPTURE ? ",\"exec_capture\":[\"head\",\"tail\",\"head_tail\"]" : ",\"exec_capture\":[\"head\"]");
        b_lit(&ob, tty ? ",\"state\":\"terminal\"" : ",\"state\":\"ready\"");
        bool_json("docker", opt.docker); bool_json("trial", opt.checkpoints); bool_json("templates", opt.templates);
        bool_json("run_steps", can & BB_CAN_STEPS); bool_json("resident_cells", can & BB_CAN_CELLS); bool_json("pty", can & BB_CAN_PTY); bool_json("loopback", can & BB_CAN_LOOPBACK); bool_json("background_jobs", can & BB_CAN_JOBS);
        key("savepoint_depth", ""); b_int(&ob, depth); key("savepoint_memory_bytes", ""); b_int(&ob, (int64_t)undo_bytes());
        b_lit(&ob, ",\"process_slots\":"); b_int(&ob, can & BB_CAN_PROCESS ? BB_SLOTS : 0);
        b_lit(&ob, ",\"mem_mib\":"); b_int(&ob, (int64_t)(vm.cfg.mem >> 20));
        b_lit(&ob, ",\"cpus\":"); b_int(&ob, vm.cfg.cpus);
        b_lit(&ob, ",\"host_footprint_bytes\":"); b_int(&ob, (int64_t)footprint());
        if (cow_on()) {
            uint64_t file, used;
            int files;
            pthread_mutex_lock(&vm.mu);
            cow_stats(&file, &used, &files);
            uint64_t past = depth ? cow_past() : 0;
            pthread_mutex_unlock(&vm.mu);
            key("savepoint_disk_bytes", ""); b_int(&ob, (int64_t)past);
            b_lit(&ob, ",\"disk_blocks_bytes\":"); b_int(&ob, (int64_t)used);
            b_lit(&ob, ",\"disk_file_bytes\":"); b_int(&ob, (int64_t)file);
            b_lit(&ob, ",\"disk_files\":"); b_int(&ob, files);
        }
        b_lit(&ob, ",\"vm_exits\":"); b_int(&ob, (int64_t)vm.exits);
        for (char *l = (char *)d, *nl; l && *l; l = nl) { /* key=value lines from the guest, passed through as strings */
            char *eq = strchr(l, '=');
            if ((nl = strchr(l, '\n'))) *nl++ = 0;
            if (!eq) continue;
            *eq = 0;
            b_lit(&ob, ",");
            char key[64]; snprintf(key, sizeof key, "guest_%s", l);
            b_str(&ob, key, strlen(key)); b_lit(&ob, ":"); b_str(&ob, eq + 1, strlen(eq + 1));
        }
        return true;
    }
    if (!strcmp(op->s, "trim")) {
        if (!call(BB_TRIM, 0, 0, 0, NULL, 0, 60000, &r, NULL)) return false;
        b_lit(&ob, "\"ok\":true");
        return true;
    }
    static const char *const ck[] = {"mark", "rewind", "unmark", "snapshot", "restore", "delete"};
    for (size_t i = 0; i < sizeof ck / sizeof *ck; i++) if (!strcmp(op->s, ck[i])) { checkpoint(op->s, json_get(o, "name")); return !vm.dead; }
    if (!strcmp(op->s, "read_many")) return read_many(o);
    if (!strcmp(op->s, "exec_many")) return exec_many(o, false);
    if (!strcmp(op->s, "run_steps")) return exec_many(o, true);
    if (!strncmp(op->s, "process", 7)) return process(o, op->s);
    if (!strncmp(op->s, "job", 3) || !strcmp(op->s, "advance")) return job(o, op->s);
    bool rd = !strcmp(op->s, "read"), wr = !strcmp(op->s, "write"), ed = !strcmp(op->s, "edit");
    if (!rd && !wr && !ed) { fail("unknown op", 0); return true; }
    struct jval *p = strarg(o, "path", NULL), *enc = strarg(o, "encoding", NULL);
    const char *badflag = NULL;
    bool b64 = flag(o, "base64", &badflag);
    if (enc && !strcmp(enc->s, "base64")) b64 = true;
    if (badflag) { fail(badflag, 0); return true; }
    if (enc && !b64 && strcmp(enc->s, "utf8") && strcmp(enc->s, "utf-8")) { fail("encoding must be utf8 or base64", 0); return true; }
    if (!p || !p->len) { fail("missing path", 0); return true; }
    if (memchr(p->s, 0, p->len) || p->len > 4095) { fail("bad path", 0); return true; }
    if (p->s[0] == '/') { fail("path must be relative to /workspace", 0); return true; }
    if (rd) {
        int64_t off = intarg(o, "offset", 0, 0, INT64_MAX / 2, &bad), l = intarg(o, "limit", 1 << 20, 0, BB_MAX_PAYLOAD, &bad);
        if (bad) { fail("offset or limit out of range", 0); return true; }
        struct part x = {p->s, p->len};
        if (!call(BB_READ, (uint64_t)off, (uint64_t)l, 0, &x, 1, 60000, &r, &d)) return false;
        if (r.code) { fail(guest_err(r.code), r.code); return true; }
        b_lit(&ob, "\"ok\":true,\"content\":");
        if (b64) b_b64(&ob, d, r.out_len); else b_str(&ob, d, r.out_len);
        b_lit(&ob, ",\"size\":"); b_int(&ob, (int64_t)r.value);
        b_lit(&ob, r.flags & BB_OUT_TRUNC ? ",\"truncated\":true" : ",\"truncated\":false");
        if (!b64 && !utf8_ok(d, r.out_len)) b_lit(&ob, ",\"lossy\":true"); /* re-read with encoding=base64 */
        return true;
    }
    if (wr) {
        if (!(v = strarg(o, "content", "data"))) { fail("missing content", 0); return true; }
        if (b64 && !b64_decode(v->s, &v->len)) { fail("invalid base64", 0); return true; }
        if (v->len > BB_MAX_PAYLOAD) { fail("content larger than 16 MiB", 0); return true; }
        struct part x[] = {{p->s, p->len + 1}, {v->s, v->len}};
        if (!call(BB_WRITE, p->len, boolarg(o, "append"), 0, x, 2, 60000, &r, NULL)) return false;
        if (r.code) { fail(guest_err(r.code), r.code); return true; }
        b_lit(&ob, "\"ok\":true,\"bytes\":"); b_int(&ob, (int64_t)v->len);
        return true;
    }
    struct jval *a = strarg(o, "old", "old_string"), *n = strarg(o, "new", "new_string");
    if (!n) n = strarg(o, "data", NULL);
    if (!a || !n || !a->len) { fail("edit needs a non-empty old and a new string", 0); return true; }
    if (a->len + n->len > BB_MAX_PAYLOAD) { fail("edit larger than 16 MiB", 0); return true; }
    struct part x[] = {{p->s, p->len + 1}, {a->s, a->len}, {n->s, n->len}};
    if (!call(BB_EDIT, p->len, a->len, boolarg(o, "all") || boolarg(o, "replace_all"), x, 3, 60000, &r, NULL)) return false;
    if (r.code && r.flags) { fail(r.code == -2 ? "old text not found" : "old text is not unique; pass \"all\":true or more context", 0); b_lit(&ob, ",\"matches\":"); b_int(&ob, (int64_t)r.value); return true; }
    if (r.code) { fail(guest_err(r.code), r.code); return true; }
    b_lit(&ob, "\"ok\":true,\"replacements\":"); b_int(&ob, (int64_t)r.value);
    return true;
}

static int cmd_serve(const char *image)
{
    static struct jobj o;
    char *in = malloc(65536);
    size_t cap = 65536, len = 0, scan = 0;
    bool overlong = false, trimmed = false;
    if (*home == '/' && !opt.disk) chdir("/"); /* do not keep the directory of our caller in use */
    if (opt.checkpoints) broker_start(home, image, opt.controller, opt.template, opt.ntemplate); /* before anything worth protecting is in memory */
    if (opt.receive) { /* the template may still be in the making */
        if ((opt.ntemplate = ck_receive(opt.controller, opt.template)) < 0) return 0;
        if (opt.ntemplate < 3) fatal("--from-template -: these are not the files of a template");
        check_template();
    }
    if (opt.controller >= 0) close(opt.controller); /* from here on only the helper has it */
    start(image);
    if (opt.from) snprintf(restored, sizeof restored, "%s", opt.from);
    for (;;) {
        char *nl = memchr(in + scan, '\n', len - scan);
        if (!nl) {
            scan = len;
            if (len == cap) {
                if (cap >= MAX_LINE) { overlong = true; len = scan = 0; }
                else if (!(in = realloc(in, cap *= 2))) fatal("out of memory");
            }
            struct pollfd idle = {0, POLLIN, 0};
            while (undo_idle() && !poll(&idle, 1, 0)) {}
            if (!len && !trimmed && poll(&idle, 1, IDLE_MS) == 0) {
                struct bb_rsp r;
                call(BB_TRIM, opt.docker ? TRIM_DOCKER_KIB : TRIM_KIB, 0, 0, NULL, 0, 60000, &r, NULL); /* a failure surfaces with the next request */
                trimmed = true;
            }
            ssize_t r = read(0, in + len, cap - len);
            if (r < 0 && errno == EINTR) continue;
            if (r <= 0) break;
            len += (size_t)r;
            continue;
        }
        trimmed = false;
        size_t used = (size_t)(nl - in) + 1, n = used - 1;
        ob.n = 0;
        bool blank = strspn(in, " \t\r") == n, alive = true;
        if (overlong) { b_lit(&ob, "{"); fail("request line too long", 0); overlong = false; }
        else if (!blank) {
            const char *err = json_parse(in, n, &o);
            b_lit(&ob, "{");
            if (err) fail(err, 0);
            else if (!(alive = handle(&o))) { ob.n = 1; fail(vm.why ? vm.why : "guest is gone", 0); }
        }
        if (ob.n) {
            b_lit(&ob, "}\n");
            for (size_t w = 0; w < ob.n; ) {
                ssize_t k = write(1, ob.p + w, ob.n - w);
                if (k < 0 && errno == EINTR) continue;
                if (k <= 0) { finish(); return 1; }
                w += (size_t)k;
            }
        }
        if (!alive) { if (opt.stats) finish(); return 1; }
        memmove(in, in + used, len - used);
        len -= used; scan = 0;
        /* one large request or reply should not cost memory for the rest of the session */
        if (!len && cap > 1 << 20) { free(in); in = malloc(cap = 65536); }
        if (ob.cap > 1 << 20) { free(ob.p); ob = (struct buf){0}; }
        if (rbuf_len > 1 << 16) { free(rbuf); rbuf = NULL; rbuf_len = 0; }
    }
    finish();
    return 0;
}

/* ---- image and snapshot management ---- */
static int cmd_snapshot(const char *image)
{
    struct bb_rsp r;
    uint8_t *o;
    profile_ok(image);
    char *img = path("images/%s.img", image), *dir = path("snapshots/%s", image), *tmp = path("snapshots/.%s.%d", image, getpid());
    char *disk = path("snapshots/.%s.%d/disk.img", image, getpid()), *old = path("snapshots/.%s.%d.old", image, getpid());
    if (mkdir(tmp, 0700)) fatal("%s: %s", tmp, strerror(errno));
    if (clone_disk(img, disk)) fatal("%s: %s", img, strerror(errno));
    struct vm_config c = {.kernel = path(opt.docker ? "Image.docker" : "Image"), .initrd = path("initramfs.cpio"), .mem = opt.mem << 20, .cpus = opt.cpus,
        .disk_fd = {open(disk, O_RDWR | O_CLOEXEC), -1}, .cmdline = cmdline(SCRATCH)};
    if (c.disk_fd[0] < 0) fatal("%s: %s", disk, strerror(errno));
    vm_boot(&c);
    vm_start();
    seed();
    /* Warm the shell and a few tools into the guest page cache. Only fixed commands ever run in a template. */
    static const char warm[] = "cat /etc/passwd | grep -c . ; ls / >/dev/null; id >/dev/null; sync";
    static const char warm_docker[] = "docker run --rm alpine cat /etc/passwd && printf 'FROM alpine\nRUN true\n' | docker build -q - && docker builder prune -af && docker image prune -af --filter label=none && docker ps -a && sync";
    for (int i = 0; i < 2; i++) need(call_shell(opt.docker && i ? warm_docker : warm, 60000, 4096, &r, &o));
    if (r.code) fatal("warm-up failed with code %d: %s", r.code, (char *)o + r.out_len);
    /* Start the interpreters of the image once, so that their files are in memory too. One that fails or hangs does not prevent the snapshot. */
    static const char lang[] = "exec >/dev/null 2>&1; command -v node || command -v python3 || exit; command -v node && node -e 0; command -v python3 && python3 -c 0; sync";
    if (!opt.docker) {
        need(call_shell(lang, 10000, 4096, &r, &o));
        if (!r.code) need(call(BB_TRIM, 0, 1, 0, NULL, 0, 60000, &r, NULL));
    }
    /* The guest reports its free pages about 2 s after they were freed. Waiting keeps boot leftovers out of
     * the snapshot and spares every restored VM that work. It also leaves no request in flight. */
    usleep(2600000);
    int sf = open_in(tmp, "state", O_WRONLY | O_CREAT | O_EXCL), rf = open_in(tmp, "ram", O_RDWR | O_CREAT | O_EXCL), e;
    need(vm_pause());
    if ((e = vm_save(sf, rf, NULL, 0, true))) fatal("snapshot: %s", strerror(e));
    if (rename(dir, old) && errno != ENOENT) fatal("%s: %s", dir, strerror(errno));
    if (rename(tmp, dir)) fatal("%s: %s", dir, strerror(errno));
    /* remove the replaced snapshot: exactly the three files bloodbox writes */
    static const char *const f[] = {"state", "ram", "disk.img"};
    for (int i = 0; i < 3; i++) { char x[PATH_MAX]; snprintf(x, sizeof x, "%s/%s", old, f[i]); unlink(x); }
    rmdir(old);
    fprintf(stderr, "bloodbox: snapshot %s ready (%llu MiB, %d vCPU)\n", image, opt.mem, opt.cpus);
    return 0;
}
/* Populate a freshly formatted disk from a root filesystem archive, inside a VM, as guest root. */
static int cmd_build(const char *disk, const char *archive)
{
    struct bb_rsp r;
    uint8_t *o;
    struct stat st;
    struct vm_config c = {.kernel = path("Image"), .initrd = path("builder.cpio"), .mem = 512u << 20, .cpus = 2,
        .disk_fd = {open(disk, O_RDWR | O_CLOEXEC), open(archive, O_RDONLY | O_CLOEXEC)}, .disk_ro = {false, true}, .lockdown = true,
        .cmdline = opt.console ? CMDLINE " bb.build earlycon=pl011,mmio32,0x09000000 keep_bootcon loglevel=8" : CMDLINE " bb.build", .console = opt.console};
    if (c.disk_fd[0] < 0 || c.disk_fd[1] < 0 || fstat(c.disk_fd[1], &st)) fatal("cannot open %s or %s", disk, archive);
    vm_boot(&c);
    vm_start();
    seed();
    vm_sealed();
    char *s;
    asprintf(&s,
        "set -e; mount -t ext4 /dev/vda /mnt; cd /mnt\n"
        "case $(head -c 2 /dev/vdb | od -An -tx1 | tr -d ' ') in 1f8b) z=z;; *) z=;; esac\n"
        "head -c %lld /dev/vdb | tar -x${z}f - -C /mnt\n"
        "test -x bin/sh\n"
        "mkdir -p workspace dev proc sys tmp etc; chown 1000:1000 workspace; chmod 1777 tmp\n"
        "grep -q '^[^:]*:[^:]*:1000:' etc/group || echo 'bloodbox:x:1000:' >> etc/group\n"
        "grep -q '^[^:]*:[^:]*:1000:' etc/passwd || echo 'bloodbox:x:1000:1000:bloodbox:/workspace:/bin/sh' >> etc/passwd\n"
        "test -s etc/hosts || echo '127.0.0.1 localhost bloodbox' > etc/hosts\n"
        "echo bloodbox > etc/hostname\n"
        "cd /; umount /mnt; sync", (long long)st.st_size);
    need(call_shell(s, 300000, 65536, &r, &o));
    out_all(2, o, r.out_len + r.err_len);
    if (r.code) fatal("image build failed with code %d", r.code);
    fcntl(c.disk_fd[0], F_FULLFSYNC);
    return 0;
}

/* scripts/setup-docker.sh: let the engine of a new image take in a container image, so that it is there without a network. */
static int cmd_prepare(const char *disk, const char *archive)
{
    struct bb_rsp r;
    uint8_t *o;
    opt.docker = true;
    opt.disk = disk;
    struct vm_config c = {.kernel = path("Image.docker"), .initrd = path("initramfs.cpio"), .mem = 2048u << 20, .cpus = 4,
        .disk_fd = {open(disk, O_RDWR | O_CLOEXEC), open(archive, O_RDONLY | O_CLOEXEC)}, .disk_ro = {false, true}, .lockdown = true,
        .cmdline = cmdline(""), .console = opt.console};
    if (c.disk_fd[0] < 0 || c.disk_fd[1] < 0) fatal("cannot open %s or %s", disk, archive);
    vm_boot(&c);
    vm_start();
    seed();
    vm_sealed();
    need(call_shell("docker load -q -i /dev/vdb", 600000, 65536, &r, &o));
    out_all(2, o, r.out_len + r.err_len);
    if (r.code) fatal("loading %s failed with code %d", archive, r.code);
    finish();
    return 0;
}

static __attribute__((noreturn)) void usage(int code)
{
    fputs("usage: bloodbox run [options] IMAGE 'script'\n"
          "       bloodbox serve [options] IMAGE          JSON lines on stdin/stdout\n"
          "       bloodbox snapshot [--docker] [--mem N] [--cpus N] IMAGE\n"
          "       bloodbox checkpoints IMAGE              list snapshots made by serve\n"
          "       bloodbox delete IMAGE NAME              delete one\n"
          "       bloodbox images\n"
          "options:\n"
          "  --snapshot       start from the image's snapshot instead of booting\n"
          "  --checkpoints    serve: allow savepoint, mark, rewind, snapshot, restore and delete\n"
          "  --from NAME      start an independent branch of a snapshot made by serve\n"
          "  --from-template FD,FD,...  serve: start from a template, given as the descriptors that\n"
          "                   {\"op\":\"template\"} sent to the socket in BLOODBOX_TEMPLATE_CHAN_FD.\n"
          "                   With - they come through that socket, in a message like the one they were sent in\n"
          "  --docker         run a Docker engine in the VM. Goes with the image docker only, whose\n"
          "                   commands can become root in the guest\n"
          "  --mem MIB        guest memory ceiling (default 256, with --docker 1024)\n"
          "  --cpus N         virtual CPUs, 1-8 (default 1)\n"
          "  --timeout MS     default command timeout (run 600000, serve 30000)\n"
          "  --limit BYTES    default output limit per stream (run 8388608, serve 65536)\n"
          "  --disk FILE      persistent root disk, created from IMAGE when missing\n"
          "  --stats          timing and memory as JSON on stderr at exit\n"
          "  --console        guest kernel log on stderr\n", code ? stderr : stdout);
    exit(code);
}
static long numopt(const char *s, long lo, long hi, const char *n)
{
    char *e;
    long v = s && *s ? strtol(s, &e, 10) : lo - 1;
    if (v < lo || v > hi || *e) fatal("%s must be between %ld and %ld", n, lo, hi);
    return v;
}
/* Digits only, from *s up to end or a comma. */
static int fd_number(const char **s)
{
    const char *p = *s;
    int v = 0;
    while (*p >= '0' && *p <= '9' && v < 100000) v = v * 10 + *p++ - '0';
    if (p == *s || v < 3 || v >= 100000 || (*p && *p != ',')) return -1;
    *s = p;
    return v;
}
static void template_list(const char *v)
{
    for (const char *p = v; p; p = *p ? p + 1 : NULL) {
        int fd = fd_number(&p);
        if (fd < 0 || wanted(fd) || opt.ntemplate == CK_FDS) fatal("--from-template needs 3 to %d different descriptor numbers above 2", CK_FDS);
        opt.template[opt.ntemplate++] = fd;
    }
    if (opt.ntemplate < 3) fatal("--from-template needs 3 to %d different descriptor numbers above 2", CK_FDS);
}
static void controller_socket(const char *v)
{
    struct sockaddr_storage a;
    socklen_t n = sizeof a, m = sizeof(int);
    int fd = fd_number(&v), type = 0;
    if (fd < 0 || *v) fatal("BLOODBOX_TEMPLATE_CHAN_FD must be a descriptor number above 2");
    if (wanted(fd)) fatal("BLOODBOX_TEMPLATE_CHAN_FD is also in --from-template");
    bool datagram = !getsockopt(fd, SOL_SOCKET, SO_TYPE, &type, &m) && type == SOCK_DGRAM, peer = !getpeername(fd, (struct sockaddr *)&a, &n);
    if (opt.receive && datagram && !peer) exit(0); /* the controller has given up already */
    if (!datagram || !peer || a.ss_family != AF_UNIX)
        fatal("BLOODBOX_TEMPLATE_CHAN_FD: descriptor %d is not one end of a Unix datagram socket pair", fd);
    fcntl(fd, F_SETFD, FD_CLOEXEC);
    opt.controller = fd; opt.templates = true;
}
int main(int argc, char **argv)
{
    t_start = now_ns();
    if (argc < 2) usage(2);
    if (!strcmp(argv[1], "--help") || !strcmp(argv[1], "help")) usage(0);
    if (!strcmp(argv[1], "--version")) { puts("bloodbox " VERSION " macos/arm64"); return 0; }
    const char *env = getenv("BLOODBOX_HOME");
    if (env && *env) snprintf(home, sizeof home, "%s", env);
    else {
        char exe[PATH_MAX]; uint32_t n = sizeof exe;
        if (_NSGetExecutablePath(exe, &n) || !realpath(exe, home)) fatal("cannot locate bloodbox home");
        *strrchr(home, '/') = 0;
    }
    signal(SIGPIPE, SIG_IGN);
    pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
    int i = 2;
    bool sized = false, mem = false;
    for (; i < argc && !strncmp(argv[i], "--", 2); i++) {
        const char *a = argv[i], *v = i + 1 < argc ? argv[i + 1] : NULL;
        if (!strcmp(a, "--")) { i++; break; }
        if (!strcmp(a, "--snapshot")) opt.snapshot = true;
        else if (!strcmp(a, "--stats")) opt.stats = true;
        else if (!strcmp(a, "--console")) opt.console = true;
        else if (!strcmp(a, "--checkpoints")) opt.checkpoints = true;
        else if (!strcmp(a, "--docker")) opt.docker = true;
        else if (!strcmp(a, "--mem")) { opt.mem = (uint64_t)numopt(v, 64, 32768, a); sized = mem = true; i++; }
        else if (!strcmp(a, "--cpus")) { opt.cpus = (int)numopt(v, 1, MAX_CPUS, a); sized = true; i++; }
        else if (!strcmp(a, "--timeout")) { opt.timeout = numopt(v, 1, 86400000, a); i++; }
        else if (!strcmp(a, "--limit")) { opt.limit = numopt(v, 0, BB_MAX_PAYLOAD / 2, a); i++; }
        else if (!strcmp(a, "--from")) { if (!v || !ck_name_ok(v)) usage(2); opt.from = v; i++; }
        else if (!strcmp(a, "--from-template")) { if (!v || opt.ntemplate || opt.receive) usage(2); if (strcmp(v, "-")) template_list(v); else opt.receive = true; i++; }
        else if (!strcmp(a, "--disk")) { if (!v) usage(2); opt.disk = v; i++; }
        else usage(2);
    }
    if (opt.snapshot + !!opt.from + (opt.ntemplate || opt.receive) > 1 || ((opt.snapshot || opt.from || opt.ntemplate || opt.receive) && (sized || opt.disk || opt.console))) fatal("a snapshot fixes memory, CPUs and disk; only one of --snapshot, --from and --from-template can be used, and it cannot be combined with --mem, --cpus, --disk or --console");
    if (opt.docker && strcmp(argv[1], "serve") && strcmp(argv[1], "run") && strcmp(argv[1], "snapshot")) fatal("--docker is for serve, run and snapshot");
    if (opt.docker && !mem) opt.mem = 1024;
    if (opt.docker && opt.mem < 256) fatal("--docker needs --mem 256 or more");
    if (opt.checkpoints && (opt.disk || strcmp(argv[1], "serve"))) fatal("--checkpoints is for serve with a disposable disk, not --disk");
    if ((opt.ntemplate || opt.receive) && strcmp(argv[1], "serve")) fatal("--from-template is for serve");
    const char *socket_fd = getenv("BLOODBOX_TEMPLATE_CHAN_FD");
    if (socket_fd && (!strcmp(argv[1], "serve") || !strcmp(argv[1], "run"))) {
        if (!opt.checkpoints) fatal("BLOODBOX_TEMPLATE_CHAN_FD needs serve --checkpoints");
        controller_socket(socket_fd);
    }
    if (opt.receive && !opt.templates) fatal("--from-template - needs a socket in BLOODBOX_TEMPLATE_CHAN_FD");
    close_inherited();
    if (opt.ntemplate) check_template();
    int left = argc - i;
    char *d;
    mkdir(d = path("tmp"), 0700); free(d);
    mkdir(d = path("snapshots"), 0700); free(d);
    int code;
    if (!strcmp(argv[1], "run") && left == 2) code = cmd_run(argv[i], argv[i + 1]);
    else if (!strcmp(argv[1], "serve") && left == 1) code = cmd_serve(argv[i]);
    else if (!strcmp(argv[1], "snapshot") && left == 1) code = cmd_snapshot(argv[i]);
    else if (!strcmp(argv[1], "delete") && left == 2) {
        name_ok(argv[i]);
        int e = ck_name_ok(argv[i + 1]) ? ck_delete(home, argv[i], argv[i + 1]) : EINVAL;
        if (e) fatal("%s: %s", argv[i + 1], strerror(e));
        code = 0;
    } else if (!strcmp(argv[1], "checkpoints") && left == 1) {
        name_ok(argv[i]);
        struct dirent **list;
        int n = scandir(d = path("checkpoints/%s", argv[i]), &list, NULL, alphasort);
        for (int k = 0; k < n; k++) if (ck_name_ok(list[k]->d_name)) puts(list[k]->d_name);
        code = 0;
    } else if (!strcmp(argv[1], "_build") && left == 2) code = cmd_build(argv[i], argv[i + 1]);
    else if (!strcmp(argv[1], "_prepare") && left == 2) code = cmd_prepare(argv[i], argv[i + 1]);
    else if (!strcmp(argv[1], "images") && left == 0) {
        snprintf(home + strlen(home), 16, "/images");
        execl("/usr/bin/find", "find", home, "-name", "*.img", "-exec", "basename", "{}", ".img", ";", (char *)NULL);
        return 1;
    } else usage(2);
    fflush(NULL);
    _exit(code); /* tears the VM down with the process */
}
