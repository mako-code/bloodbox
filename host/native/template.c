// Memory templates use a single, private Unix socket inherited from the
// trusted controller. No socket creation, listeners or network access.
#define _GNU_SOURCE
#include "machine.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#define SEALS (F_SEAL_WRITE | F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL)
static int channel = -1;
static int imported = -1;
static int seed_ram;
static int awaited; // the source VM is still writing the template

static int sealed(int fd) {
    int seals = fcntl(fd, F_GET_SEALS);
    return seals >= 0 && (seals & SEALS) == SEALS;
}

static int provided(const char *key) {
    const char *s = getenv(key);
    if (!s) return -1;
    char *tail = NULL;
    long n = strtol(s, &tail, 10);
    if (*tail || n < 3 || n > INT_MAX || fcntl((int)n, F_GETFD) < 0) return -2;
    return (int)n;
}

int bb_channel(int *seed) {
    channel = provided("BLOODBOX_TEMPLATE_CHANNEL");
    imported = provided("BLOODBOX_TEMPLATE_FD");
    if (channel == -2 || imported == -2) return -2;
    if (channel >= 0) {
        int type;
        socklen_t len = sizeof type;
        if (getsockopt(channel, SOL_SOCKET, SO_DOMAIN, &type, &len) || type != AF_UNIX ||
            getsockopt(channel, SOL_SOCKET, SO_TYPE, &type, &len) || type != SOCK_SEQPACKET)
            return -2;
    }
    int file = provided("BLOODBOX_TEMPLATE_FILE_FD");
    if (file == -2 || (file >= 0 && imported >= 0)) return -2;
    if (file >= 0) {
        // A separate opt-in path for the trusted controller's private
        // filesystem checkpoint. Never relax the memory file seal checks.
        // Require an unlinked, read-only inode and a read-only descriptor.
        struct stat st;
        int flags = fcntl(file, F_GETFL);
        if (flags < 0 || (flags & (O_ACCMODE | O_PATH)) != O_RDONLY ||
            fstat(file, &st) || !S_ISREG(st.st_mode) || st.st_nlink ||
            (st.st_mode & 07777) != 0400 || st.st_uid != geteuid() ||
            st.st_size < RAM_OFFSET) return -2;
        imported = file;
    } else if (imported >= 0) {
        awaited = getenv("BLOODBOX_TEMPLATE_WAIT") != NULL;
        if (awaited ? channel < 0 : !sealed(imported)) return -2;
    }
    int plan = provided("BLOODBOX_PLAN_FD");
    if (plan == -2) return -2;
    if (plan >= 0) {
        if (awaited || !sealed(plan) || getenv("BLOODBOX_TRACE") ||
            bb_import_plan(plan, imported)) return -2;
        // close_ambient drops the descriptor before confinement.
    }
    int ram = provided("BLOODBOX_SEED_RAM_FD");
    if (ram == -2) return -2;
    if (ram >= 0) {
        int flags = fcntl(ram, F_GETFL);
        int seals = fcntl(ram, F_GET_SEALS);
        struct stat st;
        if (imported >= 0 || channel < 0 || flags < 0 || (flags & O_ACCMODE) != O_RDWR ||
            (flags & O_APPEND) || seals < 0 || (seals & SEALS) || fstat(ram, &st) ||
            !S_ISREG(st.st_mode) || st.st_nlink || st.st_uid != geteuid() ||
            (st.st_mode & 0077) || st.st_size) return -2;
        seed_ram = ram;
    }
    // Both kinds of boot use exactly one inherited memory descriptor.
    *seed = seed_ram ? seed_ram : imported;
    return channel;
}

int bb_take_seed_ram(void) {
    int fd = seed_ram;
    seed_ram = 0;
    return fd;
}

