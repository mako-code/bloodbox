/* Checkpoint files for a VMM that may not open any.
 *
 * The VMM is sandboxed before it sees user input. This small sibling, forked first and holding no guest
 * state, creates, clones and opens checkpoint files on its behalf and passes back descriptors. All it accepts
 * is an operation, a validated name and descriptors, so a guest escape gains no more than the checkpoints of
 * its own image. It exits, and removes anything unfinished, when the VMM goes away for whatever reason.
 *
 * A template is a checkpoint whose files never have a name for longer than it takes to open them. The helper keeps read-only
 * descriptors and sends them to the controller that started us, over a socket that the VMM does not have. */
#include "vmm.h"
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/clonefile.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

struct msg { uint32_t op; char name[CK_NAME]; };
static int chan = -1;
/* All that a checkpoint may consist of; the last name is from before 0.4.0. */
static const char *const files[] = {"state", "ram", "disk.img", "blocks0", "blocks1", "blocks2", "blocks3", "overlay"};
#define NFILES (sizeof files / sizeof *files)
_Static_assert(NFILES == CK_FDS + 1, "one name per descriptor");

bool ck_name_ok(const char *s)
{
    size_t n = strnlen(s, CK_NAME);
    if (!n || n == CK_NAME) return false;
    for (; *s; s++) if (!((*s >= 'a' && *s <= 'z') || (*s >= 'A' && *s <= 'Z') || (*s >= '0' && *s <= '9') || *s == '-' || *s == '_')) return false;
    return true;
}

static bool send_msg(int s, const void *p, size_t n, const int *fd, int nfd, int flags)
{
    struct iovec v = {(void *)(uintptr_t)p, n};
    union { struct cmsghdr h; char b[CMSG_SPACE(CK_FDS * sizeof(int))]; } c = {0};
    struct msghdr m = {.msg_iov = &v, .msg_iovlen = 1};
    if (nfd) {
        m.msg_control = c.b; m.msg_controllen = (socklen_t)CMSG_SPACE((size_t)nfd * sizeof(int));
        struct cmsghdr *h = CMSG_FIRSTHDR(&m);
        h->cmsg_level = SOL_SOCKET; h->cmsg_type = SCM_RIGHTS; h->cmsg_len = (socklen_t)CMSG_LEN((size_t)nfd * sizeof(int));
        memcpy(CMSG_DATA(h), fd, (size_t)nfd * sizeof(int));
    }
    ssize_t r;
    do r = sendmsg(s, &m, flags); while (r < 0 && errno == EINTR);
    return r == (ssize_t)n;
}
/* Messages are small and strictly alternate, so each one arrives whole. */
static bool recv_msg(int s, void *p, size_t n, int fd[CK_FDS], int *nfd)
{
    struct iovec v = {p, n};
    union { struct cmsghdr h; char b[CMSG_SPACE(CK_FDS * sizeof(int))]; } c;
    struct msghdr m = {.msg_iov = &v, .msg_iovlen = 1, .msg_control = c.b, .msg_controllen = sizeof c.b};
    ssize_t r;
    *nfd = 0;
    do r = recvmsg(s, &m, MSG_WAITALL); while (r < 0 && errno == EINTR);
    if (r <= 0) return false;
    for (struct cmsghdr *h = CMSG_FIRSTHDR(&m); h; h = CMSG_NXTHDR(&m, h)) {
        if (h->cmsg_level != SOL_SOCKET || h->cmsg_type != SCM_RIGHTS) continue;
        *nfd = (int)((h->cmsg_len - CMSG_LEN(0)) / sizeof(int));
        if (*nfd > CK_FDS) *nfd = CK_FDS;
        memcpy(fd, CMSG_DATA(h), (size_t)*nfd * sizeof(int));
        for (int i = 0; i < *nfd; i++) fcntl(fd[i], F_SETFD, FD_CLOEXEC);
    }
    return r == (ssize_t)n && !(m.msg_flags & MSG_CTRUNC);
}

