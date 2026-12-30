#define _GNU_SOURCE
#include <cpuid.h>
#include <inttypes.h>
#include <pthread.h>
#include <sched.h>
#include <stdalign.h>
#include <stdatomic.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define MAX_WORKERS 64
struct registers {
    uint8_t vector[4][64];
    uint64_t general[2];
    double fp;
    uint32_t mxcsr;
    uint16_t control, padding;
    uint8_t high[64];
    uint16_t mask;
};
_Static_assert(offsetof(struct registers, general) == 256 && offsetof(struct registers, fp) == 272 &&
               offsetof(struct registers, mxcsr) == 280 && offsetof(struct registers, control) == 284 &&
               offsetof(struct registers, high) == 288 && offsetof(struct registers, mask) == 352,
               "guest_state.S offsets");
_Static_assert(ATOMIC_INT_LOCK_FREE == 2 && sizeof(_Atomic unsigned) == 4, "x86 atomic word");

typedef void hold_fn(const struct registers *, struct registers *, _Atomic unsigned *,
                     _Atomic unsigned *, unsigned);
extern hold_fn hold_sse2, hold_avx, hold_avx512;
static hold_fn *hold = hold_sse2;

static _Thread_local volatile uint64_t tls;
static unsigned cpus, nworkers, width = 16;
static _Atomic unsigned gate = 1, stop;
static struct worker {
    alignas(64) _Atomic unsigned ready;
    unsigned index;
    uint64_t elapsed, ticks;
    pthread_t tid;
} workers[MAX_WORKERS];

static void fail(unsigned id, unsigned round, const char *why) {
    dprintf(STDERR_FILENO, "worker=%u round=%u failed=%s\n", id, round, why);
    _exit(70);
}

static uint64_t read_time(clockid_t type) {
    struct timespec t;
    if (clock_gettime(type, &t)) fail(0,0,"clock_gettime");
    return (uint64_t)t.tv_sec*1000000000 + t.tv_nsec;
}

static uint64_t tsc(void) {
    uint32_t lo, hi;
    __asm__ volatile ("lfence; rdtsc; lfence" : "=a"(lo), "=d"(hi) :: "memory");
    return ((uint64_t)hi << 32) | lo;
}

static void vector_size(void) {
    unsigned a,b,c,d,lo,hi;
    __cpuid(1,a,b,c,d);
    if ((c & (bit_AVX | bit_OSXSAVE)) != (bit_AVX | bit_OSXSAVE)) return;
    __asm__ volatile ("xgetbv" : "=a"(lo), "=d"(hi) : "c"(0));
    if ((lo & 6) != 6) return;
    width = 32;
    hold = hold_avx;
    __cpuid_count(7,0,a,b,c,d);
    if ((b & bit_AVX512F) && (lo & 0xe6) == 0xe6) {
        width = 64;
        hold = hold_avx512;
    }
}

static void *verify(void *arg) {
    struct worker *worker = arg;
    unsigned id = worker->index, core = id % cpus;
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(core,&set);
    if (sched_setaffinity(0, sizeof set, &set)) fail(id,0,"affinity");
    for (unsigned round = 1;; round++) {
        struct registers input, got;
        memset(&input, 0, sizeof input);
        memset(&got, 0, sizeof got);
        unsigned token = 101*id + 17*round;
        for (unsigned i = 0; i < 4; i++)
            for (unsigned j = 0; j < width; j++) input.vector[i][j] = token+19*i+7*j;
        if (width == 64) {
            for (unsigned j = 0; j < 64; j++) input.high[j] = token+23*j;
            input.mask = (uint16_t)(0x1313 + token);
        }
        input.general[0] = 0x4d3110aaaabbb000ull + token;
        input.general[1] = ~input.general[0];
        input.fp = 1.25 + token;
        input.mxcsr = 0x1f80 | ((token & 3) << 13);
        input.control = 0x37f | (((token+2) & 3) << 10);
        tls = input.general[1];
        uint64_t start = read_time(CLOCK_MONOTONIC), raw = read_time(CLOCK_MONOTONIC_RAW);
        uint64_t cpu = read_time(CLOCK_THREAD_CPUTIME_ID), ticks = tsc();
        hold(&input, &got, &worker->ready, &gate, round);
        uint64_t ticks2 = tsc(), end = read_time(CLOCK_MONOTONIC);
        if (ticks2 < ticks) fail(id,round,"TSC backwards");
        if (end < start || read_time(CLOCK_MONOTONIC_RAW) < raw ||
            read_time(CLOCK_THREAD_CPUTIME_ID) < cpu) fail(id,round,"clock backwards");
        if (tls != input.general[1]) fail(id,round,"TLS");
        if (sched_getcpu() != (int)core) fail(id,round,"CPU");
        if (memcmp(&input,&got,sizeof got)) {
            for (size_t j=0; j<sizeof got; j++)
                if (((uint8_t *)&input)[j] != ((uint8_t *)&got)[j]) {
                    dprintf(2, "offset %zu expected %02x received %02x\n", j,
                            ((uint8_t *)&input)[j], ((uint8_t *)&got)[j]);
                    break;
                }
            fail(id,round,"registers");
        }
        worker->elapsed = end - start;
        worker->ticks = ticks2 - ticks;
        if (atomic_load(&stop)) return NULL;
    }
}

static void report(const char *state, unsigned round) {
    uint64_t ns = UINT64_MAX, ticks = UINT64_MAX;
    for (unsigned i = 0; i < nworkers; i++) {
        if (ns > workers[i].elapsed) ns = workers[i].elapsed;
        if (ticks > workers[i].ticks) ticks = workers[i].ticks;
    }
    printf("%s %u %u %u %u %" PRIu64 " %" PRIu64 "\n",
           state,round,cpus,nworkers,width*8,ns,ticks);
}

int main(int argc, char **argv) {
    if (argc == 2 && !strcmp(argv[1], "--clock")) {
        uint64_t wall = read_time(CLOCK_REALTIME);
        uint64_t mono = read_time(CLOCK_MONOTONIC), raw = read_time(CLOCK_MONOTONIC_RAW);
        printf("%" PRIu64 " %" PRIu64 " %" PRIu64 " %" PRIu64 "\n",
               wall, mono, raw, tsc());
        return 0;
    }
    if (argc != 3) return 2;
    cpus = atoi(argv[1]);
    nworkers = cpus * (unsigned)atoi(argv[2]);
    if (cpus < 1 || cpus > 32 || nworkers < cpus || nworkers > MAX_WORKERS ||
        sysconf(_SC_NPROCESSORS_ONLN) != (long)cpus) return 2;
    setbuf(stdout, NULL);
    vector_size();
    for (unsigned i = 0; i < nworkers; i++) {
        workers[i].index = i;
        if (pthread_create(&workers[i].tid, NULL, verify, &workers[i])) fail(i,0,"thread");
    }
    for (unsigned round = 1;; round++) {
        for (unsigned i = 0; i < nworkers; i++)
            while (atomic_load_explicit(&workers[i].ready, memory_order_acquire) != round) usleep(500);
        report("armed",round);
        int next = getchar();
        if (next != 'n' && next != 'q') return 3;
        if (next == 'q') atomic_store(&stop,1);
        atomic_store(&gate,round+1);
        if (next == 'q') {
            for (unsigned i = 0; i < nworkers; i++)
                if (pthread_join(workers[i].tid,NULL)) fail(i,round,"join");
            report("verified",round);
            return 0;
        }
    }
}
