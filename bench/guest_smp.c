/* Exercise synchronization, CPU affinity, and changes of page permissions
 * shared by threads on all guest CPUs. Workers own disjoint cache lines.
 * The barrier makes every preceding write visible to the reader. */
#define _GNU_SOURCE
#include <cpuid.h>
#include <pthread.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <unistd.h>

static pthread_barrier_t phase;
static unsigned cpus, rounds, protect;
static unsigned char *arena;

static void check(int ok) {
    if (!ok) _exit(86);
}

static void wait_all(void) {
    int rc = pthread_barrier_wait(&phase);
    check(rc == 0 || rc == PTHREAD_BARRIER_SERIAL_THREAD);
}

static void *worker(void *opaque) {
    unsigned id = (uintptr_t)opaque;
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(id, &set);
    check(!sched_setaffinity(0, sizeof set, &set));
    check(sched_getcpu() == (int)id);
    volatile uint32_t *mine = (volatile uint32_t *)(arena + id*4096);
    volatile uint32_t *other = (volatile uint32_t *)(arena + ((id+1)%cpus)*4096);
    for (unsigned i=0; i<rounds; i++) {
        *mine = (i+1)*101 + id;
        wait_all();
        if (protect && !id) {
            check(!mprotect(arena, cpus*4096, PROT_READ));
            check(!mprotect(arena, cpus*4096, PROT_READ | PROT_WRITE));
        }
        check(*other == (i+1)*101 + (id+1)%cpus);
        wait_all();
    }
    return NULL;
}

int main(int argc, char **argv) {
    if (argc != 4) return 2;
    cpus = atoi(argv[1]);
    rounds = atoi(argv[2]);
    protect = atoi(argv[3]);
    check(cpus && cpus <= 32 && rounds && rounds <= 100000 && protect <= 1);
    check(sysconf(_SC_NPROCESSORS_ONLN) == cpus);
    arena = mmap(NULL, cpus*4096, PROT_READ | PROT_WRITE,
                 MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    check(arena != MAP_FAILED);
    check(!pthread_barrier_init(&phase, NULL, cpus));
    pthread_t workers[32];
    for (uintptr_t i=1; i<cpus; i++)
        check(!pthread_create(&workers[i], NULL, worker, (void *)i));
    worker(NULL);
    for (unsigned i=1; i<cpus; i++) check(!pthread_join(workers[i], NULL));
    unsigned a,b,c,d;
    __cpuid(0x40000001,a,b,c,d);
    printf("%u %u %u %u\n",cpus,rounds,protect,a);
    return 0;
}
