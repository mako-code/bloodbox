/* Benchmark-only PID 1 shared by the direct VMM baselines.
 *
 * Mounts the squashfs on /dev/vda read-only, puts tmpfs on /tmp, chroots,
 * connects over vsock or virtio-serial and serves requests as uid 1000.
 *
 * Request:  u8 op, u32 len, payload.  op 'x': /bin/sh -c payload; 'r': read path.
 * Response: i32 exit, u32 stdout_len, u32 stderr_len, stdout, stderr.
 * Integers are little-endian. exit is the shell status (128+N for signal N);
 * for 'r' it is 0 or an errno.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <poll.h>
#include <spawn.h>
#include <stdint.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/reboot.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
#include <linux/vm_sockets.h>

#define PORT 5000
#define MAX_REQ 65536
#define MAX_OUT (1 << 20) /* per stream; excess output is an error */

struct reply { int32_t status; uint32_t out, err; };

static char request[MAX_REQ + 1];
static char message[sizeof(struct reply) + 2 * MAX_OUT];
static char errbuf[MAX_OUT];

static void die(const char *what)
{
    /* Visible with --debug. The reset makes Firecracker exit. */
    dprintf(2, "fc-init: %s: %s\n", what, strerror(errno));
    sync();
    reboot(RB_AUTOBOOT);
    _exit(1);
}

static int read_all(int fd, void *p, size_t n)
{
    for (size_t off = 0; off < n;) {
        ssize_t r = read(fd, (char *)p + off, n - off);
        if (r < 0 && errno == EINTR) continue;
        if (r <= 0) return -1;
        off += r;
    }
    return 0;
}

static int write_all(int fd, const void *p, size_t n)
{
    for (size_t off = 0; off < n;) {
        ssize_t r = write(fd, (const char *)p + off, n - off);
        if (r < 0 && errno == EINTR) continue;
        if (r <= 0) return -1;
        off += r;
    }
    return 0;
}

/* Read until EOF. Returns 0, or an errno (EFBIG past MAX_OUT). */
static int slurp(int fd, char *buf, uint32_t *len)
{
    char extra;
    for (;;) {
        size_t room = MAX_OUT - *len;
        ssize_t r = read(fd, room ? buf + *len : &extra, room ? room : 1);
        if (r < 0 && errno == EINTR) continue;
        if (r < 0) return errno;
        if (r == 0) return 0;
        if (!room) return EFBIG;
        *len += r;
    }
}

