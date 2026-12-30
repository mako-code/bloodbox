// Fixed set of secondary vCPU threads. All are parked while the controller
// handles a reply, changes host mappings or serializes a checkpoint.
#define _GNU_SOURCE
#include "machine.h"
#include <errno.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

static struct {
    pthread_mutex_t lock;
    pthread_cond_t job, idle;
    struct machine *machine;
    uint64_t generation;
    unsigned ready, readers;
    uint32_t pending;
    uint64_t gpa, size, bytes;
    uint8_t *copy;
    bb_page_job job_fn;
    void *job_context;
    int populate;
    unsigned parked;
    pid_t tid[MAX_CPUS];
} group = {
    .lock = PTHREAD_MUTEX_INITIALIZER,
    .job = PTHREAD_COND_INITIALIZER,
    .idle = PTHREAD_COND_INITIALIZER
};
_Static_assert(MAX_CPUS <= 32, "one pending bit per vCPU");
static _Atomic int stopping, failed, holding;
static _Thread_local struct kvm_run *volatile current;

int bb_stopping(void) {
    return atomic_load(&stopping);
}

// A signal interrupts a vCPU already in KVM_RUN. immediate_exit also
// covers the race where it arrives immediately before entering the ioctl.
static void kick(int signo) {
    (void)signo;
    if (current && (atomic_load(&stopping) || atomic_load(&holding))) current->immediate_exit = 1;
}

// The caller splits the two RAM banks before submitting a request.
static uint64_t populate(struct machine *m, unsigned id, uint64_t off, uint64_t bytes) {
#ifdef MADV_POPULATE_WRITE
    if (madvise(m->ram + off, bytes, MADV_POPULATE_WRITE)) return UINT64_MAX;
    uint64_t gpa = off < LOW_RAM ? off : off + BB_HIGH_RAM - LOW_RAM;
    return bb_prefetch(m, id, gpa, bytes);
#else
    (void)m; (void)id; (void)off; (void)bytes;
    return UINT64_MAX;
#endif
}

// Allocate pages of a host-only buffer without mapping them into the VM.
// A failed hint falls back to demand faults when the copy runs.
static uint64_t prepare_copy(uint8_t *dest, size_t n) {
#ifdef MADV_POPULATE_WRITE
    madvise(dest, n, MADV_POPULATE_WRITE);
#else
    (void)dest;
#endif
    return n;
}

// All jobs use the same barrier. Split a memory job on 2 MiB boundaries.
// A copy reads quiescent RAM into disjoint windows of a new mapping. A
// translation job issues ioctls on distinct vCPU fds, without guest entry.
static uint64_t read_span(unsigned id) {
    unsigned n = group.readers;
    if (id >= n) return 0;
    if (group.job_fn) {
        group.job_fn(group.machine,id,group.job_context);
        return 0;
    }
    uint64_t gpa = group.gpa, mask = ~(2ull * MIB - 1);
    uint64_t start = id ? (gpa + group.size * id / n) & mask : gpa;
    uint64_t stop = id + 1 == n ? gpa + group.size :
        (gpa + group.size * (id+1) / n) & mask;
    if (group.populate && group.copy) return prepare_copy(group.copy+(start-gpa), stop-start);
    if (group.populate) return populate(group.machine, id, start, stop-start);
    if (group.copy) {
        memcpy(group.copy + (start-gpa), group.machine->ram + start, stop-start);
        return stop-start;
    }
    return bb_prefetch(group.machine, id, start, stop - start);
}

static void complete(unsigned id) {
    group.pending &= ~(1u << id);
    if (!group.pending) pthread_cond_signal(&group.idle);
}

