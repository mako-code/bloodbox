// bloodbox PID 1. This is the only program in the initramfs.
#define _GNU_SOURCE
#include "../host/native/wire.h"
#include <arpa/inet.h>
#include <errno.h>
#include <stddef.h>
#include <spawn.h>
#include <fcntl.h>
#include <grp.h>
#include <poll.h>
#include <pty.h>
#include <linux/capability.h>
#include <linux/fs.h>
#include <linux/random.h>
#include <linux/openat2.h>
#include <net/if.h>
#include <sys/socket.h>
#include <sys/ioctl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static struct mailbox *b;
#if !defined(BB_COMPAT) && !defined(BB_SERVICE)
static const uint32_t *cancel; // a command group replaces b, never this
#endif
static int workspace, random_fd;
static int original = -1, overlay = -1;
static int open_tree(int dir, const char *name, int flags);
static int channel;
static int data_fd = -1;
static int beneath(const char *path, uint64_t flags);
#define CHECK(expr) do { if ((expr) < 0) { perror(#expr); _exit(1); } } while (0)

#ifndef BB_SERVICE
static void mkdirs(const char *path, int mode) {
    if (mkdir(path, mode) && errno != EEXIST) CHECK(-1);
}
#endif

#include "scope.h"
#include "engine.h"

// PID 1 raises these capabilities only to synchronize a restored guest
// or freeze its own data disk. Commands never receive them.
static void capabilities(int sync, int retain) {
    struct __user_cap_header_struct h = {_LINUX_CAPABILITY_VERSION_3, 0};
    uint32_t mask = (1u << CAP_SYS_ADMIN) | (1u << CAP_SYS_TIME);
    struct __user_cap_data_struct caps[2] = {{
        .effective = sync ? mask : 0, .permitted = retain ? mask : 0,
    }};
    CHECK(syscall(SYS_capset, &h, caps));
}

#include "compat.h"

// Programs find the operator's allowlisting proxy by these conventions.
// A command may still override them. They grant nothing by themselves.
static int proxied;
#define PROXY_URL "http://10.77.0.2:3128"
#define DIRECT_HOSTS "localhost,127.0.0.1,::1"
static char *const proxy_env[] = {
    "http_proxy=" PROXY_URL, "https_proxy=" PROXY_URL, "no_proxy=" DIRECT_HOSTS,
    "HTTP_PROXY=" PROXY_URL, "HTTPS_PROXY=" PROXY_URL, "NO_PROXY=" DIRECT_HOSTS,
    "NODE_USE_ENV_PROXY=1"
};

#ifdef BB_SERVICE
#include "service.h"
#else
// The optional point-to-point device has no gateway or DNS. The VMM
// connects this Ethernet endpoint only to the peer selected by the operator.
// Address 35 names a segment whose peer is an allowlisting HTTP proxy.
#define EGRESS 35
static unsigned guest_link(int net, const char *side) {
    if (!side) return 0;
    char *end;
    unsigned long id = strtoul(side, &end, 10);
    if (*end || id < 1 || id > EGRESS) { errno = EINVAL; CHECK(-1); }
    struct ifreq eth = {.ifr_name = "eth0"};
    struct sockaddr_in addr = {.sin_family = AF_INET};
    unsigned host = id == EGRESS ? 1 : (unsigned)id;
    addr.sin_addr.s_addr = htonl(0x0a4d0000u + host);
    memcpy(&eth.ifr_addr, &addr, sizeof addr);
    CHECK(ioctl(net, SIOCSIFADDR, &eth));
    addr.sin_addr.s_addr = htonl(host <= 2 ? 0xfffffffcu : 0xffffff00u);
    memcpy(&eth.ifr_netmask, &addr, sizeof addr);
    CHECK(ioctl(net, SIOCSIFNETMASK, &eth));
    CHECK(ioctl(net, SIOCGIFFLAGS, &eth));
    eth.ifr_flags |= IFF_UP;
    CHECK(ioctl(net, SIOCSIFFLAGS, &eth));
    return (unsigned)id;
}

// Programs such as initdb require getpwuid(1000). Some minimal images
// have no corresponding account. Supply a locked login in the guest's
// private overlay only. Preserve existing entries, including name and ID
// collisions. Never follow links or open a special file for writing.
static void guest_account(int etc, const char *path, const char *entry) {
    char text[65537];
    int flags = O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC;
    int fd = openat(etc, path, O_RDONLY | flags);
    int create = 0, newline = 0;
    if (fd < 0) {
        if (errno != ENOENT) return;
        create = O_CREAT | O_EXCL;
    } else {
        struct stat st;
        if (fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_size < 0 ||
            st.st_size >= (off_t)sizeof text || read(fd, text, st.st_size) != st.st_size) {
            close(fd);
            return;
        }
        close(fd);
        if (memchr(text, 0, st.st_size)) return;
        text[st.st_size] = 0;
        newline = st.st_size && text[st.st_size-1] != '\n';
        char *rest = text, *line;
        while ((line = strsep(&rest, "\n"))) {
            char *name = strsep(&line, ":");
            if (!strcmp(name, "agent")) return;
            if (!line || !strsep(&line, ":") || !line) continue;
            char *tail;
            if (strtoul(line, &tail, 10) == 1000 && (*tail == ':' || !*tail)) return;
        }
    }
    fd = openat(etc, path, flags | O_APPEND | O_WRONLY | create, 0644);
    if (fd < 0) return;
    CHECK(dprintf(fd, "%s%s\n", newline ? "\n" : "", entry));
    close(fd);
}