/* ---- file work, also used directly by processes that are not sandboxed yet ---- */
static void remove_dir(const char *dir)
{
    char p[PATH_MAX];
    for (size_t i = 0; i < NFILES; i++) { snprintf(p, sizeof p, "%s/%s", dir, files[i]); unlink(p); }
    rmdir(dir);
}
/* An empty file, or with from >= 0 a clone of that one, without a name, to read and write. *ro: a second descriptor that cannot write. */
static int scratch(const char *home, int from, int *ro)
{
    char p[PATH_MAX];
    snprintf(p, sizeof p, "%s/tmp/ck.%d.%08x", home, getpid(), arc4random());
    int r = from < 0 ? open(p, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600) :
        fclonefileat(from, AT_FDCWD, p, 0) ? -1 : open(p, O_RDWR | O_CLOEXEC | O_NOFOLLOW);
    if (r < 0) { int x = errno; if (from >= 0) unlink(p); errno = x; return -1; }
    if (ro && (*ro = open(p, O_RDONLY | O_CLOEXEC | O_NOFOLLOW)) < 0) { int x = errno; close(r); r = -1; errno = x; }
    int e = errno;
    unlink(p);
    errno = e;
    return r;
}
int ck_scratch(const char *home) { return scratch(home, -1, NULL); }
/* Only a SIGKILL between creating and unlinking one leaves such a file behind. The next VM with checkpoints clears it away. */
static void sweep(const char *home)
{
    char p[PATH_MAX];
    snprintf(p, sizeof p, "%s/tmp", home);
    DIR *d = opendir(p);
    for (struct dirent *e; d && (e = readdir(d)); ) {
        int pid, end = 0;
        unsigned x;
        if (sscanf(e->d_name, "ck.%d.%8x%n", &pid, &x, &end) != 2 || e->d_name[end] || pid <= 1 || !kill(pid, 0) || errno != ESRCH) continue;
        unlinkat(dirfd(d), e->d_name, 0);
    }
    if (d) closedir(d);
}
int ck_open(const char *home, const char *image, const char *name, int fd[CK_FDS], int *n)
{
    char p[PATH_MAX];
    for (*n = 0; *n < CK_FDS; ++*n) {
        snprintf(p, sizeof p, "%s/checkpoints/%s/%s/%s", home, image, name, files[*n]);
        if ((fd[*n] = open(p, O_RDONLY | O_CLOEXEC | O_NOFOLLOW)) >= 0) continue;
        if (errno == ENOENT && *n > 3) return 0;
        int e = errno;
        while (*n) close(fd[--*n]);
        return e;
    }
    return 0;
}
int ck_delete(const char *home, const char *image, const char *name)
{
    char p[PATH_MAX], q[PATH_MAX];
    snprintf(p, sizeof p, "%s/checkpoints/%s/%s", home, image, name);
    snprintf(q, sizeof q, "%s/checkpoints/%s/.del.%d.%08x", home, image, getpid(), arc4random());
    if (rename(p, q)) return errno; /* vanishes at once; running branches keep their open files */
    remove_dir(q);
    return 0;
}
/* The base disk never changes in place, so a hard link is enough and keeps it cached once. */
static bool link_base(const char *home, const char *image, int base, const char *to)
{
    struct stat a, b;
    if (fstat(base, &a)) return false;
    for (int i = 0; i < 2; i++) {
        char p[PATH_MAX];
        snprintf(p, sizeof p, i ? "%s/snapshots/%s/disk.img" : "%s/images/%s.img", home, image);
        if (stat(p, &b) || a.st_ino != b.st_ino || a.st_dev != b.st_dev || link(p, to)) continue;
        if (!stat(to, &b) && a.st_ino == b.st_ino) return true;
        unlink(to); /* replaced between the two calls */
    }
    return !fclonefileat(base, AT_FDCWD, to, 0);
}

