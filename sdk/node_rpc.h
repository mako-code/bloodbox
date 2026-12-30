// Linux Node-API peer for host/native/rpc.c. One frame belongs to one
// controller. The JS event loop owns the reply pipe. Nothing here does
// blocking I/O or exposes the mapping to the garbage-collected heap.
#include "../host/native/rpc.h"
#include <stdlib.h>

struct channel {
    struct rpc_frame *frame;
    int wake;
    enum { READY, POSTED, ARMED } state;
};

static const napi_type_tag channel_tag = {
    0x10f88fb9887c4169ULL, 0x838fe56a742a1d65ULL
};

static void end_input(struct channel *c) {
    if (c->wake >= 0) close(c->wake);
    c->wake = -1;
}

static void release_channel(struct channel *c) {
    end_input(c);
    if (c->frame) munmap(c->frame, sizeof *c->frame);
    c->frame = NULL;
}

static void finish_channel(napi_env env, void *data, void *hint) {
    (void)env; (void)hint;
    release_channel(data);
    free(data);
}

static struct channel *unwrap(napi_env env, napi_callback_info info, napi_value *args, size_t count) {
    size_t n = count;
    bool tagged = false;
    void *p = NULL;
    if (napi_get_cb_info(env, info, &n, args, NULL, NULL) != napi_ok || n != count ||
        napi_check_object_type_tag(env, args[0], &channel_tag, &tagged) != napi_ok || !tagged ||
        napi_unwrap(env, args[0], &p) != napi_ok) return NULL;
    return p;
}

static napi_value channel(napi_env env, napi_callback_info info) {
    (void)info;
    const int seals = F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL;
    struct channel *c = calloc(1, sizeof *c);
    if (!c) return error(env, "Cannot allocate channel");
    c->wake = -1;
    int pair[2] = {-1,-1};
    int fd = memory_file("bloodbox-rpc");
    if (fd < 3 || ftruncate(fd, sizeof *c->frame) || fcntl(fd, F_ADD_SEALS, seals)) goto fail;
    struct rpc_frame *f = mmap(NULL, sizeof *f, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (f == MAP_FAILED) goto fail;
    c->frame = f;
    atomic_init(&f->request, POLLING);
    atomic_init(&f->reply, POLLING);
    f->magic = RPC_MAGIC;
    if (socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, pair)) goto fail;
    c->wake = pair[0];
    if (pair[0] < 3 || pair[1] < 3) goto fail;
    napi_value value, file, input;
    if (napi_create_object(env, &value) != napi_ok ||
        napi_create_int32(env, fd, &file) != napi_ok ||
        napi_set_named_property(env, value, "fd", file) != napi_ok ||
        napi_create_int32(env, pair[1], &input) != napi_ok ||
        napi_set_named_property(env, value, "input", input) != napi_ok ||
        napi_type_tag_object(env, value, &channel_tag) != napi_ok ||
        napi_wrap(env, value, c, finish_channel, NULL, NULL) != napi_ok) goto fail;
    // JS closes the descriptor as soon as the VMM has inherited it.
    return value;
fail:
    if (fd >= 0) close(fd);
    if (pair[1] >= 0) close(pair[1]);
    finish_channel(env, c, NULL);
    return error(env, "Cannot create shared channel");
}

static napi_value disconnect(napi_env env, napi_callback_info info) {
    napi_value args[1], value;
    struct channel *c = unwrap(env, info, args, 1);
    if (!c) return error(env, "Invalid shared channel");
    release_channel(c);
    napi_get_undefined(env, &value);
    return value;
}

static napi_value end(napi_env env, napi_callback_info info) {
    napi_value args[1], value;
    struct channel *c = unwrap(env, info, args, 1);
    if (!c) return error(env, "Invalid shared channel");
    end_input(c);
    napi_get_undefined(env, &value);
    return value;
}

static napi_value post(napi_env env, napi_callback_info info) {
    napi_value args[2], value;
    struct channel *c = unwrap(env, info, args, 2);
    void *data;
    size_t len;
    if (!c || !c->frame || c->wake < 0 || c->state != READY ||
        napi_get_buffer_info(env, args[1], &data, &len) != napi_ok ||
        !len || len > RPC_REQUEST) return error(env, "Invalid shared request");
    struct rpc_frame *f = c->frame;
    memcpy(f->bytes, data, len);
    f->size = (uint32_t)len;
    c->state = POSTED;
    unsigned prev = atomic_exchange_explicit(&f->request, PUBLISHED, memory_order_release);
    if (prev != ASLEEP && prev != POLLING) return error(env, "Overlapping requests");
    // JS streams can defer writes until the next event-loop iteration.
    // Always deliver the wakeup before charging any spin budget.
    if (prev == ASLEEP) {
        ssize_t n;
        do n = send(c->wake, "b", 1, MSG_DONTWAIT | MSG_NOSIGNAL); while (n < 0 && errno == EINTR);
        if (n != 1) return error(env, "Shared channel closed");
    }
    napi_get_undefined(env, &value);
    return value;
}

// Called once immediately after post and, if that returned null, once
// after the pipe byte arrives. The compare-exchange prevents a lost wake.
static napi_value receive(napi_env env, napi_callback_info info) {
    napi_value args[2], value;
    struct channel *c = unwrap(env, info, args, 2);
    unsigned spin_us;
    if (!c || !c->frame || c->state == READY ||
        napi_get_value_uint32(env, args[1], &spin_us) != napi_ok || spin_us > 128)
        return error(env, "Invalid shared receive");
    struct rpc_frame *f = c->frame;
    if (c->state == POSTED) {
        if (spin_us) {
            uint64_t end = rpc_now() + spin_us * 1000ull;
            do {
                for (int i = 0; i < 16; ++i) {
                    if (atomic_load_explicit(&f->reply, memory_order_relaxed) == PUBLISHED)
                        goto consume;
                    __builtin_ia32_pause();
                }
            } while (rpc_now() < end);
        }
        unsigned expected = POLLING;
        if (atomic_compare_exchange_strong_explicit(&f->reply, &expected, ASLEEP,
                                                   memory_order_acq_rel, memory_order_relaxed)) {
            c->state = ARMED;
            napi_get_null(env, &value);
            return value;
        }
    }
consume:
    if (atomic_exchange_explicit(&f->reply, POLLING, memory_order_acquire) != PUBLISHED)
        return error(env, "Unexpected shared wakeup");
    uint32_t n = f->size;
    if (!n || n > RPC_REPLY ||
        napi_create_buffer_copy(env, n, f->bytes, NULL, &value) != napi_ok)
        return error(env, "Invalid shared reply");
    c->state = READY;
    return value;
}