// Name resolution for local services must never wait for an external DNS
// server. Preserve the image's existing entries and change only this overlay.
static void guest_names(unsigned id) {
    int etc = open("/etc", O_DIRECTORY | O_PATH | O_NOFOLLOW | O_CLOEXEC);
    if (etc < 0) return; // minimal root without /etc
    guest_account(etc, "passwd", "agent:!:1000:1000:Bloodbox:/workspace:/bin/sh");
    guest_account(etc, "group", "agent:!:1000:");
    int fd = openat(etc, "hosts", O_CREAT | O_NOFOLLOW | O_APPEND | O_NONBLOCK |
                    O_CLOEXEC | O_WRONLY, 0644);
    close(etc);
    if (fd < 0) return;
    struct stat s;
    if (!fstat(fd, &s) && S_ISREG(s.st_mode)) {
        if (!s.st_size) CHECK(dprintf(fd, "127.0.0.1 localhost\n::1 localhost\n"));
        if (id == EGRESS) {
            CHECK(dprintf(fd, "\n10.77.0.1 bloodbox\n10.77.0.2 proxy.bloodbox\n"));
        } else if (id > 2) {
            CHECK(dprintf(fd, "\n10.77.0.%u bloodbox\n", id));
            for (unsigned i = 1; i <= 32; i++)
                CHECK(dprintf(fd, "10.77.0.%u node%u\n", i + 2, i));
        } else if (id) {
            CHECK(dprintf(fd, "\n10.77.0.%u bloodbox\n10.77.0.%u peer\n", id, 3-id));
        } else {
            CHECK(dprintf(fd, "\n127.0.1.1 bloodbox\n"));
        }
    }
    close(fd);
}