static __attribute__((noreturn)) void serve(int s, const char *home, const char *image, int controller)
{
    char dir[PATH_MAX], tmp[PATH_MAX] = "", p[PATH_MAX], q[PATH_MAX];
    struct msg m;
    int in[CK_FDS], nin, out[CK_FDS], nout, keep[CK_FDS], nkeep = 0; /* keep: the template being made, in the order of files[] */
    int late[CK_FDS], nlate = 0; /* what the VMM writes to. macOS takes milliseconds for the last close of a file that was just written, so that one is here, after the template is sent */
    sweep(home);
    snprintf(dir, sizeof dir, "%s/checkpoints", home); mkdir(dir, 0700);
    snprintf(dir, sizeof dir, "%s/checkpoints/%s", home, image); mkdir(dir, 0700);
    while (recv_msg(s, &m, sizeof m, in, &nin)) {
        int32_t e = 0;
        nout = 0;
        bool named = m.op == CK_CREATE || m.op == CK_COMMIT || m.op == CK_OPEN || m.op == CK_DELETE;
        if (named && !ck_name_ok(m.name)) e = EINVAL;
        else switch (m.op) {
        case CK_SCRATCH: if ((out[0] = ck_scratch(home)) < 0) e = errno; else nout = 1; break;
        case CK_CREATE: { /* in: base, block files to clone. out: state, ram and the clones or, when there is nothing to clone, an empty block file */
            struct stat st;
            if (nin < 1 || nin > 1 + COW_FILES || *tmp) { e = EINVAL; break; }
            snprintf(p, sizeof p, "%s/%s", dir, m.name);
            if (!lstat(p, &st)) { e = EEXIST; break; }
            snprintf(tmp, sizeof tmp, "%s/.new.%d", dir, getpid());
            if (mkdir(tmp, 0700)) { e = errno; *tmp = 0; break; }
            for (nout = 0; nout < (nin == 1 ? 3 : 2); nout++) {
                snprintf(p, sizeof p, "%s/%s", tmp, files[nout < 2 ? nout : 3]);
                if ((out[nout] = open(p, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0600)) < 0) { e = errno; break; }
            }
            for (int i = 1; i < nin && !e; i++) {
                snprintf(p, sizeof p, "%s/%s", tmp, files[2 + i]);
                if (fclonefileat(in[i], AT_FDCWD, p, 0) || (out[nout] = open(p, O_RDWR | O_CLOEXEC | O_NOFOLLOW)) < 0) e = errno; else nout++;
            }
            snprintf(q, sizeof q, "%s/disk.img", tmp);
            if (!e && !link_base(home, image, in[0], q)) e = errno ? errno : EIO;
            if (e) { remove_dir(tmp); *tmp = 0; }
            break;
        }
        case CK_COMMIT:
            if (!*tmp) { e = EINVAL; break; }
            for (int i = 3; i < 3 + COW_FILES && !e; i++) { /* cloned blocks may still be in the file cache only */
                snprintf(p, sizeof p, "%s/%s", tmp, files[i]);
                int f = open(p, O_RDONLY | O_CLOEXEC);
                if (f < 0) break;
                if (fsync(f)) e = errno;
                close(f);
            }
            if (e) { remove_dir(tmp); *tmp = 0; break; }
            snprintf(p, sizeof p, "%s/%s", dir, m.name);
            if (renameatx_np(AT_FDCWD, tmp, AT_FDCWD, p, RENAME_EXCL)) { e = errno; remove_dir(tmp); }
            *tmp = 0;
            break;
        case CK_ABORT:
            if (*tmp) remove_dir(tmp);
            *tmp = 0;
            while (nkeep) close(keep[--nkeep]);
            break;
        case CK_TEMPLATE: { /* in: as for CK_CREATE. out: state, ram and the clones to write or, if there is nothing to clone, an empty block file to write and the same to read */
            if (controller < 0) { e = ENOTSUP; break; }
            if (nin < 1 || nin > 1 + COW_FILES || nkeep || nlate) { e = EINVAL; break; }
            for (int i = 0; i < (nin == 1 ? 3 : 2) && !e; i++) {
                int ro;
                if ((out[nout] = scratch(home, -1, &ro)) < 0) { e = errno; break; }
                nout++;
                if (i == 2 && (keep[nkeep++] = dup(in[0])) < 0) { e = errno; nkeep--; close(ro); break; }
                keep[nkeep++] = ro;
            }
            if (nin > 1 && !e) { if ((keep[nkeep] = dup(in[0])) < 0) e = errno; else nkeep++; }
            for (int i = 1; i < nin && !e; i++) { if ((out[nout] = scratch(home, in[i], &keep[nkeep])) < 0) e = errno; else { nout++; nkeep++; } }
            for (int i = 3; i < nkeep && nin == 1 && !e; i++) { if ((out[nout] = dup(keep[i])) < 0) e = errno; else nout++; }
            if (e) while (nkeep) close(keep[--nkeep]);
            break;
        }
        case CK_SEND: /* the VMM has closed what it could write to, and late is never written: nobody changes the files any more */
            if (nkeep < 4) { e = EINVAL; break; }
            if (!send_msg(controller, "T", 1, keep, nkeep, MSG_DONTWAIT)) e = errno ? errno : EIO;
            while (nkeep) close(keep[--nkeep]);
            break;
        case CK_OPEN: if ((e = ck_open(home, image, m.name, out, &nout))) nout = 0; break;
        case CK_DELETE: e = ck_delete(home, image, m.name); break;
        default: e = EINVAL;
        }
        for (int i = 0; i < nin; i++) close(in[i]);
        bool ok = send_msg(s, &e, sizeof e, out, e ? 0 : nout, 0);
        for (int i = 0; i < nout; i++) if (m.op == CK_TEMPLATE && !e) late[nlate++] = out[i]; else close(out[i]);
        if (m.op == CK_SEND || m.op == CK_ABORT) while (nlate) close(late[--nlate]);
        if (!ok) break;
    }
    if (*tmp) remove_dir(tmp);
    _exit(0);
}