static void *worker(void *arg) {
    unsigned id = (uintptr_t)arg;
    uint64_t generation = 0;
    pthread_mutex_lock(&group.lock);
    group.tid[id] = gettid();
    group.ready++;
    pthread_cond_signal(&group.idle);
    for (;;) {
        while (generation == group.generation) pthread_cond_wait(&group.job, &group.lock);
        generation = group.generation;
        struct machine *m = group.machine;
        if (group.readers) {
            pthread_mutex_unlock(&group.lock);
            uint64_t bytes = read_span(id);
            pthread_mutex_lock(&group.lock);
            if (bytes == UINT64_MAX) group.bytes = UINT64_MAX;
            else if (group.bytes != UINT64_MAX) group.bytes += bytes;
            complete(id);
            continue;
        }
        current = m->cpu[id].run;
        current->immediate_exit = 0;
        pthread_mutex_unlock(&group.lock);

        // The conventional disk driver may dispatch the completion on
        // any vCPU. Stop the BSP for both a successful yield and failure.
        int rc = bb_run(m, id);
        if (rc) {
            if (rc < 0) atomic_store(&failed, 1);
            atomic_store(&stopping, 1);
            tgkill(getpid(), group.tid[0], SIGUSR1);
        }
        current = NULL;
        pthread_mutex_lock(&group.lock);
        complete(id);
    }
    return NULL;
}

int bb_workers(unsigned count) {
    struct sigaction action = {.sa_handler = kick};
    sigset_t sig;
    sigemptyset(&sig);
    sigaddset(&sig, SIGUSR1);
    if (sigaction(SIGUSR1, &action, NULL) || pthread_sigmask(SIG_UNBLOCK, &sig, NULL)) return -1;
    group.tid[0] = gettid();
    pthread_attr_t attr;
    if (pthread_attr_init(&attr) || pthread_attr_setstacksize(&attr, 256 * 1024) ||
        pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED)) return -1;
    for (unsigned id = 1; id < count; id++) {
        pthread_t thread;
        if (pthread_create(&thread, &attr, worker, (void *)(uintptr_t)id)) return -1;
    }
    pthread_attr_destroy(&attr);
    pthread_mutex_lock(&group.lock);
    while (group.ready != count - 1) pthread_cond_wait(&group.idle, &group.lock);
    pthread_mutex_unlock(&group.lock);
    return 0;
}

static void dispatch(struct machine *m) {
    group.machine = m;
    group.generation++;
    group.pending = (UINT32_MAX >> (32 - m->count)) & ~1u;
    pthread_cond_broadcast(&group.job);
}

static uint64_t parallel(struct machine *m, unsigned readers, uint8_t *copy, uint64_t start,
                         uint64_t size, int allocate, bb_page_job job, void *context) {
    pthread_mutex_lock(&group.lock);
    group.gpa = start;
    group.size = size;
    group.readers = readers;
    group.copy = copy;
    group.job_fn = job;
    group.job_context = context;
    group.populate = allocate;
    group.bytes = 0;
    dispatch(m);
    pthread_mutex_unlock(&group.lock);

    uint64_t done = read_span(0);
    pthread_mutex_lock(&group.lock);
    while (group.pending) {
        if (pthread_cond_wait(&group.idle, &group.lock)) _exit(125);
    }
    group.readers = 0;
    group.copy = NULL;
    group.job_fn = NULL;
    group.job_context = NULL;
    group.populate = 0;
    group.machine = NULL;
    if (group.bytes == UINT64_MAX) done = UINT64_MAX;
    else if (done != UINT64_MAX) done += group.bytes;
    pthread_mutex_unlock(&group.lock);
    return done;
}

// Each worker receives a caller-owned range of pages. The generation
// barrier waits for all readers before the caller can release the index.
void bb_parallel_pages(struct machine *m, unsigned readers, bb_page_job job, void *context) {
    if (readers == 1) job(m,0,context);
    else (void)parallel(m,readers,NULL,0,0,0,job,context);
}

static uint64_t memory_job(struct machine *m, uint8_t *copy, uint64_t start, uint64_t size,
                           unsigned limit, int allocate) {
    // At least 8 MiB per reader, so aligned divisions cannot overlap.
    unsigned readers = size / (8 * MIB);
    if (readers > m->count) readers = m->count;
    if (readers > limit) readers = limit;
    if (readers <= 1) {
        if (allocate && copy) return prepare_copy(copy, size);
        if (allocate) return populate(m, 0, start, size);
        if (!copy) return bb_prefetch(m, 0, start, size);
        memcpy(copy, m->ram + start, size);
        return size;
    }
    return parallel(m,readers,copy,start,size,allocate,NULL,NULL);
}

uint64_t bb_parallel_prefetch(struct machine *m, uint64_t gpa, uint64_t size, unsigned limit) {
    return memory_job(m, NULL, gpa, size, limit, 0);
}