static void setup(void) {
    umask(0);
    mkdirs("/dev", 0755);
    CHECK(mount("devtmpfs", "/dev", "devtmpfs", MS_NOSUID, NULL));
    // No serial console is required. Reserve stdio before retaining any
    // descriptors, even when the kernel supplied none.
    int null = open("/dev/null", O_RDWR);
    CHECK(null);
    for (int i = 0; i < 3; i++) CHECK(dup2(null, i));
    if (null > 2) close(null);
    int console = open("/dev/kmsg", O_WRONLY | O_CLOEXEC);
    if (console >= 0) dup2(console, 2);
    const char *cpus = getenv("bb_cpus");
    if (cpus && sysconf(_SC_NPROCESSORS_ONLN) != atoi(cpus)) {
        errno = ENODEV;
        CHECK(-1);
    }
#ifdef BB_COMPAT
    compat_setup();
#else
    channel = open("/dev/bloodbox", O_RDWR | O_CLOEXEC);
    CHECK(channel);
    b = mmap(NULL, BB_MAIL_SIZE, PROT_READ | PROT_WRITE, MAP_SHARED, channel, 0);
    if (b == MAP_FAILED) CHECK(-1);
    cancel = BB_CANCEL(b);
#endif
    mkdirs("/base", 0755);
    mkdirs("/cow", 0755);
    mkdirs("/root", 0755);
    if (getenv("bb_direct"))
        CHECK(mount("/dev/bbroot", "/base", "erofs", MS_RDONLY | MS_NODEV | MS_NOSUID,
                    "dax=always"));
    else
        CHECK(mount("/dev/bbroot", "/base", "squashfs", MS_RDONLY, NULL));
    CHECK(mount("tmpfs", "/cow", "tmpfs", MS_NOSUID | MS_NODEV, "size=50%"));
    mkdirs("/cow/upper", 0755);
    mkdirs("/cow/work", 0700);
    CHECK(mount("overlay", "/root", "overlay", MS_NOSUID | MS_NODEV,
        "lowerdir=/base,upperdir=/cow/upper,workdir=/cow/work"));
    if (getenv("bb_volume")) {
        mkdirs("/root/data", 0755);
        CHECK(mount("/dev/bbdata", "/root/data", "ext4", MS_NOSUID | MS_NODEV | MS_NOATIME,
                    "errors=remount-ro"));
        data_fd = open("/root/data", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
        CHECK(data_fd);
        CHECK(fchown(data_fd, 1000, 1000));
    }
    if (getenv("bb_project")) {
        // The entire lower tree is immutable and shared. Only copied-up
        // files and new files consume space in this VM's existing RAM quota.
        mkdirs("/project", 0755);
        mkdirs("/cow/files", 0755);
        mkdirs("/cow/staging", 0700);
        mkdirs("/root/workspace", 0755);
        CHECK(mount("/dev/bbproject", "/project", "squashfs",
                    MS_RDONLY | MS_NODEV | MS_NOSUID, NULL));
        CHECK(chown("/cow/files", 1000, 1000));
        CHECK(mount("overlay", "/root/workspace", "overlay", MS_NODEV | MS_NOSUID,
              "lowerdir=/project,upperdir=/cow/files,workdir=/cow/staging"));
    }
    // Keep references only to the project trees, never their parents.
    // These guest-only handles are close-on-exec and stay with PID 1.
    mkdirs("/root/workspace", 0755);
    int project_fd = open("/root/workspace", O_DIRECTORY | O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    CHECK(project_fd);
    CHECK(fchown(project_fd, 1000, 1000));
    close(project_fd);
    int flags = O_DIRECTORY | O_PATH | O_CLOEXEC | O_NOFOLLOW;
    if (getenv("bb_project")) {
        original = open("/project", flags);
        overlay = open("/cow/files", flags);
        CHECK(original);
    } else {
        original = open("/base/workspace", flags);
        overlay = open("/cow/upper/workspace", flags);
    }
    mkdirs("/root/dev", 0755);
    CHECK(mount("tmpfs", "/root/dev", "tmpfs", MS_NOSUID | MS_NOEXEC, "size=1m"));
    const char *devs[] = {"null", "zero", "random", "urandom", "full", "tty"};
    for (unsigned i = 0; i < sizeof devs / sizeof *devs; i++) {
        char path[64];
        snprintf(path, sizeof path, "/root/dev/%s", devs[i]);
        int fd = open(path, O_CREAT | O_WRONLY, 0600);
        CHECK(fd);
        close(fd);
        CHECK(mount(path + 5, path, NULL, MS_BIND, NULL));
    }
#ifdef BB_ENGINE
    engine_storage();
    // Namespace entry starts at the mount namespace root. Make that the
    // distribution as well so container exec sees the same tree as run.
    CHECK(chdir("/root"));
    CHECK(mount(".", "/", NULL, MS_MOVE, NULL));
    CHECK(chroot("."));
#else
    CHECK(chroot("/root"));
#endif
    CHECK(chdir("/"));
    mkdirs("/proc", 0555);
    unsigned long proc_flags = MS_NOSUID | MS_NODEV | MS_NOEXEC;
#ifndef BB_ENGINE
    proc_flags |= MS_RDONLY;
#endif
    CHECK(mount("proc", "/proc", "proc", proc_flags, NULL));
    // Expose the VM's own CPU topology and block device metadata to runtimes.
    mkdirs("/sys", 0555);
    CHECK(mount("sysfs", "/sys", "sysfs", MS_RDONLY | MS_NODEV | MS_NOSUID | MS_NOEXEC, NULL));
    // Shell redirections and POSIX semaphores (e.g. Python worker pools).
    CHECK(symlink("/proc/self/fd", "/dev/fd"));
    CHECK(symlink("/proc/self/fd/0", "/dev/stdin"));
    CHECK(symlink("/proc/self/fd/1", "/dev/stdout"));
    CHECK(symlink("/proc/self/fd/2", "/dev/stderr"));
    mkdirs("/dev/pts", 0755);
    CHECK(mount("devpts", "/dev/pts", "devpts", MS_NOSUID | MS_NOEXEC,
                "newinstance,mode=620,ptmxmode=666"));
    CHECK(symlink("pts/ptmx", "/dev/ptmx"));
    mkdirs("/dev/shm", 01777);
    CHECK(mount("tmpfs", "/dev/shm", "tmpfs", MS_NOSUID | MS_NODEV | MS_NOEXEC,
                "mode=1777,size=12%"));
    mkdirs("/tmp", 01777);
    CHECK(chmod("/tmp", 01777));
    CHECK(chdir("/workspace"));
    workspace = open(".", O_PATH | O_DIRECTORY | O_CLOEXEC);
    CHECK(workspace);
    random_fd = open("/dev/urandom", O_WRONLY | O_CLOEXEC);
    CHECK(random_fd);

    CHECK(sethostname("bloodbox", 8));
    // Loopback is always available. A private peer link is opt-in.
    int net = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, 0);
    CHECK(net);
    struct ifreq lo = {.ifr_name = "lo"};
    CHECK(ioctl(net, SIOCGIFFLAGS, &lo));
    lo.ifr_flags |= IFF_UP;
    CHECK(ioctl(net, SIOCSIFFLAGS, &lo));
    unsigned address = guest_link(net, getenv("bb_link"));
    close(net);
    guest_names(address);
    proxied = address == EGRESS;
    scopes_setup();
#ifdef BB_ENGINE
    engine_setup();
    gid_t docker = 2375;
    CHECK(setgroups(1, &docker));
#else
    CHECK(setgroups(0, NULL));
#endif
    CHECK(dup2(1, 2));
    if (console > 2) close(console);
    for (int cap = 0; cap <= CAP_LAST_CAP; cap++)
        CHECK(prctl(PR_CAPBSET_DROP, cap, 0, 0, 0));
    CHECK(prctl(PR_SET_KEEPCAPS, 1));
    CHECK(setgid(1000));
    CHECK(setuid(1000));
    capabilities(0, 1);
    CHECK(prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0));
    CHECK(prctl(PR_SET_DUMPABLE, 0));
    umask(0022);
}
#endif

