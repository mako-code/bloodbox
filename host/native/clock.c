// Elapsed time and TSCs move together across idle gaps and restores.
// Host watchdogs are independent and always use real elapsed time.
#define _GNU_SOURCE
#include "machine.h"
#include <time.h>

static uint64_t host_ticks(void) {
    __builtin_ia32_lfence();
    uint64_t ticks = __builtin_ia32_rdtsc();
    __builtin_ia32_lfence();
    return ticks;
}

static int sample_clock(int vm, int khz, struct kvm_clock_data *clock, uint64_t *ticks) {
    // Some hosts (including nested KVM) cannot supply KVM_CLOCK_HOST_TSC.
    // Bracket the ioctl there, retrying a preempted sample. Bloodbox uses
    // the host TSC frequency without scaling and only resumes on this host.
    uint64_t best = UINT64_MAX;
    for (unsigned attempt = 0; attempt < 3; attempt++) {
        struct kvm_clock_data sample = {0};
        uint64_t a = host_ticks();
        if (ioctl(vm, KVM_GET_CLOCK, &sample)) return -1;
        uint64_t b = host_ticks();
        if (sample.flags & KVM_CLOCK_HOST_TSC) {
            *clock = sample;
            *ticks = sample.host_tsc;
            return 0;
        }
        if (b < a || b - a >= best) continue;
        best = b - a;
        *clock = sample;
        *ticks = a + best / 2;
        if (best <= (unsigned)khz / 100) break; // ten microseconds
    }
    return best == UINT64_MAX ? -1 : 0;
}

// Read host clocks as a pair even if the VMM was descheduled in the
// middle of a measurement. The usual path uses one vDSO read.
static uint64_t raw_ns(uint64_t *ticks) {
    struct timespec now;
    uint64_t best = UINT64_MAX, ns = 0;
    for (unsigned attempt = 0; attempt < 3; attempt++) {
        uint64_t a = host_ticks();
        if (clock_gettime(CLOCK_MONOTONIC_RAW, &now)) return 0;
        uint64_t b = host_ticks();
        if (b < a || b - a >= best) continue;
        best = b - a;
        *ticks = a + best / 2;
        ns = (uint64_t)now.tv_sec * 1000000000 + now.tv_nsec;
        if (best <= 8192) break;
    }
    return ns;
}

void bb_clock_stop(struct machine *m) {
    if (m->wall_clock) return;
    m->idle_ns = raw_ns(&m->idle_ticks);
}

// All CPUs are stopped. Leave sub-2ms handoffs alone and retain 100us
// at longer boundaries. Track raw nanoseconds and actual host ticks
// separately so rounding the advertised TSC rate cannot build up drift
// over hours while a controller waits for a new task.
static uint64_t idle(const struct machine *m, int khz, uint64_t *ticks) {
    if (!m->idle_ns) return 0;
    if (host_ticks() < m->idle_ticks + (uint64_t)khz) return 0;
    uint64_t end = 0;
    uint64_t now = raw_ns(&end);
    if (now < m->idle_ns + 2000000 || end < m->idle_ticks + (uint64_t)khz) return 0;
    *ticks = end - m->idle_ticks - khz / 10;
    return now - m->idle_ns - 100000;
}

// Return the host timestamp corresponding to the installed kvmclock
// value, including any time spent between the two ioctls.
static int set_clock(struct machine *m, int khz, uint64_t ns, uint64_t *anchor) {
    struct kvm_clock_data set = {.clock = ns}, current;
    uint64_t now;
    if (ioctl(m->vm, KVM_SET_CLOCK, &set) || sample_clock(m->vm, khz, &current, &now)) return -1;
    uint64_t elapsed = current.clock > set.clock ? current.clock - set.clock : 0;
    *anchor = now - (uint64_t)((__uint128_t)elapsed * khz / 1000000);
    return 0;
}

int bb_clock_anchor(struct machine *m, struct kvm_clock_data *clock, int load, uint64_t *anchor) {
    if (load) {
        if (set_clock(m, m->khz, clock->clock, anchor)) return -1;
        bb_clock_stop(m);
        return 0;
    }
    uint64_t ticks = 0, ns = idle(m, m->khz, &ticks);
    if (sample_clock(m->vm, m->khz, clock, anchor) || clock->clock < ns) return -1;
    *anchor -= ticks;
    // Store only virtual time. Never reuse the host wall time at restore.
    *clock = (struct kvm_clock_data){.clock = clock->clock - ns};
    return 0;
}

int bb_tsc_offset(int fd, uint64_t *offset, int load) {
    struct kvm_device_attr attr = {
        .group = KVM_VCPU_TSC_CTRL, .attr = KVM_VCPU_TSC_OFFSET, .addr = (uintptr_t)offset
    };
    return ioctl(fd, load ? KVM_SET_DEVICE_ATTR : KVM_GET_DEVICE_ATTR, &attr);
}

// Charging a stopped interval as execution to the vCPU's last task can
// starve it for seconds after resume on a loaded guest. Exclude exactly
// the same interval on every vCPU and in kvmclock, before any runs.
int bb_clock_resume(struct machine *m) {
    uint64_t ticks = 0, ns = idle(m, m->khz, &ticks);
    if (!ns) return 0;
    struct kvm_clock_data clock;
    uint64_t before, after;
    if (sample_clock(m->vm, m->khz, &clock, &before) || clock.clock < ns ||
        set_clock(m, m->khz, clock.clock - ns, &after)) return -1;
    for (unsigned id = 0; id < m->count; id++) {
        int fd = m->cpu[id].fd;
        uint64_t offset;
        struct {
            uint32_t count, pad;
            struct kvm_msr_entry deadline;
        } msrs = {1, 0, {.index = 0x6e0}};
        if (ioctl(fd, KVM_GET_MSRS, &msrs) != 1 || bb_tsc_offset(fd, &offset, 0)) return -1;
        offset += before - ticks - after;
        if (bb_tsc_offset(fd, &offset, 1)) return -1;
        // The host timer may have expired while parked. Rearm its guest
        // deadline relative to the adjusted counter.
        if (msrs.deadline.data && ioctl(fd, KVM_SET_MSRS, &msrs) != 1) return -1;
    }
    m->suspended_ns += ns;
    if (!m->system) {
        struct timespec wall;
        if (clock_gettime(CLOCK_REALTIME, &wall)) return -1;
        uint64_t value = (uint64_t)wall.tv_sec * 1000000000 + wall.tv_nsec;
        m->box->realtime_ns = value | (m->box->realtime_ns ? 0 : BB_TIME_ONLY);
    }
    return 0;
}
