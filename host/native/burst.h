#pragma once
#include <pthread.h>
#include <stdatomic.h>

// Optional short handoffs for a single vCPU. Only the worker completion
// barrier establishes quiescence. Guest signals are data, never proof
// that KVM is stopped. No further host privilege is needed after setup.
static struct {
    pthread_mutex_t lock;
    pthread_cond_t update;
    _Atomic int busy;
    int setup, status, active, selected;
    unsigned us;
    uint64_t until;
    struct machine *guest;
} burst = {.lock = PTHREAD_MUTEX_INITIALIZER, .update = PTHREAD_COND_INITIALIZER};

static void *burst_worker(void *arg) {
    (void)arg;
    struct sigevent ev = {.sigev_notify = SIGEV_THREAD_ID, .sigev_signo = SIGALRM};
    ev._sigev_un._tid = gettid();
    timer_t timer;
    pthread_mutex_lock(&burst.lock);
    burst.setup = timer_create(CLOCK_MONOTONIC, &ev, &timer) ? -1 : 1;
    pthread_cond_signal(&burst.update);
    if (burst.setup < 0) {
        pthread_mutex_unlock(&burst.lock);
        return NULL;
    }
    for (;;) {
        while (!atomic_load(&burst.busy)) pthread_cond_wait(&burst.update, &burst.lock);
        struct machine *m = burst.guest;
        pthread_mutex_unlock(&burst.lock);

        struct kvm_run *r = m->cpu[0].run;
        fired = r->immediate_exit = 0;
        running = r;
        int rc = -1;
        // Same 10s call watchdog plus KVM grace and 10ms for earlier
        // requests in this burst. Custom deadlines use the regular path.
        if (!timer_settime(timer, 0, &(struct itimerspec){.it_value = {11, 10000000}}, NULL)) {
            rc = bb_run(m, 0);
            if (timer_settime(timer, 0, &(struct itimerspec){0}, NULL)) rc = -1;
        }
        running = NULL;
        bb_clock_stop(m);
        pthread_mutex_lock(&burst.lock);
        burst.status = fired ? -2 : rc ? -1 : 0;
        atomic_store(&burst.busy, 0);
        pthread_cond_signal(&burst.update);
    }
}

int bb_burst_setup(unsigned count) {
    const char *opt = getenv("BLOODBOX_BURST_US");
    if (!opt) return 0;
    char *end;
    unsigned long us = strtoul(opt, &end, 10);
    if (count != 1 || *end || !us || us > BB_GATE_MAX_US || !getenv("BLOODBOX_SHM_FD")) return -1;
    burst.us = us;
    pthread_t tid;
    pthread_attr_t attr;
    if (pthread_attr_init(&attr) || pthread_attr_setstacksize(&attr, 256 * 1024) ||
        pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED) ||
        pthread_create(&tid, &attr, burst_worker, NULL)) return -1;
    pthread_attr_destroy(&attr);
    pthread_mutex_lock(&burst.lock);
    while (!burst.setup) pthread_cond_wait(&burst.update, &burst.lock);
    pthread_mutex_unlock(&burst.lock);
    return burst.setup == 1 ? 0 : -1;
}

static int burst_join(void) {
    if (!burst.active) return 0;
    struct bb_gate *gate = BB_GATE(burst.guest->box);
    uint32_t ready = BB_REPLY;
    // Let an idle guest return immediately. A later guest reply is also
    // bounded by its own wait and the independent host monotonic timer.
    __atomic_compare_exchange_n(&gate->state, &ready, BB_PARKED, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE);
    pthread_mutex_lock(&burst.lock);
    while (atomic_load(&burst.busy)) pthread_cond_wait(&burst.update, &burst.lock);
    int rc = burst.status;
    pthread_mutex_unlock(&burst.lock);
    __atomic_store_n(&gate->state, BB_PARKED, __ATOMIC_RELEASE);
    burst.active = 0;
    return rc;
}

uint32_t bb_burst_us(void) {
    return active && !active->compat && !active->system && !active->side && !active->engine &&
           !active->drive_count && !active->tracing && !active->training ? burst.us : 0;
}

int bb_burst_mode(int enabled) {
    if (!burst.us) return 0;
    burst.selected = enabled && bb_burst_us();
    if (!burst.selected || (burst.active && bb_microseconds() >= burst.until))
        return burst_join();
    return 0;
}

static int burst_call(struct machine *m) {
    struct bb_gate *gate = BB_GATE(m->box);
    uint32_t ready = BB_REPLY;
    // Publish exactly once. The ready->posted exchange competes with the
    // guest's ready->parked timeout. If the guest won, wait for the real
    // KVM exit and restart on the ordinary mailbox boundary.
    if (!burst.active || !__atomic_compare_exchange_n(&gate->state, &ready, BB_POSTED, 0,
                                                      __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
        int rc = burst_join();
        if (rc) return rc;
        if (m->refresh_ram) bb_refresh_ram(m);
        if (bb_clock_resume(m)) return -1;
        burst.until = bb_microseconds() + 10000;
        gate->us = burst.us;
        __atomic_store_n(&gate->state, BB_POSTED, __ATOMIC_RELEASE);
        pthread_mutex_lock(&burst.lock);
        burst.guest = m;
        burst.active = 1;
        atomic_store(&burst.busy, 1);
        pthread_cond_signal(&burst.update);
        pthread_mutex_unlock(&burst.lock);
    }
    uint64_t end = bb_microseconds() + 180;
    do {
        for (int i = 0; i < 32; i++) {
            if (__atomic_load_n(&gate->state, __ATOMIC_ACQUIRE) == BB_REPLY) return 0;
            if (!atomic_load_explicit(&burst.busy, memory_order_acquire)) return burst_join();
            __builtin_ia32_pause();
        }
    } while (bb_microseconds() < end);
    return burst_join();
}
