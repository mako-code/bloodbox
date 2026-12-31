// Node-API support for descriptor transfers and the Linux shared channel.
// JavaScript owns exported descriptors. The channel owns its mapping and
// input socket until its last request, cancellation or controller exit.
#define _GNU_SOURCE
#define NAPI_VERSION 8
#include <node_api.h>
#include <errno.h>
#include <fcntl.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>
#ifdef __linux__
#include <sys/mman.h>
#endif

static napi_value error(napi_env env, const char *why) {
    napi_throw_error(env, NULL, why);
    return NULL;
}

static int arguments(napi_env env, napi_callback_info info, int *out, size_t count) {
    napi_value args[8];
    size_t n = count;
    if (napi_get_cb_info(env, info, &n, args, NULL, NULL) != napi_ok || n != count) return -1;
    for (size_t i = 0; i < count; i++) {
        int32_t fd;
        double value;
        if (napi_get_value_int32(env, args[i], &fd) != napi_ok || fd < 3 ||
            napi_get_value_double(env, args[i], &value) != napi_ok || value != fd) return -1;
        out[i] = fd;
    }
    return 0;
}

static napi_value descriptors(napi_env env, int *fds, unsigned n, int valid) {
    napi_value array, fd;
    if (!valid || napi_create_array_with_length(env, n, &array) != napi_ok) goto fail;
    for (unsigned i = 0; i < n; i++) {
        if (fds[i] < 3 || fcntl(fds[i], F_SETFD, FD_CLOEXEC) ||
            napi_create_int32(env, fds[i], &fd) != napi_ok ||
            napi_set_element(env, array, i, fd) != napi_ok) goto fail;
    }
    return array;
fail:
    for (unsigned i = 0; i < n; i++) close(fds[i]);
    return error(env, "Invalid or incomplete template descriptors");
}

static napi_value pair(napi_env env, napi_callback_info info) {
    (void)info;
    int fds[2];
#ifdef __linux__
    int type = SOCK_SEQPACKET | SOCK_CLOEXEC;
#else
    int type = SOCK_DGRAM;
#endif
    if (socketpair(AF_UNIX, type, 0, fds)) return error(env, "Cannot create template channel");
    return descriptors(env, fds, 2, 1);
}

#ifdef __linux__
static int memory_file(const char *name) {
    unsigned flags = MFD_CLOEXEC | MFD_ALLOW_SEALING;
#ifdef MFD_NOEXEC_SEAL
    flags |= MFD_NOEXEC_SEAL;
#endif
    int fd = memfd_create(name, flags);
    if (fd >= 0 && fchmod(fd, 0600)) { close(fd); return -1; }
    return fd;
}

#include "node_rpc.h"

static napi_value memory(napi_env env, napi_callback_info info) {
    (void)info;
    int fd = memory_file("bloodbox-template");
    if (fd < 0) return error(env, "Cannot allocate a memory template");
    return descriptors(env, &fd, 1, 1);
}

// Snapshot the caller's bytes before returning to JS. A queued upload
// must not observe later edits of a Buffer or a view of a larger array.
static napi_value input(napi_env env, napi_callback_info info) {
    size_t n = 1, bytes = 0;
    napi_value value;
    void *data;
    if (napi_get_cb_info(env, info, &n, &value, NULL, NULL) != napi_ok || n != 1 ||
        napi_get_buffer_info(env, value, &data, &bytes) != napi_ok ||
        bytes > (1u << 30) || (bytes && !data)) return error(env, "Expected up to 1 GiB of bytes");
    int fd = memory_file("bloodbox-input");
    if (fd < 0) return error(env, "Cannot allocate bulk input");
    size_t sent = 0;
    while (sent < bytes) {
        ssize_t written = pwrite(fd, (const char *)data + sent, bytes - sent, sent);
        if (written < 0 && errno == EINTR) continue;
        if (written <= 0) break;
        sent += (size_t)written;
    }
    if (sent != bytes || fcntl(fd, F_ADD_SEALS,
            F_SEAL_WRITE | F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL)) {
        close(fd);
        return error(env, "Cannot seal bulk input");
    }
    return descriptors(env, &fd, 1, 1);
}

static napi_value sealed(napi_env env, napi_callback_info info) {
    int fd;
    if (arguments(env, info, &fd, 1)) return error(env, "Expected template descriptor");
    int seals = fcntl(fd, F_GET_SEALS);
    int mask = F_SEAL_WRITE | F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL;
    napi_value value;
    if (napi_get_boolean(env, seals >= 0 && (seals & mask) == mask, &value) != napi_ok)
        return error(env, "Cannot read template seals");
    return value;
}