uint64_t bb_parallel_populate(struct machine *m, uint64_t offset, uint64_t size, unsigned limit) {
    return memory_job(m, NULL, offset, size, limit, 1);
}

void bb_parallel_copy(struct machine *m, uint8_t *dest, size_t offset, size_t size, unsigned limit) {
    (void)memory_job(m, dest, offset, size, limit, 0);
}

void bb_prepare_copy(struct machine *m, uint8_t *dest, size_t size, unsigned limit) {
    (void)memory_job(m, dest, 0, size, limit, 1);
}

void bb_resume_workers(struct machine *m) {
    pthread_mutex_lock(&group.lock);
    current = m->cpu[0].run;
    atomic_store(&failed, 0);
    atomic_store(&stopping, 0);
    dispatch(m);
    pthread_mutex_unlock(&group.lock);
}

static void interrupt_workers(uint32_t pending) {
    pid_t pid = getpid();
    for (unsigned id = 1; id <= group.ready; id++)
        if ((pending & (1u << id)) && tgkill(pid, group.tid[id], SIGUSR1)) _exit(125);
}

// Park the other vCPUs in the middle of a command. Unlike a pause this ends
// no KVM_RUN loop for good and leaves a concurrent stop request alone.
// Workers that have already left their loop count as parked. On -1 all of
// them continue.
int bb_hold_workers(void) {
    struct timespec until;
    if (clock_gettime(CLOCK_MONOTONIC, &until)) return -1;
    atomic_store(&holding, 1);
    interrupt_workers(UINT32_MAX);
    pthread_mutex_lock(&group.lock);
    int rc = 0;
    for (unsigned i = 0; i < 10 && group.parked < (unsigned)__builtin_popcount(group.pending); i++) {
        until.tv_nsec += 10000000;
        if (until.tv_nsec >= 1000000000) {
            until.tv_nsec -= 1000000000;
            until.tv_sec++;
        }
        do {
            rc = pthread_cond_clockwait(&group.idle, &group.lock, CLOCK_MONOTONIC, &until);
        } while (!rc && group.parked < (unsigned)__builtin_popcount(group.pending));
        if (rc) interrupt_workers(group.pending);
    }
    rc = group.parked < (unsigned)__builtin_popcount(group.pending) ? -1 : 0;
    pthread_mutex_unlock(&group.lock);
    if (rc) bb_release_workers();
    return rc;
}

void bb_release_workers(void) {
    pthread_mutex_lock(&group.lock);
    atomic_store(&holding, 0);
    pthread_cond_broadcast(&group.job);
    pthread_mutex_unlock(&group.lock);
}

// Called by a worker outside KVM_RUN. Clear immediate_exit before the caller
// looks for a stop request, so that a signal for it cannot get lost.
void bb_hold_point(void) {
    if (!atomic_load(&holding)) return;
    pthread_mutex_lock(&group.lock);
    group.parked++;
    pthread_cond_signal(&group.idle);
    while (atomic_load(&holding)) pthread_cond_wait(&group.job, &group.lock);
    group.parked--;
    pthread_mutex_unlock(&group.lock);
    current->immediate_exit = 0;
}

int bb_pause_workers(void) {
    atomic_store(&stopping, 1);
    struct timespec until;
    if (clock_gettime(CLOCK_MONOTONIC, &until)) _exit(125);
    interrupt_workers(UINT32_MAX);
    pthread_mutex_lock(&group.lock);
    // Never unmap memory or produce a checkpoint while a worker may own it.
    // Re-signal stragglers, keeping the original absolute one-second bound.
    for (unsigned i = 0; group.pending; i++) {
        until.tv_nsec += 100000000;
        if (until.tv_nsec >= 1000000000) {
            until.tv_nsec -= 1000000000;
            until.tv_sec++;
        }
        int rc;
        do {
            rc = pthread_cond_clockwait(&group.idle, &group.lock, CLOCK_MONOTONIC, &until);
        } while (!rc && group.pending);
        if (!group.pending) break;
        if (rc != ETIMEDOUT || i == 9) _exit(125);
        interrupt_workers(group.pending);
    }
    group.machine = NULL;
    current = NULL;
    pthread_mutex_unlock(&group.lock);
    return atomic_load(&failed);
}