static int run(const char *command, char *out, struct reply *rep)
{
    static char *const env[] = {
        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME=/tmp", NULL };
    char *const argv[] = { "sh", "-c", (char *)command, NULL };
    int o[2], e[2], status, rc;
    pid_t pid;
    posix_spawn_file_actions_t fa;

    if (pipe2(o, O_CLOEXEC) || pipe2(e, O_CLOEXEC)) return -1;
    posix_spawn_file_actions_init(&fa);
    posix_spawn_file_actions_addopen(&fa, 0, "/dev/null", O_RDONLY, 0);
    posix_spawn_file_actions_adddup2(&fa, o[1], 1);
    posix_spawn_file_actions_adddup2(&fa, e[1], 2);
    rc = posix_spawn(&pid, "/bin/sh", &fa, NULL, argv, env);
    posix_spawn_file_actions_destroy(&fa);
    close(o[1]);
    close(e[1]);
    if (rc) {
        close(o[0]);
        close(e[0]);
        rep->status = 127;
        return 0;
    }

    struct pollfd p[2] = { { o[0], POLLIN, 0 }, { e[0], POLLIN, 0 } };
    char *buf[2] = { out, errbuf };
    uint32_t len[2] = { 0, 0 };
    int open_fds = 2, overflow = 0;
    while (open_fds) {
        if (poll(p, 2, -1) < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        for (int i = 0; i < 2; i++) {
            char drop[512];
            if (p[i].fd < 0 || !p[i].revents) continue;
            size_t room = MAX_OUT - len[i];
            ssize_t r = read(p[i].fd, room ? buf[i] + len[i] : drop,
                             room ? room : sizeof drop);
            if (r < 0 && errno == EINTR) continue;
            if (r <= 0) {
                close(p[i].fd);
                p[i].fd = -1;
                open_fds--;
            } else if (room) {
                len[i] += r;
            } else {
                overflow = 1;
            }
        }
    }
    while (waitpid(pid, &status, 0) < 0)
        if (errno != EINTR) return -1;
    rep->out = len[0];
    rep->err = len[1];
    rep->status = overflow ? 125
                : WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
    return 0;
}

static void serve(int sock)
{
    struct __attribute__((packed)) { uint8_t op; uint32_t len; } h;
    char *out = message + sizeof(struct reply);

    while (!read_all(sock, &h, sizeof h)) {
        struct reply rep = { 0, 0, 0 };
        if (h.len > MAX_REQ || read_all(sock, request, h.len)) return;
        request[h.len] = 0;
        if (h.op == 'x') {
            if (run(request, out, &rep)) return;
        } else if (h.op == 'r') {
            int fd = open(request, O_RDONLY | O_CLOEXEC);
            rep.status = fd < 0 ? errno : slurp(fd, out, &rep.out);
            if (fd >= 0) close(fd);
        } else {
            return;
        }
        memcpy(message, &rep, sizeof rep);
        memcpy(out + rep.out, errbuf, rep.err);
        /* One write, so the reply is not split into needless packets. */
        if (write_all(sock, message, sizeof rep + rep.out + rep.err)) return;
    }
}

int main(void)
{
    struct sockaddr_vm host = { .svm_family = AF_VSOCK, .svm_port = PORT,
                                .svm_cid = VMADDR_CID_HOST };
    const unsigned long safe = MS_NOSUID | MS_NODEV;

    mkdir("/dev", 0755);
    mkdir("/new", 0755);
    if (mount("dev", "/dev", "devtmpfs", MS_NOSUID, NULL)) die("devtmpfs");
    /* Without a console the kernel starts init with fds 0-2 closed. */
    int fd;
    while ((fd = open("/dev/null", O_RDWR)) >= 0 && fd < 3) {}
    close(fd);
    if (mount("/dev/vda", "/new", "squashfs", MS_RDONLY | safe, NULL)) die("squashfs");
    if (mount("dev", "/new/dev", "devtmpfs", MS_NOSUID, NULL)) die("dev");
    if (mount("proc", "/new/proc", "proc", safe | MS_NOEXEC, NULL)) die("proc");
#ifdef BB_STRESS
    if (mount("sys", "/new/sys", "sysfs", safe | MS_RDONLY | MS_NOEXEC, NULL)) die("sysfs");
#endif
    if (mount("tmp", "/new/tmp", "tmpfs", safe, "mode=1777")) die("tmpfs");
    if (chroot("/new") || chdir("/")) die("chroot");

    pid_t pid = fork();
    if (pid < 0) die("fork");
    if (!pid) {
        int serial = getenv("bench_serial") != NULL;
        int sock = -1, listener = -1;
        if (serial) {
            // udev is absent. Wait for the port notification from the host.
            for (int i = 0; i < 1000; i++) {
                sock = open(getenv("bench_krun") ? "/dev/vport0p0" : "/dev/vport1p1",
                            O_RDWR | O_CLOEXEC);
                if (sock >= 0 || errno != ENOENT) break;
                usleep(1000);
            }
            if (sock < 0) die("virtio-serial");
        }
        if (setgroups(0, NULL) || setresgid(1000, 1000, 1000) ||
            setresuid(1000, 1000, 1000) || prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)) {
            dprintf(2, "fc-init: drop privileges: %s\n", strerror(errno));
            _exit(1);
        }
        if (serial) {
            if (write_all(sock, "V", 1)) _exit(1);
        } else {
            if (getenv("bench_snapshot")) {
                // Established vsock sessions reset on restore. Keep a guest
                // listener for the replacement host connection.
                struct sockaddr_vm local = {.svm_family = AF_VSOCK,
                    .svm_port = PORT + 1, .svm_cid = VMADDR_CID_ANY};
                listener = socket(AF_VSOCK, SOCK_STREAM | SOCK_CLOEXEC, 0);
                if (listener < 0 || bind(listener, (struct sockaddr *)&local, sizeof local) ||
                    listen(listener, 4)) _exit(1);
            }
            sock = socket(AF_VSOCK, SOCK_STREAM | SOCK_CLOEXEC, 0);
            if (sock < 0 || connect(sock, (struct sockaddr *)&host, sizeof host)) {
                dprintf(2, "fc-init: vsock: %s\n", strerror(errno));
                _exit(1);
            }
        }
        serve(sock);
        while (listener >= 0) {
            close(sock);
            sock = accept4(listener, NULL, NULL, SOCK_CLOEXEC);
            if (sock < 0) break;
            serve(sock);
        }
        _exit(0);
    }
    /* Reap orphans. Reset the VM when the server ends, e.g. the host hung up. */
    for (;;) {
        pid_t got = wait(NULL);
        if (got == pid || (got < 0 && errno == ECHILD)) break;
    }
    errno = 0;
    die("server ended");
}