void broker_start(const char *home, const char *image, int controller, const int *not_ours, int n)
{
    int s[2];
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, s)) fatal("socketpair: %s", strerror(errno));
    fcntl(s[0], F_SETFD, FD_CLOEXEC); fcntl(s[1], F_SETFD, FD_CLOEXEC);
    pid_t pid = fork();
    if (pid < 0) fatal("fork: %s", strerror(errno));
    if (!pid) {
        close(s[0]); close(0); close(1); /* our caller must see EOF as soon as the VMM is gone */
        open("/dev/null", O_RDWR); open("/dev/null", O_RDWR);
        while (n--) close(not_ours[n]);
        serve(s[1], home, image, controller);
    }
    close(s[1]);
    chan = s[0];
}
/* The files of a template from the controller: how many, or -1 when it has ended or changed its mind. It sends no request before them, so
 * that anything on stdin alone is its end. That the other side of the socket is gone does not wake who waits already, so look again at times,
 * less and less often: the wait for a next fork may be long. */
int ck_receive(int controller, int fd[CK_FDS])
{
    struct pollfd p[2] = {{controller, POLLIN, 0}, {0, POLLIN, 0}};
    char tag = 0;
    int n;
    for (int r = 0, ms = 500; r <= 0; ms = ms < 60000 ? 2 * ms : ms) if ((r = poll(p, 2, ms)) < 0 && errno != EINTR) return -1;
    if (!p[0].revents) return -1;
    if (recv_msg(controller, &tag, 1, fd, &n) && tag == 'T') return n;
    return tag || n ? 0 : -1;
}
/* Returns 0 or an errno. *nout: descriptors that out has room for, then the number received. */
int broker_call(uint32_t op, const char *name, const int *in, int nin, int *out, int *nout)
{
    struct msg m = {.op = op};
    int fd[CK_FDS], n;
    int32_t e;
    if (chan < 0) return ENOTSUP;
    if (name) strlcpy(m.name, name, sizeof m.name);
    if (!send_msg(chan, &m, sizeof m, in, nin, 0) || !recv_msg(chan, &e, sizeof e, fd, &n)) return EPIPE;
    if (!e && n > (nout ? *nout : 0)) e = EPROTO;
    if (e) { while (n--) close(fd[n]); return e; }
    for (int i = 0; i < n; i++) out[i] = fd[i];
    if (nout) *nout = n;
    return 0;
}