static int64_t now_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

// A cancelled call takes the path of an expired deadline. Only a directly
// mapped mailbox can carry the flag into a running call.
#if defined(BB_COMPAT) || defined(BB_SERVICE)
static int cancelled(void) { return 0; }
#else
static int cancelled(void) { return __atomic_load_n(cancel, __ATOMIC_RELAXED) != 0; }
#endif

static int64_t remaining(int64_t end) {
    return cancelled() ? 0 : end - now_ms();
}

// The flag does not wake a sleeping guest. Look at it ten times a second.
static int poll_for(struct pollfd *fds, nfds_t count, int64_t left) {
    for (;;) {
        int64_t part = left > 100 ? 100 : left > 0 ? left : 0;
        int n = poll(fds, count, (int)part);
        if (n || left <= 100 || cancelled()) return n;
        left -= part;
    }
}

static void error_text(int code, const char *text) {
    b->result.code = code;
    b->result.err_len = snprintf((char *)b->err, 256, "%s", text);
    b->result.err_total = b->result.err_len;
    if (b->result.err_len > b->limit) {
        if ((b->op == EXEC || b->op == SPAWN || b->op == PYTHON || b->op == JAVASCRIPT || b->op == SHELL) && b->offset) {
            uint32_t head = b->offset == 2 ? b->limit / 2 : 0;
            uint32_t tail = b->limit - head;
            memmove(b->err + head, b->err + b->result.err_len - tail, tail);
        }
        b->result.err_len = b->limit;
        b->result.flags |= 2;
    }
}

static void error_reply(void) {
    error_text(1, strerror(errno));
}

// On a 32 MiB guest Linux may already impose a smaller process limit.
static void cap_limit(int resource, rlim_t maximum) {
    struct rlimit limit;
    CHECK(getrlimit(resource, &limit));
    if (limit.rlim_cur > maximum) limit.rlim_cur = maximum;
    if (limit.rlim_max > maximum) limit.rlim_max = maximum;
    CHECK(setrlimit(resource, &limit));
}

// Environment of the image itself, from its OCI configuration. Values are
// fixed at boot. A caller's own variables take precedence.
#define IMAGE_ENV 64
static struct {
    char text[16384];
    char *pair[IMAGE_ENV];
    unsigned count;
} image;

#ifndef BB_SERVICE
static void image_env(void) {
    int fd = open("/.bloodbox-env", O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK);
    if (fd < 0) return;
    struct stat s;
    ssize_t n = fstat(fd, &s) || !S_ISREG(s.st_mode) || s.st_size >= (off_t)sizeof image.text ?
        -1 : read(fd, image.text, sizeof image.text - 1);
    close(fd);
    if (n <= 0 || image.text[n - 1]) return;
    for (char *at = image.text; at < image.text + n; at += strlen(at) + 1) {
        char *equal = strchr(at, '=');
        if (!equal || equal == at || image.count == IMAGE_ENV) { image.count = 0; return; }
        // The account and its home always belong to the sandbox.
        if (strncmp(at, "HOME=", 5) && strncmp(at, "USER=", 5)) image.pair[image.count++] = at;
    }
}
#endif

static unsigned merge_env(char **env, unsigned count, unsigned defaults, char *pair) {
    size_t name = (size_t)(strchr(pair, '=') - pair) + 1;
    unsigned j = 0;
    while (j < defaults && strncmp(pair, env[j], name)) j++;
    env[j == defaults ? count : j] = pair;
    return count + (j == defaults);
}

struct launch {
    char text[65536];
    char *env[128 + IMAGE_ENV + 16], *argv[256 + 1];
    const char *exe, *cwd;
};

static char *field(char **cursor, char *end) {
    char *s = *cursor;
    char *stop = memchr(s, 0, end - s);
    if (!stop) return NULL;
    *cursor = stop + 1;
    return s;
}

