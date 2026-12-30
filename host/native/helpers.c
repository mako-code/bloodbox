// A few threads that share large memory copies with the calling thread. They
// start before the sandbox is sealed, because it forbids new threads. Between
// copies they sleep. They hold no pointer to a machine outside bb_spread.
#define _GNU_SOURCE
#include "machine.h"
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdatomic.h>
#include <sys/prctl.h>

#define HELPERS 3

static struct {
    pthread_mutex_t lock;
    pthread_cond_t job, idle;
    int (*work)(void *arg, size_t item);
    void *arg;
    size_t items;
    unsigned threads, ready, busy, generation;
} pool = {.lock = PTHREAD_MUTEX_INITIALIZER, .job = PTHREAD_COND_INITIALIZER,
          .idle = PTHREAD_COND_INITIALIZER};
static _Atomic size_t next_item;
static _Atomic int failed;

static void drain(void) {
    size_t i;
    while (!atomic_load(&failed) && (i = atomic_fetch_add(&next_item, 1)) < pool.items)
        if (pool.work(pool.arg, i)) atomic_store(&failed, 1);
}

static void *helper(void *unused) {
    (void)unused;
    unsigned seen = 0;
    prctl(PR_SET_NAME, "bloodbox-copy");
    pthread_mutex_lock(&pool.lock);
    pool.ready++;
    pthread_cond_signal(&pool.idle);
    for (;;) {
        while (pool.generation == seen) pthread_cond_wait(&pool.job, &pool.lock);
        seen = pool.generation;
        pthread_mutex_unlock(&pool.lock);
        drain();
        pthread_mutex_lock(&pool.lock);
        if (!--pool.busy) pthread_cond_signal(&pool.idle);
    }
    return NULL;
}

// Without helpers, bb_spread does all the work on the calling thread.
void bb_helpers(void) {
    cpu_set_t cpus;
    unsigned want = sched_getaffinity(0, sizeof cpus, &cpus) ? 0 : (unsigned)CPU_COUNT(&cpus) - 1;
    if (want > HELPERS) want = HELPERS;
    pthread_attr_t attr;
    sigset_t all, old;
    if (!want || pthread_attr_init(&attr)) return;
    sigfillset(&all);
    if (!pthread_attr_setstacksize(&attr, 64 * 1024) &&
        !pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED) &&
        !pthread_sigmask(SIG_SETMASK, &all, &old)) {
        pthread_t thread;
        while (pool.threads < want && !pthread_create(&thread, &attr, helper, NULL)) pool.threads++;
        pthread_sigmask(SIG_SETMASK, &old, NULL);
    }
    pthread_attr_destroy(&attr);
    // The C library makes system calls in a new thread that the sandbox denies.
    pthread_mutex_lock(&pool.lock);
    while (pool.ready != pool.threads) pthread_cond_wait(&pool.idle, &pool.lock);
    pthread_mutex_unlock(&pool.lock);
}

int bb_all_helpers(void) { return pool.threads == HELPERS; }

// Call work once for each item, in any order and on several threads. Return
// after all calls have ended. After a failure the remaining items are skipped.
// Only the thread that runs vCPU 0 may call this, and work may not call it.
int bb_spread(size_t items, int (*work)(void *arg, size_t item), void *arg) {
    pool.work = work;
    pool.arg = arg;
    pool.items = items;
    atomic_store(&next_item, 0);
    atomic_store(&failed, 0);
    int shared = pool.threads && items > 1;
    if (shared) {
        pthread_mutex_lock(&pool.lock);
        pool.busy = pool.threads;
        pool.generation++;
        pthread_cond_broadcast(&pool.job);
        pthread_mutex_unlock(&pool.lock);
    }
    drain();
    if (shared) {
        pthread_mutex_lock(&pool.lock);
        while (pool.busy) pthread_cond_wait(&pool.idle, &pool.lock);
        pthread_mutex_unlock(&pool.lock);
    }
    return atomic_load(&failed) ? -1 : 0;
}