static napi_value send_file(napi_env env, napi_callback_info info, char tag) {
    int fds[2];
    if (arguments(env, info, fds, 2)) return error(env, "Expected channel and memory descriptor");
    struct iovec vec = {&tag, 1};
    union { struct cmsghdr align; char data[CMSG_SPACE(sizeof(int))]; } buf = {0};
    struct msghdr msg = { .msg_iov = &vec, .msg_iovlen = 1,
                          .msg_control = buf.data, .msg_controllen = sizeof buf.data };
    struct cmsghdr *c = CMSG_FIRSTHDR(&msg);
    c->cmsg_level = SOL_SOCKET;
    c->cmsg_type = SCM_RIGHTS;
    c->cmsg_len = CMSG_LEN(sizeof(int));
    memcpy(CMSG_DATA(c), &fds[1], sizeof(int));
    ssize_t n;
    do { n = sendmsg(fds[0], &msg, MSG_DONTWAIT | MSG_NOSIGNAL); } while (n < 0 && errno == EINTR);
    if (n != 1) return error(env, "Cannot deliver template descriptor");
    napi_value value;
    napi_get_undefined(env, &value);
    return value;
}
static napi_value offer(napi_env env, napi_callback_info info) {
    return send_file(env, info, 'T');
}
static napi_value offerPlan(napi_env env, napi_callback_info info) {
    return send_file(env, info, 'H');
}
static napi_value offerInput(napi_env env, napi_callback_info info) {
    return send_file(env, info, 'P');
}
static napi_value offerOutput(napi_env env, napi_callback_info info) {
    return send_file(env, info, 'G');
}
#elif defined(__APPLE__)
static napi_value take(napi_env env, napi_callback_info info) {
    int args[2];
    if (arguments(env, info, args, 2) || args[1] > 7)
        return error(env, "Expected channel and 3-7 files");
    char tag = 0;
    struct iovec vec = {&tag, 1};
    union { struct cmsghdr align; char data[CMSG_SPACE(7*sizeof(int))]; } buf = {0};
    struct msghdr msg = { .msg_iov = &vec, .msg_iovlen = 1,
                          .msg_control = buf.data, .msg_controllen = sizeof buf.data };
    ssize_t n;
    do { n = recvmsg(args[0], &msg, MSG_DONTWAIT); } while (n < 0 && errno == EINTR);
    if (n < 0) return error(env, "Missing template descriptors");
    int files[7];
    unsigned used = 0;
    int valid = n == 1 && tag == 'T' && !(msg.msg_flags & (MSG_TRUNC | MSG_CTRUNC));
    for (struct cmsghdr *c = CMSG_FIRSTHDR(&msg); c; c = CMSG_NXTHDR(&msg, c)) {
        if (c->cmsg_level != SOL_SOCKET || c->cmsg_type != SCM_RIGHTS || c->cmsg_len < CMSG_LEN(0))
            continue;
        size_t bytes = c->cmsg_len - CMSG_LEN(0);
        for (size_t i = 0; i + sizeof(int) <= bytes; i += sizeof(int)) {
            int fd;
            memcpy(&fd, (char *)CMSG_DATA(c)+i, sizeof fd);
            if (used == 7) { close(fd); valid = 0; continue; }
            files[used++] = fd;
            struct stat st;
            int flags = fcntl(fd, F_GETFL);
            if (flags < 0 || (flags & O_ACCMODE) != O_RDONLY ||
                fstat(fd, &st) || !S_ISREG(st.st_mode)) valid = 0;
        }
    }
    return descriptors(env, files, used, valid && used == (unsigned)args[1]);
}
// The reverse of take: channel, files...
static napi_value give(napi_env env, napi_callback_info info) {
    int args[8];
    size_t n = 8;
    if (napi_get_cb_info(env, info, &n, NULL, NULL, NULL) != napi_ok || n < 4 || n > 8 ||
        arguments(env, info, args, n)) return error(env, "Expected channel and 3-7 files");
    size_t bytes = (n - 1) * sizeof(int);
    char tag = 'T';
    struct iovec vec = {&tag, 1};
    union { struct cmsghdr align; char data[CMSG_SPACE(7*sizeof(int))]; } buf = {0};
    struct msghdr msg = { .msg_iov = &vec, .msg_iovlen = 1,
                          .msg_control = buf.data, .msg_controllen = CMSG_SPACE(bytes) };
    struct cmsghdr *c = CMSG_FIRSTHDR(&msg);
    c->cmsg_level = SOL_SOCKET;
    c->cmsg_type = SCM_RIGHTS;
    c->cmsg_len = CMSG_LEN(bytes);
    memcpy(CMSG_DATA(c), &args[1], bytes);
    ssize_t sent;
    do { sent = sendmsg(args[0], &msg, MSG_DONTWAIT); } while (sent < 0 && errno == EINTR);
    if (sent != 1) return error(env, "Cannot deliver template descriptors");
    napi_value value;
    napi_get_undefined(env, &value);
    return value;
}
#endif

#define METHOD(fn) { .utf8name = #fn, .method = fn, .attributes = napi_default }
NAPI_MODULE_INIT() {
    napi_property_descriptor methods[] = {
        METHOD(pair),
#ifdef __linux__
        METHOD(memory), METHOD(offer), METHOD(offerPlan), METHOD(sealed),
        METHOD(input), METHOD(offerInput), METHOD(offerOutput),
        METHOD(channel), METHOD(disconnect), METHOD(end), METHOD(post), METHOD(receive)
#elif defined(__APPLE__)
        METHOD(take), METHOD(give)
#endif
    };
    if (napi_define_properties(env, exports, sizeof methods/sizeof *methods, methods) != napi_ok)
        return error(env, "Cannot register template operations");
    return exports;
}