static int prepare(struct launch *l) {
    l->env[0] = "HOME=/workspace";
#ifdef BB_SERVICE
    l->env[1] = "USER=bb-agent";
#else
    l->env[1] = "USER=agent";
#endif
    l->env[2] = "LC_ALL=C";
    l->env[3] = "PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin";
    unsigned defaults = 4;
    for (unsigned i = 0; i < image.count; i++) defaults = merge_env(l->env, defaults, 4, image.pair[i]);
    for (unsigned i = 0; proxied && i < sizeof proxy_env / sizeof *proxy_env; i++)
        defaults = merge_env(l->env, defaults, defaults, proxy_env[i]);
    l->env[defaults] = NULL;
    l->cwd = "";
    l->exe = "/bin/sh";
    l->argv[0] = "sh";
    l->argv[1] = "-c";
    l->argv[2] = l->text;
    l->argv[3] = NULL;
    if (b->op == EXEC) {
        strcpy(l->text, b->arg);
        return 0;
    }
    if (b->arg_bytes < 5 || b->arg_bytes >= sizeof l->text) return EINVAL;
    memcpy(l->text, b->arg, b->arg_bytes);
    char *at = l->text + 4, *end = l->text + b->arg_bytes;
    uint16_t nenv, argc;
    memcpy(&nenv, l->text, 2);
    memcpy(&argc, l->text + 2, 2);
    if (nenv > 128 || argc > 256 || !(l->cwd = field(&at, end))) return EINVAL;
    if (b->op == TERM_OPEN) defaults = merge_env(l->env, defaults, defaults, "TERM=xterm-256color");
    unsigned count = defaults;
    for (unsigned i = 0; i < nenv; i++) {
        char *pair = field(&at, end);
        char *equal = pair ? strchr(pair, '=') : NULL;
        if (!equal || equal == pair) return EINVAL;
        count = merge_env(l->env, count, defaults, pair);
    }
    l->env[count] = NULL;
    if (!argc) {
        l->argv[2] = field(&at, end);
        if (!l->argv[2]) return EINVAL;
    } else {
        for (unsigned i = 0; i < argc; i++)
            if (!(l->argv[i] = field(&at, end))) return EINVAL;
        l->argv[argc] = NULL;
        l->exe = l->argv[0];
        // posix_spawnp searches the caller's PATH. PID 1 has no other
        // users of PATH and supplies an explicit environment on every call.
        if (!strchr(l->exe, '/') && setenv("PATH", l->env[3] + 5, 1)) return errno;
    }
    return at == end ? 0 : EINVAL;
}

static int spawn_command(pid_t *pid, int output, int error, int *exit_code,
                         struct scope *group, int control, int script, int stdin_fd) {
    struct launch l;
    int rc = prepare(&l);
    if (rc) return rc;
    posix_spawn_file_actions_t actions;
    rc = posix_spawn_file_actions_init(&actions);
    if (rc) return rc;
    int dir = -1, input = -1;
    if (*l.cwd) {
        dir = beneath(l.cwd, O_DIRECTORY | O_RDONLY);
        if (dir < 0) rc = errno;
        else rc = posix_spawn_file_actions_addfchdir_np(&actions, dir);
    }
    if (!rc && stdin_fd >= 0) {
        rc = posix_spawn_file_actions_adddup2(&actions, stdin_fd, 0);
    } else if (!rc && control >= 0) {
        rc = posix_spawn_file_actions_adddup2(&actions, control, 3);
        if (!rc && script >= 0) rc = posix_spawn_file_actions_adddup2(&actions, script, 4);
    } else if (!rc && b->length) {
        // Pre-fill a private file. A pipe can deadlock on input exceeding
        // the pipe buffer if the new process produces output before reading.
        input = memfd_create("stdin", MFD_CLOEXEC);
        if (input < 0) rc = errno;
        else if (write(input, b->data, b->length) != b->length || lseek(input, 0, SEEK_SET))
            rc = EIO;
        else rc = posix_spawn_file_actions_adddup2(&actions, input, 0);
    }
    if (!rc) rc = posix_spawn_file_actions_adddup2(&actions, output, 1);
    if (!rc) rc = posix_spawn_file_actions_adddup2(&actions, error, 2);
    if (!rc) {
        scope_enter(group, 1);
        rc = posix_spawnp(pid, l.exe, &actions, NULL, l.argv, l.env);
        scope_enter(group, 0);
        // Keep setup failures distinct from command lookup/exec failures.
        if (rc == ENOENT || rc == ENOTDIR) *exit_code = 127;
        else if (rc == EACCES || rc == ENOEXEC || rc == EISDIR) *exit_code = 126;
    }
    posix_spawn_file_actions_destroy(&actions);
    if (dir >= 0) close(dir);
    if (input >= 0) close(input);
    return rc;
}

// Keep the first limit bytes directly in the mailbox. Only oversized
// streams in tail modes pay for a ring, and no output is spooled to disk.
static void append_tail(uint8_t *base, uint32_t cap, uint32_t *pos,
                        const uint8_t *bytes, uint32_t n) {
    if (n >= cap) {
        memcpy(base, bytes + n - cap, cap);
        *pos = 0;
        return;
    }
    uint32_t chunk = n < cap - *pos ? n : cap - *pos;
    memcpy(base + *pos, bytes, chunk);
    if (n != chunk) memcpy(base, bytes + chunk, n - chunk);
    *pos += n;
    if (*pos >= cap) *pos -= cap;
}

struct capture { uint32_t pos[2]; };