// One byte without a descriptor says that the template is complete. The end of
// the channel means that it never will be.
static int await_template(void) {
    struct pollfd wait[2] = {{.fd = channel, .events = POLLIN}, {.fd = -1}};
    while (poll(wait, 2, -1) < 0)
        if (errno != EINTR) return -1;
    char ready;
    struct iovec vec = {&ready, 1};
    struct msghdr msg = {.msg_iov = &vec, .msg_iovlen = 1};
    ssize_t n = recvmsg(channel, &msg, MSG_CMSG_CLOEXEC | MSG_DONTWAIT);
    return n == 1 && ready == 'S' && !(msg.msg_flags & (MSG_CTRUNC | MSG_TRUNC)) &&
        sealed(imported) ? 0 : -1;
}

// A controller-supplied template applies to the initial boot only. Returns -1
// without one. A lost template stays an error, -2, because a start without it
// would be a fresh VM.
int bb_take_template(void) {
    if (awaited && await_template()) {
        close(imported);
        imported = -2;
    }
    awaited = 0;
    int fd = imported;
    if (fd >= 0) imported = -1;
    return fd;
}

// Whether the template for the next start depends on a boot state.
int bb_waiting_layer(void) {
    int fd = bb_take_template();
    if (fd < 0) return 0;
    imported = fd;
    return bb_layered(fd);
}

// Offer the same template to the next start as well.
int bb_keep_template(int fd) {
    int copy = fcntl(fd, F_DUPFD_CLOEXEC, 3);
    imported = copy < 0 ? -2 : copy;
    return copy < 0 ? -1 : 0;
}

// A source descriptor must already be immutable. A destination must be
// empty, anonymous and sealable. Never accept a linked filesystem path.
int bb_received_file(char expected, int sealed, uint64_t *size) {
    if (channel < 0) return -1;
    char opcode;
    struct iovec vec = {&opcode, 1};
    union { struct cmsghdr align; char data[CMSG_SPACE(sizeof(int))]; } buf = {0};
    struct msghdr msg = {
        .msg_iov = &vec, .msg_iovlen = 1, .msg_control = buf.data,
        .msg_controllen = sizeof buf.data
    };
    ssize_t n = recvmsg(channel, &msg, MSG_CMSG_CLOEXEC | MSG_DONTWAIT);
    if (n < 0) return -1;
    int fd = -1, count = 0;
    for (struct cmsghdr *c = CMSG_FIRSTHDR(&msg); c; c = CMSG_NXTHDR(&msg, c)) {
        if (c->cmsg_level != SOL_SOCKET || c->cmsg_type != SCM_RIGHTS) continue;
        size_t bytes = c->cmsg_len - CMSG_LEN(0);
        for (size_t i = 0; i + sizeof(int) <= bytes; i += sizeof(int)) {
            int received;
            memcpy(&received, CMSG_DATA(c) + i, sizeof received);
            if (++count == 1) fd = received;
            else close(received);
        }
    }
    if (fd < 0) return -1;
    struct stat s;
    int seals = fcntl(fd, F_GET_SEALS);
    int ok = n == 1 && opcode == expected && count == 1 && !(msg.msg_flags & (MSG_CTRUNC | MSG_TRUNC)) &&
        !fstat(fd, &s) && S_ISREG(s.st_mode) && !s.st_nlink && s.st_size >= 0 &&
        s.st_uid == geteuid() && !(s.st_mode & 0077) && seals >= 0 &&
        (sealed ? ((seals & SEALS) == SEALS) : (!s.st_size && !(seals & SEALS)));
    if (!ok) { close(fd); return -1; }
    if (size) *size = s.st_size;
    return fd;
}

int bb_seal(int fd) {
    return fcntl(fd, F_ADD_SEALS, SEALS);
}

int bb_export(struct machine *m, const struct training *opt, int layered) {
    int fd = bb_received_file('T', 0, NULL);
    if (fd < 0) return -1;
    int rc = m ? bb_save_template(m, fd, opt, layered) : -1;
    if (!rc) rc = bb_seal(fd);
    close(fd);
    return rc;
}