static uint32_t retained_head(void) {
    return b->offset == 2 ? b->limit / 2 : b->offset == 1 ? 0 : b->limit;
}

// Positive for progress, 0 for EOF, -1 if a nonblocking pipe is drained.
static int capture_some(struct capture *c, int i, int fd, size_t max_bytes) {
    uint32_t *len = i ? &b->result.err_len : &b->result.out_len;
    uint64_t *total = i ? &b->result.err_total : &b->result.out_total;
    uint8_t *base = i ? b->err : b->out;
    uint8_t sink[8192];
    uint32_t room = b->limit - *len;
    size_t count = room ? room : sizeof sink;
    if (count > max_bytes) count = max_bytes;
    ssize_t n;
    do {
        n = read(fd, room ? base + *len : sink, count);
    } while (n < 0 && errno == EINTR);
    if (n <= 0) return n < 0 && errno == EAGAIN ? -1 : 0;
    *total += n;
    if (room) *len += n;
    else {
        b->result.flags |= 1u << i;
        uint32_t head = retained_head();
        if (head < b->limit)
            append_tail(base + head, b->limit - head, &c->pos[i], sink, n);
    }
    return (int)n;
}

static int capture_read(struct capture *c, int i, int fd) {
    return capture_some(c, i, fd, SIZE_MAX);
}

static void capture_finish(struct capture *c) {
    // Input has already been consumed. Reuse its space to linearize the ring.
    uint32_t head = retained_head(), tail = b->limit - head;
    for (int i = 0; i < 2; i++) {
        uint32_t pos = c->pos[i];
        if (!pos) continue;
        uint8_t *p = (i ? b->err : b->out) + head;
        memcpy(b->data, p, pos);
        memmove(p, p + pos, tail - pos);
        memcpy(p + tail - pos, b->data, pos);
    }
}

static void execute(void) {
    int out[2], err[2];
    if (pipe2(out, O_CLOEXEC)) return error_reply();
    if (pipe2(err, O_CLOEXEC)) {
        close(out[0]); close(out[1]);
        return error_reply();
    }
    int64_t end = now_ms() + b->timeout_ms;
    pid_t pid;
    int exit_code = 1;
    int rc = spawn_command(&pid, out[1], err[1], &exit_code, &tools, -1, -1, -1);
    close(out[1]); close(err[1]);
    if (rc) {
        close(out[0]); close(err[0]);
        errno = rc;
        error_reply();
        b->result.code = exit_code;
        return;
    }
    int pidfd = syscall(SYS_pidfd_open, pid, 0);
    struct pollfd fds[3] = {{out[0], POLLIN, 0}, {err[0], POLLIN, 0}, {pidfd, POLLIN, 0}};
    struct capture output = {0};
    int status = 0, done = 0;
    for (;;) {
        int64_t left = remaining(end);
        if (left <= 0) {
            b->result.flags |= 4;
            kill_tools();
            break;
        }
        if (!done && waitpid(pid, &status, WNOHANG) == pid) {
            done = 1;
            fds[2].fd = -1;
            // Do not leak orphaned jobs or descriptors into another call.
            kill_tools();
        }
        if (fds[0].fd < 0 && fds[1].fd < 0 && done) break;
        if (poll_for(fds, 3, pidfd < 0 && left > 1 ? 1 : left) <= 0) continue;
        for (int i = 0; i < 2; i++) {
            if (!fds[i].revents) continue;
            if (capture_read(&output, i, fds[i].fd) == 0) fds[i].fd = -1;
        }
    }
    close(out[0]); close(err[0]);
    if (pidfd >= 0) close(pidfd);
    reap_tools(pid);
    capture_finish(&output);
    b->result.code = b->result.flags & 4 ? 124 : exit_status(status);
}

// openat2 RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS. Never block on a FIFO.
static int beneath(const char *path, uint64_t flags) {
    struct open_how how = {.flags = flags | O_CLOEXEC | O_NONBLOCK,
        .resolve = RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS};
    return syscall(SYS_openat2, workspace, path, &how, sizeof how);
}

static ssize_t read_one(const char *path, uint64_t offset, uint8_t *dst, uint32_t limit,
                        uint32_t *flags, uint64_t *total) {
    if (b->op == ORIGINAL && original < 0) { errno = ENOENT; return -1; }
    int fd = b->op == ORIGINAL ? open_tree(original, path, O_RDONLY) :
             beneath(path, O_RDONLY | O_NOFOLLOW);
    if (fd < 0) return -1;
    struct stat s;
    ssize_t n = -1;
    if (!fstat(fd, &s)) {
        if (!S_ISREG(s.st_mode)) errno = EINVAL;
        else n = pread(fd, dst, limit, offset);
    }
    int saved = errno;
    close(fd);
    if (n >= 0) {
        int more = offset + n < (uint64_t)s.st_size;
        if (more) *flags |= 1;
        if (total) *total = more ? (uint64_t)s.st_size - offset : (uint64_t)n;
    }
    errno = saved;
    return n;
}

static void link_target(void) {
    int tree = b->op == ORIGINAL_LINK ? original : workspace;
    if (tree < 0) { errno = ENOENT; return error_reply(); }
    int fd = open_tree(tree, b->arg, O_PATH);
    if (fd < 0) return error_reply();
    char target[4096];
    ssize_t n = readlinkat(fd, "", target, sizeof target);
    int err = errno;
    close(fd);
    if (n < 0 || n >= (ssize_t)sizeof target) {
        errno = n < 0 ? err : ENAMETOOLONG;
        return error_reply();
    }
    if ((uint32_t)n > b->limit) { b->result.flags = 1; n = b->limit; }
    memcpy(b->out, target, n);
    b->result.out_len = n;
}

static void read_file(void) {
    ssize_t n = read_one(b->arg, b->offset, b->out, b->limit, &b->result.flags, &b->result.out_total);
    if (n < 0) return error_reply();
    b->result.out_len = n;
}

// One entry/exit for a group of reads. Each result is two little-endian
// u32s (payload length and flags) followed by bytes or an error message.
static void read_many(void) {
    if (b->length < 4 || !b->offset || b->offset > BB_DATA) goto invalid;
    uint32_t count;
    memcpy(&count, b->data, 4);
    if (!count || count > 128 || count * 8 > b->limit) goto invalid;
    char *cursor = (char *)b->data + 4, *end = (char *)b->data + b->length;
    uint32_t room = b->limit - count * 8;
    for (uint32_t i = 0; i < count; i++) {
        char *path = field(&cursor, end);
        if (!path || !*path) goto invalid;
        uint8_t *record = b->out + b->result.out_len;
        uint32_t cap = b->offset < room ? b->offset : room;
        uint32_t flags = 0;
        ssize_t n = read_one(path, 0, record + 8, cap, &flags, NULL);
        if (n < 0) {
            const char *why = strerror(errno);
            n = strlen(why);
            flags = 2;
            if (n > room) n = room;
            memcpy(record + 8, why, n);
        }
        uint32_t size = n;
        memcpy(record, &size, 4);
        memcpy(record + 4, &flags, 4);
        b->result.out_len += 8 + size;
        room -= size;
    }
    if (cursor == end) return;
invalid:
    b->result.out_len = 0;
    errno = EINVAL;
    error_reply();
}

// Bulk upload chunks belong to one controller call. Other guest jobs can
// still run. The old name remains valid until the final rename.
static struct {
    int fd, dir;
    char name[256];
    mode_t mode;
} upload = {.fd = -1, .dir = -1};
static const char staging[] = ".bloodbox-write";

static void cleanup_upload(void) {
    int saved = errno;
    if (upload.fd >= 0) {
        unlinkat(upload.dir, staging, 0);
        close(upload.fd);
    }
    if (upload.dir >= 0) close(upload.dir);
    upload.fd = upload.dir = -1;
    errno = saved;
}

static int start_upload(char *path, int strict) {
    char *name = strrchr(path, '/');
    if (name) *name++ = 0;
    int dir = strict ? open_tree(workspace, name ? path : ".", O_DIRECTORY | O_PATH) :
                       beneath(name ? path : ".", O_DIRECTORY | O_RDONLY);
    if (dir < 0) return -1;
    upload.dir = dir;
    if (!name) name = path;
    if (strlen(name) >= sizeof upload.name) { errno = ENAMETOOLONG; return -1; }
    strcpy(upload.name, name);
    struct stat previous;
    upload.mode = 0644;
    if (!fstatat(dir, name, &previous, AT_SYMLINK_NOFOLLOW)) {
        if (!S_ISREG(previous.st_mode)) { errno = EINVAL; return -1; }
        upload.mode = previous.st_mode & 0777;
    } else if (errno != ENOENT) return -1;
    upload.fd = openat(dir, staging, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
    return upload.fd;
}

static int upload_part(int op, char *path, const uint8_t *bytes, size_t count, unsigned mode, int strict) {
    if (op == WRITE || op == PUT_START) {
        if (upload.fd >= 0) { errno = EBUSY; goto fail; }
        if (start_upload(path, strict) < 0) goto fail;
        if (mode <= 0777) upload.mode = mode;
    }
    if (upload.fd < 0) { errno = EINVAL; goto fail; }
    ssize_t n = write(upload.fd, bytes, count);
    if (n != (ssize_t)count) {
        if (n >= 0) errno = ENOSPC;
        goto fail;
    }
    if (op == PUT_START || op == PUT_MORE) return 0;
    if (fchmod(upload.fd, upload.mode) ||
        renameat(upload.dir, staging, upload.dir, upload.name)) goto fail;
    close(upload.fd);
    close(upload.dir);
    upload.fd = upload.dir = -1;
    return 0;
fail:
    cleanup_upload();
    return -1;
}

static void write_file(void) {
    if (b->op == PUT_ABORT) return cleanup_upload();
    if (upload_part(b->op, b->arg, b->data, b->length, 01000, 0)) error_reply();
}

#include "mutate.h"
#include "terminal.h"
#include "cell.h"
#include "sequence.h"
#include "jobs.h"
#include "process.h"
#include "local.h"
#include "walk.h"

int main(void) {
    setup();
#ifndef BB_SERVICE
    image_env(); // before any command could replace the file
#endif
    cap_limit(RLIMIT_NPROC, TASK_LIMIT);
    cap_limit(RLIMIT_NOFILE, 512);
    cap_limit(RLIMIT_CORE, 0);
    int frozen = 0;
#if defined(BB_COMPAT) || defined(BB_SERVICE)
    int initial = 1;
#else
    int reclaim = 0, cold = 1;
#endif
    for (;;) {
#ifdef BB_SERVICE
        service_exchange(initial);
        initial = 0;
#elif defined(BB_COMPAT)
        compat_exchange(initial);
        initial = 0;
#else
        CHECK(ioctl(channel, reclaim ? BB_YIELD_REPORT : BB_YIELD, 0));
        reclaim = b->op == TRIM || (cold && (b->op == EXEC || b->op == SPAWN || b->op == EXEC_MANY ||
                                             b->op == PYTHON || b->op == JAVASCRIPT || b->op == SHELL));
        if (reclaim) cold = 0;
#endif
        if (frozen) {
            capabilities(1, 1);
            CHECK(ioctl(data_fd, FITHAW, 0));
            capabilities(0, 1);
            frozen = 0;
        }
        b->result = (struct result){0};
        if (b->realtime_ns) {
            // Mix fresh host entropy before running any tool after a fork.
            capabilities(1, 1);
            uint64_t ns = b->realtime_ns;
            if (!(ns & BB_TIME_ONLY)) {
                struct { int bits, length; uint8_t seed[32]; } pool = {256, 32, {0}};
                memcpy(pool.seed, b->seed, sizeof pool.seed);
                CHECK(ioctl(random_fd, RNDADDENTROPY, &pool));
                CHECK(ioctl(random_fd, RNDRESEEDCRNG, 0));
                explicit_bzero(&pool, sizeof pool);
            }
            ns &= ~BB_TIME_ONLY;
            struct timespec wall = {ns / 1000000000, ns % 1000000000};
            CHECK(clock_settime(CLOCK_REALTIME, &wall));
            capabilities(0, 1);
            explicit_bzero(b->seed, sizeof b->seed);
        }
        if (quiescent && (b->op == JOB_START || b->op == JOB_RESUME || b->op == JOB_PAUSE ||
                          (b->op >= PROCESS_START && b->op <= PROCESS_CLOSE) ||
                          b->op == PYTHON || b->op == JAVASCRIPT || b->op == SHELL)) {
            errno = EBUSY;
            error_reply();
            continue;
        }
        switch (b->op) {
        case EXEC: case SPAWN: execute(); break;
        case EXEC_MANY: execute_many(); break;
        case PYTHON: case JAVASCRIPT: case SHELL: case CELL_CLOSE: run_cell(); break;
        case JOB_START: case JOB_POLL: case JOB_STOP: case JOB_PAUSE: case JOB_RESUME: job_io(); break;
        case JOB_LIST: list_jobs(); break;
        case PROCESS_START: case PROCESS_IO: case PROCESS_SIGNAL: case PROCESS_CLOSE:
            process_request(); break;
        case PROCESS_LIST: list_processes(); break;
        case QUIESCE:
            if (pause_writers()) error_reply();
            break;
        case THAW: thaw_writers(); break;
        case WAIT_PORT: case TCP: loopback_io(); break;
        case STREAM_OPEN: case STREAM_IO: case STREAM_CLOSE: connection_io(); break;
        case STREAM_LIST: list_connections(); break;
        case READ: case ORIGINAL: read_file(); break;
        case READ_MANY: read_many(); break;
        case MUTATE: mutate(); break;
        case READLINK: case ORIGINAL_LINK: link_target(); break;
        case FIND: case SEARCH: case CHANGES: walk_workspace(); break;
        case TERM_OPEN: case TERM_IO: case TERM_CLOSE: terminal_io(); break;
        case WRITE: case PUT_START: case PUT_MORE: case PUT_END: case PUT_ABORT:
            write_file(); break;
        case ADVANCE: {
            struct timespec left = {b->timeout_ms/1000, (b->timeout_ms%1000)*1000000L};
            while (nanosleep(&left, &left) && errno == EINTR) {}
            reap_zombies();
            break;
        }
        case PING: case TRIM: break;
        case VOLUME_FREEZE: {
            if (data_fd < 0) { errno = ENODEV; error_reply(); break; }
            capabilities(1, 1);
            frozen = ioctl(data_fd, FIFREEZE, 0) == 0;
            if (!frozen) error_reply();
            capabilities(0, 1);
            break;
        }
        default: errno = EINVAL; error_reply();
        }
    }
}
