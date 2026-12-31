#define _GNU_SOURCE
#include "machine.h"
#include <errno.h>
#include <fcntl.h>
#include <sched.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/random.h>
#include <time.h>
#include <unistd.h>

// One session per process. No guest execution between calls.
static unsigned count;
static int engine;
static int kvm = -1, debug;
static struct machine *active;
static uint64_t serial;
static struct timespec started;
static timer_t deadline;
static _Thread_local struct kvm_run *volatile running;
static _Thread_local volatile sig_atomic_t fired;
static _Thread_local uint64_t call_limit; // microseconds, 0 if the timer itself is the limit
static int page_policy;
static unsigned long huge_frames = ~0ul;
static int wall_clock;

// Transparent huge pages can trigger synchronous compaction on a fragmented
// host. Inspect only allocator counts before lockdown. Never change host
// policies. This is a startup hint, so missing counters are harmless.
static int choose_pages(void) {
    const char *opt = getenv("BLOODBOX_PAGE_MODE");
    if (opt && !strcmp(opt, "small")) return -1;
    if (opt && !strcmp(opt, "huge")) return 1;
    int fd = open("/proc/buddyinfo", O_RDONLY | O_CLOEXEC);
    if (fd < 0) return 1;
    char stats[8192];
    ssize_t n = read(fd, stats, sizeof stats - 1);
    close(fd);
    if (n <= 0) return 1;
    stats[n] = 0;
    char *next = NULL;
    int known = 0;
    for (char *line = strtok_r(stats, "\n", &next); line; line = strtok_r(NULL, "\n", &next)) {
        char *zone = strstr(line, "Normal");
        if (!zone) continue;
        char *s = zone + 6;
        unsigned long blocks = 0;
        for (int order = 0; order < 16; order++) {
            char *end;
            unsigned long count = strtoul(s, &end, 10);
            if (end == s) break;
            if (order >= 9) {
                known = 1;
                blocks += count << (order - 9);
            }
            s = end;
        }
        if (huge_frames == ~0ul || blocks > huge_frames) huge_frames = blocks;
    }
    return known ? 0 : 1;
}

static void interrupt(int signo) {
    (void)signo;
    fired = 1;
    if (running) running->immediate_exit = 1;
}

struct machine *bb_active(void) { return active; }
int bb_interrupted(void) { return fired; }
int bb_page_policy(void) { return page_policy; }

int bb_init(uint32_t cpus, int docker) {
    if (!cpus || cpus > MAX_CPUS) return -1;
    if (clock_gettime(CLOCK_MONOTONIC, &started)) return -1;
    count = cpus;
    engine = docker;
    page_policy = choose_pages();
    const char *clock = getenv("BLOODBOX_CLOCK");
    if (clock && strcmp(clock, "wall") && strcmp(clock, "active")) return -1;
    wall_clock = clock && !strcmp(clock, "wall");
    debug = getenv("BLOODBOX_DEBUG") != NULL;
    kvm = open("/dev/kvm", O_RDWR | O_CLOEXEC);
    if (kvm < 3 || ioctl(kvm, KVM_GET_API_VERSION, 0) != KVM_API_VERSION ||
        ioctl(kvm, KVM_CHECK_EXTENSION, KVM_CAP_IMMEDIATE_EXIT) <= 0 ||
        ioctl(kvm, KVM_CHECK_EXTENSION, KVM_CAP_READONLY_MEM) <= 0) return -1;
    struct sigaction action = {.sa_handler = interrupt};
    struct sigevent ev = {.sigev_notify = SIGEV_THREAD_ID, .sigev_signo = SIGALRM};
    ev._sigev_un._tid = gettid();
    sigset_t alarms;
    sigemptyset(&alarms);
    sigaddset(&alarms, SIGALRM);
    if (sigaction(SIGALRM, &action, NULL) || sigprocmask(SIG_UNBLOCK, &alarms, NULL) ||
        timer_create(CLOCK_MONOTONIC, &ev, &deadline))
        return -2;
    bb_sampler_init();
    return bb_guard(count, kvm) ? -3 : 0;
}

static void destroy(struct machine *m) {
    if (!m) return;
    while (m->mark) bb_unmark(m);
    for (unsigned id = 0; id < m->count; id++) {
        struct bb_vcpu *v = &m->cpu[id];
        if (v->run && v->run != MAP_FAILED) munmap(v->run, m->run_size);
        if (v->fd >= 0) close(v->fd);
    }
    if (m->vm >= 0) close(m->vm);
    if (m->base >= 0) close(m->base);
    if (m->origin >= 0) close(m->origin);
    if (m->boot >= 0) close(m->boot);
    if (m->seed_ram) close(m->seed_ram);
    bb_volume_close(m);
    if (m->ram && m->ram != MAP_FAILED) munmap(m->ram, m->size);
    if ((!m->training || m->direct) && m->disk && m->disk != MAP_FAILED)
        munmap(m->disk, m->files.image.size);
    if (!m->training && m->project && m->project != MAP_FAILED)
        munmap(m->project, m->files.project.size);
    free(m->blank);
    if (m->box && m->box != MAP_FAILED) munmap(m->box, BB_MAIL_SIZE);
    free(m->sample);
    free(m->activity);
    free(m->dirty);
    free(m->private_blocks);
    free(m->extents);
    free(m->layer);
    free(m->share);
    free(m->extra_cpu);
    free(m->system_cmd);
    free(m);
}

void bb_stop(void) {
    (void)bb_burst_mode(0);
    destroy(active);
    active = NULL;
}

int bb_terminal(void) {
    return active && active->terminal;
}

int bb_marked(void) { return active && active->mark; }
unsigned bb_savepoint_depth(void) { return active ? active->depth : 0; }
uint64_t bb_savepoint_bytes(unsigned kind) { return active ? bb_level_bytes(active, kind) : 0; }

uint64_t bb_net_received(void) { return active ? active->net.received : 0; }
uint64_t bb_net_transmitted(void) { return active ? active->net.transmitted : 0; }
uint64_t bb_net_dropped(void) { return active ? active->net.dropped : 0; }

int bb_halted(void) {
    return active && active->system ? active->uart.halted : 0;
}

int bb_uses_hvc(void) { return active && active->hvc; }
int bb_port_mode(void) { return active ? active->port.mode : 0; }
int bb_port_connected(void) { return active && !active->uart.halted && bb_port_ready(&active->port); }
uint64_t bb_console_dropped(void) { return active ? active->port.dropped : 0; }

int bb_generation(uint8_t *hex, size_t length) {
    if (!active || !active->system || length < 32) return -1;
    const unsigned char *id = (const void *)active->box;
    const char digits[] = "0123456789abcdef";
    for (unsigned i = 0; i < 16; i++) {
        hex[2*i] = digits[id[i] >> 4];
        hex[2*i+1] = digits[id[i] & 15];
    }
    return 0;
}

uint32_t bb_hinted(void) {
    return active ? active->hinted : 0;
}

uint32_t bb_direct_hint_kib(void) {
    return active ? active->direct_hint_kib : 0;
}

uint32_t bb_observed(void) {
    return active ? active->observed : 0;
}

uint64_t bb_setup_us(void) { return active ? active->setup_us : 0; }
int bb_wall_clock(void) { return wall_clock; }
uint64_t bb_suspended_us(void) { return active ? active->suspended_ns / 1000 : 0; }

int bb_metrics(struct bb_metrics *out) {
    struct timespec wall, cpu;
    if (!active || clock_gettime(CLOCK_PROCESS_CPUTIME_ID, &cpu) ||
        clock_gettime(CLOCK_MONOTONIC, &wall)) return -1;
    *out = (struct bb_metrics){
        .instance = active->instance,
        .elapsed_us = ((wall.tv_sec - started.tv_sec) * 1000000000LL +
                       (wall.tv_nsec - started.tv_nsec)) / 1000,
        .cpu_us = cpu.tv_sec * 1000000LL + cpu.tv_nsec / 1000
    };
    return bb_counters(active, out);
}
uint64_t bb_saved_bytes(void) { return active ? active->saved_bytes : 0; }
uint64_t bb_hint_us(void) { return active ? active->hint_us : 0; }
uint64_t bb_launch_hint_us(void) { return active ? active->launch_hint_us : 0; }
int bb_ram_readahead(void) { return active && active->ram_readahead; }
uint64_t bb_readahead_us(void) { return active ? active->readahead_us : 0; }
uint64_t bb_readahead_kib(void) { return active ? active->readahead_kib : 0; }
uint64_t bb_readahead_scans(void) { return active ? active->scans : 0; }
uint32_t bb_launch_hint_kib(void) { return active ? active->launch_hint_kib : 0; }

int bb_balloon_set(uint32_t mib) { return bb_balloon_target(active, mib); }

uint64_t bb_balloon_field(uint32_t field) {
    if (!active || !active->compat) return 0;
    const struct bb_balloon *b = &active->balloon;
    switch (field) {
    case 0: return bb_balloon_ready(active);
    case 1: return bb_balloon_reports(active);
    case 2: return b->target;
    case 3: return b->actual;
    case 4: return b->reported;
    case 5: return b->advised;
    default: return 0;
    }
}

int bb_tuned(void) {
    return active && active->tuned;
}

int bb_pages(void) {
    if (!active) return 0;
    if (active->base >= 0) return 3;
    return active->huge ? 2 : 1;
}

uint32_t bb_sparse_mib(void) {
    return active ? active->sparse / MIB : 0;
}

int bb_private_disk(void) {
    if (!active || !active->drive_count) return 0;
    for (unsigned i = 0; i < active->drive_count; i++)
        if (active->drive[i].fd >= 0) return 0;
    return 1;
}

uint32_t bb_drive_size(unsigned i) {
    return active && i < active->drive_count ? active->drive[i].size / MIB : 0;
}

int bb_prefetch_enabled(void) {
    return active && active->prefetch;
}

static int slot(struct machine *m, int id, uint64_t gpa, void *ptr, size_t n, int flags) {
    struct kvm_userspace_memory_region region = {
        .slot = id, .guest_phys_addr = gpa, .userspace_addr = (uintptr_t)ptr,
        .memory_size = n, .flags = flags
    };
    return ioctl(m->vm, KVM_SET_USER_MEMORY_REGION, &region);
}

static int setup(struct machine *m) {
    m->instance = ++serial;
    m->vm = ioctl(kvm, KVM_CREATE_VM, 0);
    struct kvm_pit_config pit = {0};
    if (m->vm < 0 || ioctl(m->vm, KVM_SET_TSS_ADDR, 0xfffbd000ul) ||
        ioctl(m->vm, KVM_CREATE_IRQCHIP, 0) || ioctl(m->vm, KVM_CREATE_PIT2, &pit))
        return -1;
    m->box = mmap(NULL, BB_MAIL_SIZE, PROT_READ | PROT_WRITE,
        MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (m->box == MAP_FAILED) return -1;
#ifdef KVM_CAP_PRE_FAULT_MEMORY
    const char *opt = getenv("BLOODBOX_PREFETCH");
    m->prefetch = (!opt || strcmp(opt, "0")) &&
        ioctl(m->vm, KVM_CHECK_EXTENSION, KVM_CAP_PRE_FAULT_MEMORY) > 0;
#endif
    // Reserve room for Linux's physical page metadata as well as boot
    // code before asking the allocator for synchronous huge pages.
    unsigned long needed = 32 + m->size / (128 * MIB);
    int large = page_policy > 0 || (!page_policy && (!m->prefetch || huge_frames >= needed));
    m->huge = m->base < 0 && large;
    if (bb_checkpoint_setup(m) || bb_map_ram(m, large)) return -1;
#ifdef MADV_POPULATE_WRITE
    const char *readahead = getenv("BLOODBOX_RAM_READAHEAD");
    m->ram_readahead = (!readahead || strcmp(readahead, "0")) &&
        m->prefetch && bb_sampler_ready() && !m->system && !m->training && !m->tracing;
#endif
    // Accumulate writes in backed slots. If GET_DIRTY_LOG clears the
    // kernel log, maintain the same union in userspace.
    struct kvm_enable_cap manual = {
        .cap = KVM_CAP_MANUAL_DIRTY_LOG_PROTECT2,
        .args[0] = KVM_DIRTY_LOG_MANUAL_PROTECT_ENABLE
    };
    m->manual_dirty = !ioctl(m->vm, KVM_ENABLE_CAP, &manual);
    if (bb_tracking(m, m->base >= 0)) return -1;
    if (m->system && (slot(m, 1, BB_GENID_GPA, m->box, 4096, KVM_MEM_READONLY) ||
                      (m->base < 0 && bb_new_generation(m, 0)))) return -1;
    if (!m->compat && (
        slot(m, 1, BB_BOX, m->box, BB_MAIL_SIZE, 0) ||
        slot(m, 2, BB_DISK(BB_WIDE(m)), m->disk, m->files.image.size, KVM_MEM_READONLY) ||
        (m->project && slot(m, 3, BB_PROJECT(BB_WIDE(m)), m->project, m->files.project.size, KVM_MEM_READONLY)) ||
        (m->drive_count && slot(m, VOLUME_SLOT, BB_VOLUME(BB_WIDE(m)), m->drive[0].data, m->files.volume.size, 0))))
        return -1;

    int size = ioctl(kvm, KVM_GET_VCPU_MMAP_SIZE, 0);
    if (size < (int)sizeof(struct kvm_run)) return -1;
    m->run_size = size;
    for (unsigned id = 0; id < m->count; id++) {
        struct bb_vcpu *v = &m->cpu[id];
        v->fd = ioctl(m->vm, KVM_CREATE_VCPU, id);
        if (v->fd < 0 || bb_cpuid(m, id, kvm)) return -1;
        v->run = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, v->fd, 0);
        if (v->run == MAP_FAILED) return -1;
    }
    m->wall_clock = wall_clock;
    m->khz = ioctl(m->cpu[0].fd, KVM_GET_TSC_KHZ, 0);
    struct kvm_device_attr attr = {.group = KVM_VCPU_TSC_CTRL, .attr = KVM_VCPU_TSC_OFFSET};
    if (m->khz <= 0 || ioctl(m->cpu[0].fd, KVM_HAS_DEVICE_ATTR, &attr)) return -1;
    return 0;
}

static void disk_hint(struct machine *m, unsigned id, uint16_t port, const uint8_t *buf) {
    uint32_t index;
    memcpy(&index, buf, sizeof index);
    if (!m->prefetch) return;
    if (port == BB_VOLUME_HINT) {
        uint64_t offset = (uint64_t)(index & ~BB_WRITE_HINT) << BB_VOLUME_SHIFT;
        size_t bytes = m->files.volume.size;
        if (!m->drive_count || offset >= bytes) return;
        size_t n = 1u << BB_VOLUME_SHIFT;
        if (n > bytes - offset) n = bytes - offset;
#ifdef MADV_POPULATE_WRITE
        // Only this VM's writable working clone can be populated. Warming
        // the host mapping first enables writable stage-2 translations.
        // Pages that the guest has read since a clone have read-only ones,
        // which a prefetch would keep. Unmap the range to drop those. The
        // data of a shared mapping stays in the file. A private mapping
        // replaces the page on a write, and that drops the translation.
        if (index & BB_WRITE_HINT) {
            uint8_t *range = m->drive[0].data + offset;
            if (m->drive[0].fd >= 0) (void)madvise(range, n, MADV_DONTNEED);
            (void)madvise(range, n, MADV_POPULATE_WRITE);
        }
#endif
        bb_prefetch(m, id, BB_VOLUME(BB_WIDE(m)) + offset, n);
        return;
    }
    uint64_t bytes = port == BB_ROOT_HINT ? m->files.image.size : m->files.project.size;
    uint64_t base = port == BB_ROOT_HINT ? BB_DISK(BB_WIDE(m)) : BB_PROJECT(BB_WIDE(m));
    uint64_t offset = (uint64_t)index << BB_WINDOW_SHIFT;
    uint64_t n = 1ull << BB_WINDOW_SHIFT;
    if (offset >= bytes) return;
    if (n > bytes - offset) n = bytes - offset;
    bb_prefetch(m, id, base + offset, n);
}

// The compact kernel patches its text during startup. Sharing the original
// ELF pages would introduce a copy fault for nearly every patch. The
// operator can instead prepare the executable section from a trusted boot.
// Only equal bytes may be shared. All writes still use ordinary CoW.
uint32_t bb_shared_code(void) { return active ? active->shared_kib : 0; }

int bb_code_file(struct machine *m, size_t *bytes) {
    if (!m || m->base >= 0 || m->seed_ram || m->mark || m->compat || m->count != 1 ||
        m->engine || m->direct || m->side || m->drive_count) return -1;
    int fd = bb_open_file("build/kernel-text");
    if (fd < 0) return -2;
    struct stat s;
    const size_t start = 2 * MIB;
    if (fstat(fd, &s) || !S_ISREG(s.st_mode) || s.st_uid != geteuid() ||
        (s.st_mode & 0777) != 0400 || s.st_size < 2*MIB || s.st_size > 16*MIB ||
        s.st_size % (2 * MIB) || start + s.st_size > m->size) {
        close(fd);
        return -2;
    }
    *bytes = s.st_size;
    return fd;
}

int bb_share_code(void) {
    struct machine *m = active;
    if (m && m->code_end && !m->mark) return 0;
    if (m && m->origin >= 0) return -1; // the checkpoint has its own text
    size_t n;
    const size_t start = 2 * MIB;
    int fd = bb_code_file(m, &n);
    if (fd < 0) return fd;
    uint8_t *view = mmap(NULL, n, PROT_READ | PROT_WRITE, MAP_PRIVATE, fd, 0);
    close(fd);
    if (view == MAP_FAILED) return -2;
    uint8_t *dest = m->ram + start;
    size_t shared = n;
    for (size_t i = 0; i < n; i += 4096) {
        if (!memcmp(view + i, dest + i, 4096)) continue;
        shared -= 4096;
        if (shared < n * 3 / 4) {
            munmap(view, n);
            return -2;
        }
        memcpy(view + i, dest + i, 4096);
    }
    // Move the verified private view into our own stopped guest's address
    // range. Any failure here makes the target mapping unsafe to resume.
    bb_end_series(m);
    if (mremap(view, n, n, MREMAP_MAYMOVE | MREMAP_FIXED, dest) == MAP_FAILED) {
        munmap(view, n);
        bb_stop();
        return -3;
    }
    m->code_start = start;
    m->code_end = start + n;
    m->shared_kib = shared / 1024;
    bb_prefetch(m, 0, start, n);
    return 0;
}

// Most calls finish before the first tick and pay nothing for it.
#define TICK_US 250000
static int arm_call(uint64_t now) {
    uint64_t us = call_limit - now;
    if (us > TICK_US) us = TICK_US;
    struct itimerspec ts = {.it_value = {us / 1000000, (us % 1000000) * 1000}};
    return timer_settime(deadline, 0, &ts, NULL);
}

static int expired(struct machine *m) {
    if (!call_limit) return 1;
    uint64_t now = bb_microseconds();
    if (now >= call_limit || bb_attend(m)) return 1;
    m->cpu[0].run->immediate_exit = 0;
    fired = 0;
    return arm_call(now) != 0;
}

// Some nested Intel hosts refuse to enter a vCPU for a while with VM
// instruction error 7, an invalid control field, and then accept the same
// vCPU unchanged. The refused entry has not run any guest code and KVM keeps
// its pending events, so repeating it is safe. The time limit of the call
// ends the attempts. A limit on refusals alone cannot work: KVM enters many
// times without an exit to this process, so successes in between are unseen.
#define ENTRY_CONTROLS 7
static int refused(const struct kvm_run *r) {
    return r->exit_reason == KVM_EXIT_FAIL_ENTRY &&
        r->fail_entry.hardware_entry_failure_reason == ENTRY_CONTROLS;
}

int bb_run(struct machine *m, unsigned id) {
    struct bb_vcpu *v = &m->cpu[id];
    struct kvm_run *r = v->run;
    for (;;) {
        if (!id && fired && expired(m)) { fired = 1; return -2; }
        if (!id && bb_sampler_due()) bb_sampler_tick(m);
        if (id) bb_hold_point();
        if (m->count > 1 && bb_stopping()) return 0;
        int n = ioctl(v->fd, KVM_RUN, 0);
        v->pending_io = 0;
        if (n < 0) {
            if (errno == EINTR || (id && errno == EAGAIN)) continue;
            if (debug) perror("KVM_RUN");
            return -1;
        }
        if (refused(r)) { sched_yield(); continue; }
        if (m->system && (r->exit_reason == KVM_EXIT_SHUTDOWN ||
                          r->exit_reason == KVM_EXIT_SYSTEM_EVENT)) {
            enum bb_halt_reason reason = BB_HALT_UNKNOWN;
            if (r->exit_reason == KVM_EXIT_SYSTEM_EVENT) {
                if (r->system_event.type == KVM_SYSTEM_EVENT_RESET) reason = BB_HALT_RESET;
                if (r->system_event.type == KVM_SYSTEM_EVENT_SHUTDOWN) reason = BB_HALT_POWEROFF;
                if (r->system_event.type == KVM_SYSTEM_EVENT_CRASH) reason = BB_HALT_CRASH;
            }
            bb_halt(m, reason);
            return id ? 2 : 0;
        }
        v->pending_io = 1;
        if (r->exit_reason == KVM_EXIT_MMIO) {
            if (!r->mmio.is_write) memset(r->mmio.data, 0xff, sizeof r->mmio.data);
            if (m->compat || m->side) {
                int rc = bb_mmio(m, r);
                if (rc > 0) return id ? 2 : 0;
                if (rc < 0) {
                    if (debug) fprintf(stderr, "virtio MMIO failed at 0x%llx\n", r->mmio.phys_addr);
                    return -1;
                }
            }
            continue;
        }
        if (r->exit_reason != KVM_EXIT_IO) {
            if (debug && r->exit_reason == KVM_EXIT_FAIL_ENTRY)
                fprintf(stderr, "vCPU %u cannot enter the guest, hardware reason 0x%llx\n", id,
                        (unsigned long long)r->fail_entry.hardware_entry_failure_reason);
            else if (debug) fprintf(stderr, "vCPU %u KVM exit %u\n", id, r->exit_reason);
            return -1;
        }
        size_t len = (size_t)r->io.size * r->io.count;
        if (r->io.data_offset > m->run_size || len > m->run_size - r->io.data_offset)
            return -1;
        uint8_t *buf = (uint8_t *)r + r->io.data_offset;
        if (m->system && !m->hvc && r->io.port >= 0x3f8 && r->io.port <= 0x3ff) {
            int rc = bb_uart_io(m, r, buf);
            if (rc < 0) return -1;
            if (rc > 0) return id ? 2 : 0;
        } else if (m->system && r->io.direction == KVM_EXIT_IO_OUT && len == 1 &&
                   ((r->io.port == 0x64 && *buf == 0xfe) ||
                    (r->io.port == 0xcf9 && (*buf & 6) == 6))) {
            bb_halt(m, BB_HALT_RESET);
            return id ? 2 : 0;
        } else if (m->system && r->io.direction == KVM_EXIT_IO_OUT && len == 1 &&
                   r->io.port == BB_SLEEP_CONTROL &&
                   (*buf & 0x3c) == (0x20 | (BB_SLEEP_S5 << 2))) {
            bb_halt(m, BB_HALT_POWEROFF);
            return id ? 2 : 0;
        } else if (r->io.direction == KVM_EXIT_IO_IN) {
            // A missing PS/2 controller has floating status/data lines.
            // Zero incorrectly starts the guest's keyboard timeout loop.
            uint16_t port = r->io.port;
            int value = port == 0x3fd ? 0x60 :
                m->compat && (port == 0x64 || port == 0x60) ? 0xff : 0;
            memset(buf, value, len);
        } else if (!m->compat && len == 4 && (r->io.port == BB_ROOT_HINT || r->io.port == BB_PROJECT_HINT ||
                               r->io.port == BB_VOLUME_HINT)) {
            disk_hint(m, id, r->io.port, buf);
            // A short command need not allocate a bitmap or arm a timer.
            // Root read hints are 64 KiB windows and may repeat.
            if (!id && r->io.port == BB_ROOT_HINT && m->launch_hints && !--m->launch_hints)
                bb_watch_launch(m, 1);
        } else if (!m->compat && r->io.port == BB_PORT && len == 1) {
            if (id) return -1;
            if (*buf == 2) return 1;
            if (*buf != 1) return -1;
            // Normally the next call completes OUT on re-entry. Only a
            // checkpoint needs the extra KVM_RUN to materialize CPU state.
            return 0;
        } else if (debug && r->io.port == 0x3f8 && len == 1) {
            fputc(*buf, stderr);
        }
    }
}

static int enter(struct machine *m, uint32_t ms) {
    int draining = m->system && !m->hvc && m->uart.transmit == BB_TX_DRAINING;
    if (draining) ms = 1;
    if (m->refresh_ram) bb_refresh_ram(m);
    if (bb_clock_resume(m)) return -1;
    struct kvm_run *r = m->cpu[0].run;
    fired = r->immediate_exit = 0;
    if (m->compat && bb_mmio_resume(m)) return -1;
    running = r;
    uint64_t now = bb_microseconds();
    call_limit = now + (uint64_t)ms * 1000;
    if (arm_call(now)) { running = NULL; call_limit = 0; return -1; }
    if (m->side) bb_net_run(m);
    if (m->count > 1) bb_resume_workers(m);
    int rc = bb_run(m, 0);
    if (m->count > 1 && bb_pause_workers()) rc = -1;
    if (m->side && bb_net_pause()) rc = -1;
    bb_clock_stop(m);
    timer_settime(deadline, 0, &(struct itimerspec){0}, NULL);
    running = NULL;
    call_limit = 0;
    if (fired && rc >= 0) fired = 0; // a late tick, the guest has answered
    if (fired && rc != -1) {
        // A UART completion is a device event, not the agent deadline.
        // The agent checks its absolute deadline before each new slice.
        if (draining) return bb_uart_drained(m);
        return -2;
    }
    if (rc == 1) {
        if (m->report_only) { m->free_known = 1; return 0; }
        bb_discard_free(m);
        bb_sample_ram(m);
        return 0;
    }
    return rc;
}

#include "burst.h"

// The space that the file takes, including blocks it shares with others.
uint64_t bb_stored_bytes(const char *path) {
    struct stat s;
    return stat(path, &s) ? 0 : (uint64_t)s.st_blocks * 512;
}

int64_t bb_disk_size(const char *path) {
    int fd = bb_open_file(path);
    if (fd < 0) return -1;
    struct stat s;
    int rc = fstat(fd, &s);
    close(fd);
    if (rc || !S_ISREG(s.st_mode) || s.st_size <= 0 ||
        s.st_size % 4096 || (uint64_t)s.st_size > BB_MAX_DISK) return -1;
    return s.st_size;
}

static uint8_t *map_disk(const char *path, uint64_t bytes, struct bb_file_id *id, int shared) {
    if (!bytes || bytes > BB_MAX_DISK || bytes % 4096) return MAP_FAILED;
    int fd = bb_open_file(path);
    if (fd < 0) return MAP_FAILED;
    struct stat s;
    uint8_t *ptr = MAP_FAILED;
    if (!fstat(fd, &s) && S_ISREG(s.st_mode) && (uint64_t)s.st_size == bytes) {
        *id = bb_id(&s);
        ptr = mmap(NULL, bytes, PROT_READ, shared ? MAP_SHARED : MAP_PRIVATE, fd, 0);
    }
    close(fd);
    return ptr;
}

// Stage-two faults dominate the first program of a small restored guest,
// above all on a nested host. Copy the occupied extents into huge pages
// instead of sharing them when that is only a few MiB. Larger guests, disks
// and trained working sets keep file-backed copy-on-write. A short trained
// list is both faster and smaller than a complete copy.
// Without huge pages the copy costs more, and new memory faults in slowly
// either way. It pays off for a guest that has only run a shell.
#define SCARCE_EAGER_LIMIT (20 * MIB)
// A saved boot of the same kernel, image and shape replaces a cold boot.
// It must end up as an ordinary fresh machine or not be used at all. A fork
// can start in the same way and then add what its source changed.
enum { FRESH = 1, FORK };
static int pristine;
// Increase the recipe when a boot state should contain something else. Launches
// then replace the states of earlier versions.
#define BOOT_RECIPE 2
void bb_pristine(int kind) { pristine = kind; }

// The largest checkpoint to copy while a command runs. Every copy is private
// memory, so one VM may take at most an eighth of the free huge pages once it
// needs more than the first 256 MiB. Many large forks then share again.
static size_t late_limit(unsigned long needed) {
    const size_t blocks = huge_frames > needed ? huge_frames - needed : 0, first = 256 * MIB / (2 * MIB);
    if (blocks < first) return 0;
    if (blocks / 8 <= first) return 256 * MIB;
    return blocks / 8 < LATE_LIMIT / (2 * MIB) ? blocks / 8 * 2 * MIB : LATE_LIMIT;
}

static int eager_restore(struct machine *m, const char *profile) {
    size_t data;
    if (pristine) return bb_checkpoint_data(m->base, m->size, BB_EAGER_LIMIT, NULL) != SIZE_MAX;
    if (m->base < 0 || m->system || m->drive_count || m->tracing || bb_planned()) return 0;
    const char *opt = getenv("BLOODBOX_RESTORE"), *prefetch = getenv("BLOODBOX_PREFETCH");
    if (opt && !strcmp(opt, "shared")) return 0;
    int forced = opt && !strcmp(opt, "copy");
    if (!forced && ((prefetch && !strcmp(prefetch, "0")) || bb_trained(m, m->side ? "" : profile))) return 0;
    unsigned long needed = 16 + m->size / (128 * MIB);
    int scarce = page_policy < 0 || (!page_policy && huge_frames < needed);
    size_t limit = scarce ? SCARCE_EAGER_LIMIT : BB_EAGER_LIMIT;
    // Decide about a larger copy when a command turns out to take long.
    size_t late = forced || scarce ? 0 : late_limit(needed);
    m->extents = calloc(m->size / (64 * 4096), sizeof *m->extents);
    data = bb_checkpoint_data(m->base, m->size, forced ? SIZE_MAX : late ? late : limit, m->extents);
    if (late && m->extents && data != SIZE_MAX && data > limit) {
        if (data >= LATE_MINIMUM) m->late_us = bb_late_copy(data);
        return 0;
    }
    int copy = data != SIZE_MAX && (forced || data <= limit);
    // The extents allow a rewind in place. A larger copy that the caller asked
    // for gets a write log on its first rewind instead.
    if (!copy || data > LATE_LIMIT) {
        free(m->extents);
        m->extents = NULL;
    }
    return copy;
}

int bb_start(const char *image, const char *snap, uint32_t mib, uint64_t disk_len,
             const char *project, uint64_t project_len, const char *volume,
             const char *extra, const char *cmdline, const char *profile, const char *kernel,
             int system, int direct, int cycle, int hvc, int port) {
    uint64_t begin = bb_microseconds();
    if (mib < 32 || mib > MAX_MIB || strlen(cmdline) >= BB_CMDLINE_SIZE) return -1;
    if (direct && (*kernel || system || engine || mib < 64 || disk_len % (2 * MIB))) return -1;
    if (system && (engine || *project || !*volume || mib < 64 || *image || disk_len))
        return -1;
    if (cycle && (!system || !active || !active->system || active->mark || *snap ||
                  (cycle != 2 && (cycle != 1 || !active->uart.halted)))) return -8;
    if (*kernel && (engine || mib < 256 || strlen(kernel) > 48 ||
        strspn(kernel, "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-")
            != strlen(kernel))) return -1;
    struct machine *m = calloc(1, sizeof *m);
    if (!m) return -1;
    m->vm = m->base = m->origin = m->boot = -1;
    m->count = count;
    m->engine = engine;
    m->system = system;
    m->hvc = system && (cycle ? active->hvc : hvc);
    if (system) m->port.mode = cycle ? active->port.mode : port;
    m->direct = direct;
    m->side = bb_link_side();
    m->compat = system || *kernel;
    if (m->compat) {
        // A Linux reporting cycle scans the zone's free lists with local
        // interrupts disabled. On a large, cold fork this can demand-fault
        // over a GiB of page metadata. Explicit inflation still works.
        // Restores replace this default with the exact saved device state.
        const char *report = getenv("BLOODBOX_PAGE_REPORTING");
        m->balloon.no_reports = report ? !strcmp(report, "0") : mib > 8192;
    }
    if (*kernel) {
        snprintf(m->bzimage, sizeof m->bzimage, "build/kernels/%s/vmlinuz", kernel);
        snprintf(m->initramfs, sizeof m->initramfs, "build/kernels/%s/%s", kernel,
                 system ? "boot-initrd" : "initrd");
        if (system) {
            int fd = bb_open_file(m->initramfs);
            if (fd >= 0) close(fd);
            else if (errno == ENOENT) m->initramfs[0] = 0;
            else { free(m); return -5; }
        }
    }
    if (system) {
        m->system_cmd = calloc(1, BB_CMDLINE_SIZE);
        if (!m->system_cmd) { free(m); return -1; }
        strcpy(m->system_cmd, cycle ? active->system_cmd : cmdline);
    }
    for (unsigned id = 0; id < count; id++) m->cpu[id].fd = -1;
    m->size = (size_t)mib * MIB;
    int rc = -1;
    if (!system) {
        m->disk = map_disk(image, disk_len, &m->files.image, direct);
        if (m->disk == MAP_FAILED) goto fail;
    }
    if (*project) {
        m->project = map_disk(project, project_len, &m->files.project, 0);
        if (m->project == MAP_FAILED) goto fail;
    }
    if (pristine != FORK) m->base = bb_take_template();
    if (m->base < -1) goto fail;
    m->seed_ram = bb_take_seed_ram();
    if (m->seed_ram && (m->base >= 0 || *snap || system || *volume || m->side)) goto fail;
    m->template_base = m->base >= 0;
    if (m->base >= 0 && getenv("BLOODBOX_TRACE")) {
        // A linked exercise needs a fresh, live network. The group API
        // supplies a disposable switch and a new endpoint for every VM.
        if (m->side && !bb_linked()) goto fail;
        m->tracing = !strcmp(getenv("BLOODBOX_TRACE"), "precise") ? 2 : 1;
    }
    if (*snap) {
        if (m->base >= 0) { rc = -4; goto fail; }
        m->base = bb_open_file(snap);
        if (m->base < 0) { rc = -2; goto fail; }
        if (pristine && bb_recipe(m->base) != BOOT_RECIPE) { rc = -4; goto fail; }
    }
    if (cycle) {
        if (m->base >= 0) { rc = -8; goto fail; }
        // Virtio needs only the disk geometry during boot. The original
        // working mappings remain owned by the stopped machine until commit.
        m->files.volume = active->files.volume;
        m->drive_count = active->drive_count;
        for (unsigned i = 0; i < m->drive_count; i++)
            m->drive[i].size = active->drive[i].size;
    } else if (bb_volume_start(m, volume, extra)) { rc = -7; goto fail; }
    int copied = eager_restore(m, profile);
    if (pristine && !copied) { rc = -4; goto fail; }
    if (copied) {
        // From here on this is an ordinary fresh machine with known
        // contents. The descriptor serves only a rewind without a mark.
        m->origin = m->base;
        m->base = -1;
    }
    if (setup(m)) { rc = -3; goto fail; }
    if (m->origin >= 0) {
        uint64_t mapped = bb_microseconds();
        if (!pristine) bb_open_share(m);
        int copy = bb_copy_origin(m);
        // The snapshot itself holds every page.
        if (m->share && (bb_close_share(m) || copy)) copy = bb_copy_origin(m);
        if (copy) { rc = -4; goto fail; }
        if (pristine == FORK) {
            // Without its template the next start would be a fresh VM. Keep it
            // until this one has succeeded.
            int fd = bb_take_template();
            if (fd < 0 || bb_keep_template(fd)) { close(fd); goto fail; }
            m->template_base = 1;
            if (!bb_layered(fd)) { close(fd); rc = -4; goto fail; }
            if (bb_add_layer(m, fd, snap)) { rc = -4; goto fail; }
        }
        if (bb_load_origin(m)) { rc = -4; goto fail; }
        if (pristine == FORK) close(bb_take_template());
        m->setup_us = mapped - begin;
        m->hint_us = bb_microseconds() - mapped;
        if (pristine == FRESH) {
            bb_keep_boot(m, m->origin, snap);
            m->origin = -1;
        } else if (m->extents) {
            m->owned = 1;
            // Everything saved is mapped. Without huge pages, a long command
            // still gains from free pages in bulk.
            m->warmed = m->size;
            if (!m->huge && !bb_find_blanks(m))
                m->warm = m->blanks && m->prefetch && bb_sampler_ready() && !m->training && !m->tracing;
        }
    } else if (m->base >= 0) {
        if (bb_load(m)) { rc = -4; goto fail; }
        uint64_t loaded = bb_microseconds();
        m->setup_us = loaded - begin;
        if (!m->tracing) bb_apply_hints(m, m->side ? "" : profile);
        else if (m->tracing == 2) bb_refine_trace(m);
        m->hint_us = bb_microseconds() - loaded;
        m->warm = m->prefetch && bb_sampler_ready() && !m->system && !m->training && !m->tracing;
    } else {
        if (bb_boot(m, system ? m->system_cmd : cmdline)) { rc = -5; goto fail; }
        m->setup_us = bb_microseconds() - begin;
        bb_boot_hints(m);
        // Large guests, and hosts which cannot prepare translations, take
        // seconds to boot when the host is busy.
        uint32_t boot_ms = engine || m->compat || BB_WIDE(m) || count > 16 ||
            m->size > 1024 * MIB || !m->prefetch ? 30000 : 5000;
        int failed = !system && enter(m, boot_ms);
        bb_sampler_end(m);
        if (failed) { rc = -6; goto fail; }
    }
    if (cycle && bb_volume_adopt(m, active)) { rc = -8; goto fail; }
    if (bb_net_reset(m)) goto fail; // this machine replaces an earlier one
    m->reseed = 1;
    bb_stop();
    active = m;
    if (m->base < 0 && m->compat && !m->system && !m->huge && m->prefetch && m->size <= 1024 * MIB) {
        uint64_t start = bb_microseconds();
        bb_trim_zeros();
        m->hint_us += bb_microseconds() - start;
    }
    return 0;
fail:
    if (debug) perror("bloodbox start");
    destroy(m);
    return rc;
}

static int finish_io(void) {
    if (!active) return -1;
    for (unsigned id = 0; id < active->count; id++) {
        struct bb_vcpu *v = &active->cpu[id];
        if (!v->pending_io) continue;
        v->run->immediate_exit = 1;
        int rc = ioctl(v->fd, KVM_RUN, 0);
        v->run->immediate_exit = 0;
        if (rc != -1 || errno != EINTR) return -1;
        v->pending_io = 0;
    }
    return 0;
}

// Publish the state right after boot, before any request of the caller. A
// shell command loads the shell, the tools that nearly every task uses and the
// interpreter of the image into the guest's page cache. It also makes the guest
// report its free pages, so no later VM repeats these steps. The programs have
// ended when the state is saved. This is only a cache: a stale file is replaced
// and a lost race is harmless.
// On -2 the VM has stopped. On -3 the programs need more memory than a launch
// can copy quickly. The lean form loads the shell alone.
#define BOOT_WARMUP \
    "for t in cat sed grep ls; do $t --help; done >/dev/null 2>&1 </dev/null; " \
    "if command -v node; then node -e 0; fi >/dev/null 2>&1 </dev/null; " \
    "if command -v python3; then python3 -c 0; fi >/dev/null 2>&1 </dev/null; :"
int bb_cache_boot(const char *path, int lean) {
    struct machine *m = active;
    if (!m || m->base >= 0 || m->origin >= 0 || m->seed_ram || m->mark || m->system ||
        m->drive_count || (m->side && m->side != BB_EGRESS) || m->engine || finish_io()) return -1;
    const char *command = lean ? ":" : BOOT_WARMUP;
    struct result res;
    uint8_t bytes[64];
    if (bb_call(EXEC, (const uint8_t *)command, strlen(command), NULL, 0, 10000, 64, 0, &res, bytes, sizeof bytes) ||
        bb_call(PING, NULL, 0, NULL, 0, 1000, 64, 0, &res, bytes, sizeof bytes) || finish_io()) {
        if (active != m) return -2;
        return -1;
    }
    m->reseed = 1; // the copy must not share later random numbers
    size_t pages = m->size / 4096, used = 0;
    uint8_t *map = malloc(pages);
    if (!map || bb_present(m, map, pages)) { free(map); return -1; }
    for (size_t i = 0; i < pages; i++) used += map[i] != 0;
    free(map);
    if (used > BB_EAGER_LIMIT / 4096) return lean ? -1 : -3;
    const struct training none = {0};
    (void)unlink(path);
    m->recipe = BOOT_RECIPE;
    int rc = bb_save(m, path, &none, 0, "", 0);
    m->recipe = 0;
    if (rc < 0) return -1;
    bb_keep_boot(m, bb_open_file(path), path);
    return 0;
}

// Profile an explicitly requested command on a disposable, private restore.
// The original VM remains stopped, with its registers, page tables, pending
// timers, entropy and memory untouched. All workers are idle at both swaps.
// Returns -5 for a refused or failed command, -6 for a timeout and -7 if the
// disposable VM itself stopped.
int bb_train(struct machine *source, int fd, const struct training *opt) {
    if (source != active || source->system || source->side || source->terminal || !opt->timeout || opt->timeout > 120000 ||
        opt->length > 65535 || memchr(opt->command, 0, opt->length) ||
        (opt->op != EXEC && opt->op != PYTHON && opt->op != JAVASCRIPT && opt->op != SHELL)) return -5;
    struct machine *trial = calloc(1, sizeof *trial);
    if (!trial) return -1;
    trial->vm = -1;
    trial->origin = trial->boot = -1;
    trial->base = fcntl(fd, F_DUPFD_CLOEXEC, 3);
    trial->training = trial->reseed = 1;
    trial->size = source->size;
    trial->count = source->count;
    trial->engine = source->engine;
    trial->direct = source->direct;
    trial->compat = source->compat;
    trial->side = source->side;
    memcpy(trial->bzimage, source->bzimage, sizeof trial->bzimage);
    memcpy(trial->initramfs, source->initramfs, sizeof trial->initramfs);
    trial->files = source->files;
    trial->drive_count = source->drive_count;
    // Trace an independent view of the same read-only file. Its PTEs
    // describe the trial alone, even if the source warmed the whole image.
    trial->disk = trial->direct ?
        mremap(source->disk, 0, source->files.image.size, MREMAP_MAYMOVE) : source->disk;
    trial->project = source->project;
    for (unsigned id = 0; id < trial->count; id++) trial->cpu[id].fd = -1;
    if (trial->base < 0 || trial->disk == MAP_FAILED || bb_volume_prepare(trial) ||
        setup(trial) || bb_load(trial)) {
        destroy(trial);
        return -1;
    }
    if (opt->precise) bb_refine_trace(trial);
    active = trial;
    struct result res;
    uint8_t bytes[128];
    // No interpreter argv: a cell warmup requires a resident interpreter.
    // The guest rejects a missing session before any command can start.
    int shell = opt->op == EXEC;
    int rc = bb_call(opt->op, shell ? opt->command : NULL, shell ? opt->length : 0,
                     shell ? NULL : opt->command, shell ? 0 : opt->length,
                     opt->timeout, 64, 0, &res, bytes, sizeof bytes);
    // bb_call may already have destroyed a failed trial VM.
    int status = rc == -4 ? -6 : rc == -5 ? -7 : rc || res.code ? -5 : bb_record_hints(trial, fd);
    bb_stop();
    active = source;
    return status;
}

// Pages that the guest has freed still hold their old bytes. Ask for a
// current map so that a memory template can leave them out. The source
// keeps its memory. A failed request only makes the template larger.
static void find_free_pages(void) {
    struct machine *m = active;
    if (!m || m->free_known || m->system || m->compat || m->mark || m->terminal ||
        m->training || m->seed_ram || m->size < 96 * MIB) return;
    struct result res;
    uint8_t bytes[128];
    m->report_only = 1;
    int rc = bb_call(TRIM, NULL, 0, NULL, 0, 120000, 64, 0, &res, bytes, sizeof bytes);
    if (active != m) return;
    m->report_only = 0;
    if (rc) m->free_known = 0;
}

int bb_snapshot(const char *path, const uint8_t *command, size_t length, uint32_t timeout,
                int durable, uint32_t op, int precise, int incremental,
                const char *published, int track) {
    const struct training opt = {command, length, timeout, durable, op, precise};
    if (!*path) {
        if (finish_io()) return bb_export(NULL, &opt, 0);
        if (!length) find_free_pages();
        // The report ran the guest once more.
        return bb_export(finish_io() ? NULL : active, &opt, incremental);
    }
    if (finish_io()) return -1;
    return bb_save(active, path, &opt, incremental, published, track);
}

int bb_recording(void) { return active && active->rolling; }
int bb_seedable(void) { return active && active->seed_ram; }

int bb_seal_template(void) {
    if (!bb_seedable() || active->mark || active->drive_count || active->side ||
        active->system || active->base >= 0 || active->code_end || finish_io()) return -1;
    int rc = bb_seal_live_ram(active);
    // A failed remap cannot resume a potentially incomplete address space.
    if (rc == -2) bb_stop();
    return rc;
}

int bb_trace_finish(void) {
    int fd = bb_received_file('H', 0, NULL);
    if (fd < 0) return -1;
    int rc = !active || !active->tracing || finish_io() ? -1 : bb_write_plan(active, fd);
    close(fd);
    return rc;
}

int bb_tune(const char *path, const uint8_t *command, size_t length, uint32_t timeout) {
    const struct training opt = {command, length, timeout, 0, EXEC, 1};
    if (!active || active->terminal || active->engine || active->side || active->project || active->drive_count ||
        !*path || !length || finish_io()) return -1;
    return bb_build_profile(active, path, &opt);
}

// Flush and freeze the guest filesystem only for disk-only exports.
// Full machine snapshots instead preserve journal, caches and CPU together.
int bb_save_volume(const char *path, uint32_t index) {
    if (!active || index >= active->drive_count) return -5;
    if (active->terminal) return -2;
    // Whole-system guests have no agent. Capture the drive exactly as
    // presented to the stopped vCPUs. The operator can sync inside first.
    if (active->system) return bb_volume_publish(active, index, path);
    struct result res;
    uint8_t scratch[256];
    int rc = bb_call(VOLUME_FREEZE, NULL, 0, NULL, 0, 30000, 128, 0, &res, scratch, sizeof scratch);
    if (rc) return active ? -1 : -4;
    if (res.code) return -1;
    int saved = bb_volume_publish(active, 0, path);
    // The guest thaws before processing the next mailbox command.
    if (bb_call(PING, NULL, 0, NULL, 0, 30000, 128, 0, &res, scratch, sizeof scratch) || res.code) {
        bb_stop();
        return -4;
    }
    return saved;
}

static int memory_checkpoint(int op) {
    if (finish_io()) return -1;
    if (op == 1 || op == 4) return bb_mark(active, op == 4);
    if (op == 2) {
        if (!active->mark && active->base < 0 && active->origin < 0) return -2;
        if (bb_reset(active)) {
            // A partial CPU state update must never be resumed.
            bb_stop();
            return -3;
        }
        return 0;
    }
    if (op != 3 || !active->mark) return -2;
    bb_unmark(active);
    if (active->base < 0 && !active->mark) {
        (void)bb_tracking(active, 0);
        memset(active->dirty, 0, active->size / (4096 * 8));
    }
    return 0;
}

int bb_memory_checkpoint(int op) {
    // Legacy operations and the rollback of an internal atomic tool must
    // never remove a caller's savepoint. An internal tool has its own mark.
    if (active && active->depth && op != 4 &&
        active->mark == active->levels[active->depth-1].point) return -5;
    return memory_checkpoint(op);
}

// Tickets are monotone within the controller, including across restores.
// Check the top before finishing I/O. A stale or out-of-order call can
// neither advance the machine nor commit a different transaction.
int bb_savepoint(int action, uint32_t ticket) {
    static int sequence;
    if (!active) return -2;
    unsigned depth = active->depth;
    if (action == 1) {
        if (ticket) return -6;
        if (depth == BB_SAVEPOINTS || sequence == INT32_MAX) return -7;
        int rc = memory_checkpoint(active->mark ? 4 : 1);
        if (rc) return rc;
        active->levels[depth].point = active->mark;
        active->levels[depth].ticket = ++sequence;
        active->depth++;
        return sequence;
    }
    if ((action != 2 && action != 3) || !depth || !ticket ||
        active->levels[depth-1].ticket != ticket ||
        active->levels[depth-1].point != active->mark) return -6;
    if (action == 2) {
        int rc = memory_checkpoint(2);
        if (rc) return rc; // a partial reset has already destroyed the VM
    }
    int rc = memory_checkpoint(3);
    if (rc) return rc;
    active->depth--;
    active->levels[depth-1].point = NULL;
    return (int)ticket;
}

// The time slice is the whole-system execution boundary. Unlike a tool
// timeout it represents a successful pause, even if the kernel is idle.
int bb_console(const uint8_t *input, size_t size, const uint8_t *marker, size_t len,
               uint32_t ms, uint32_t limit, int more,
               struct result *res, uint8_t *output, size_t capacity) {
    if (!active || !active->system || !ms || ms > 120000 || !limit ||
        limit > BB_UART_OUT || capacity < limit || size > BB_UART_IN ||
        len > 256 || (len && !marker)) return -1;
    struct bb_uart *u = &active->uart;
    memset(res, 0, sizeof *res);
    if (!u->halted) {
        int n = bb_uart_input(active, input, size);
        if (n < 0) goto fail;
        res->accepted = n;
        // A UART string write may overshoot the limit. Virtio can stop
        // inside a descriptor, so it can fill the whole output buffer.
        active->console_limit = !active->hvc && limit > 8192 ? 8192 : limit;
        active->console_feed = (more || (size_t)n < size) && u->count;
        if (u->pending < active->console_limit &&
            (!len || !memmem(u->tx, u->pending, marker, len))) {
            // Only borrowed during this synchronous call. All vCPUs have
            // stopped before the request buffer can be reused or saved.
            active->console_marker = marker;
            active->console_marker_len = len;
            // Give the guest a slice to leave the COM1 interrupt handler
            // and service the tty before posting another sustained burst.
            if (!active->hvc && u->gap) {
                u->gap = 0;
                ms = 1;
            }
            int rc = active->hvc ? bb_hvc_resume(active) : 0;
            if (!rc) rc = enter(active, ms);
            else if (rc > 0) rc = 0;
            active->console_marker = NULL;
            active->console_marker_len = 0;
            if (!active->hvc && active->console_feed && !u->count) u->gap = 1;
            if (rc && rc != -2) goto fail;
        }
    }
    res->flags = u->halted ? 0 : BB_TTY_ACTIVE;
    res->out_len = u->pending < limit ? u->pending : limit;
    if (len) {
        // A whole Virtio buffer can carry several logical responses.
        // Preserve the suffix for the next controller request.
        const uint8_t *end = memmem(u->tx, res->out_len, marker, len);
        if (end) res->out_len = (uint32_t)(end - u->tx + len);
    }
    memcpy(output, u->tx, res->out_len);
    u->pending -= res->out_len;
    if (u->pending) memmove(u->tx, u->tx + res->out_len, u->pending);
    return 0;
fail:
    bb_stop();
    return -2;
}

int bb_port_exchange(const uint8_t *input, size_t size, const uint8_t *marker, size_t len,
                     uint32_t ms, uint32_t limit, int more,
                     struct result *res, uint8_t *output, size_t capacity) {
    struct machine *m = active;
    if (!m || !m->system || m->port.mode != BB_RAW_PORT || !ms || ms > 120000 ||
        !limit || limit > BB_DATA || capacity < limit || size > BB_DATA ||
        len > 256 || (len && !marker)) return -1;
    struct bb_port_io io = {.input = input, .size = size, .marker = marker, .marker_len = len,
                            .output = output, .limit = limit, .more = more};
    m->console_limit = m->hvc ? BB_UART_OUT : 8192;
    m->console_feed = 0;
    if (!m->uart.halted && m->uart.pending < m->console_limit) {
        m->port_io = &io;
        int rc = bb_port_resume(m);
        // A previous console slice can stop inside a transmit descriptor.
        // The guest may be waiting for its completion with interrupts off.
        if (!rc && m->hvc) rc = bb_hvc_resume(m);
        if (!rc) rc = enter(m, ms);
        m->port_io = NULL;
        if (rc < 0 && rc != -2) { bb_stop(); return -2; }
    }
    *res = (struct result){.accepted = io.accepted, .out_len = io.received,
        .flags = (m->uart.halted ? 0u : BB_TTY_ACTIVE) | (bb_port_connected() ? 16u : 0u) |
                 (m->uart.pending >= m->console_limit ? 32u : 0u)};
    return 0;
}

// Serial commands run against the guest's opt-in service. The distribution
// owns PID 1, the wall clock and VMGenID. The generation page is read-only
// in this machine and must never overlap the service's scratch mailbox.
_Static_assert(4096 + sizeof(struct mailbox) <= BB_MAIL_SIZE, "service mailbox bounds");
static int agent_exchange(struct machine *m, struct mailbox *b, uint32_t ms) {
    struct bb_port_io io = {.agent = b, .input = (uint8_t *)b,
        .size = offsetof(struct mailbox, arg) + b->arg_bytes + b->length};
    uint64_t end = bb_microseconds() + (uint64_t)ms * 1000;
    m->port_io = &io;
    m->console_limit = m->hvc ? BB_UART_OUT : 8192;
    m->console_feed = 0;
    int rc = bb_port_resume(m);
    while (rc >= 0 && !io.done && bb_port_connected()) {
        uint64_t now = bb_microseconds();
        if (now >= end) { rc = -2; break; }
        // A service cannot stop halfway through a call for its caller to
        // read boot logs. Retain the newest half on overflow and account
        // for every dropped byte. Normal console and raw I/O never drop.
        if (m->uart.pending >= m->console_limit) {
            size_t keep = m->console_limit / 2;
            m->port.dropped += m->uart.pending - keep;
            memmove(m->uart.tx, m->uart.tx + m->uart.pending - keep, keep);
            m->uart.pending = keep;
        }
        // Resume an earlier short console read even when the host buffer
        // is now empty. Linux hvc can spin waiting for its last buffer.
        if (m->hvc && (rc = bb_hvc_resume(m))) continue;
        rc = enter(m, (uint32_t)((end - now + 999) / 1000));
    }
    m->port_io = NULL;
    if (rc < 0) return rc;
    return io.done ? 0 : -1;
}

int bb_call(uint32_t op, const uint8_t *arg, size_t arg_len,
            const uint8_t *data, size_t size, uint32_t ms, uint32_t limit,
            uint64_t offset, struct result *res, uint8_t *out, size_t capacity) {
    if (!active || (active->system && (active->port.mode != BB_AGENT_PORT || !bb_port_connected()))) return -1;
    int quick = burst.selected && ms == 10000 && (op == READ || op == WRITE || op == PING);
    if (!quick && burst_join()) { bb_stop(); return -5; }
    int job = op == JOB_START || op == JOB_POLL || op == JOB_STOP || op == JOB_PAUSE || op == JOB_RESUME;
    int cell = op == PYTHON || op == JAVASCRIPT || op == SHELL;
    int stream = op >= STREAM_OPEN && op <= STREAM_CLOSE;
    int process = op >= PROCESS_START && op <= PROCESS_CLOSE;
    int term = op == TERM_OPEN || op == TERM_IO || op == TERM_CLOSE;
    if (active->terminal && op != TERM_IO && op != TERM_CLOSE) return -7;
    if (!active->terminal && (op == TERM_IO || op == TERM_CLOSE)) return -8;
    if (op == TRIM && active->mark) return -6;
    struct mailbox *b = active->system ? (void *)((uint8_t *)active->box + 4096) : active->box;
    if (arg_len >= sizeof b->arg || size > BB_DATA || limit > BB_DATA ||
        ms > 120000 || (op != SPAWN && op != TERM_OPEN && !cell && op != JOB_START &&
                        op != PROCESS_START && arg_len && memchr(arg, 0, arg_len)))
        return -2;
    b->op = op;
    b->timeout_ms = ms;
    b->limit = limit;
    b->offset = offset;
    b->arg_bytes = arg_len;
    b->length = size;
    if (arg_len) memcpy(b->arg, arg, arg_len);
    b->arg[arg_len] = 0;
    if (size) memcpy(b->data, data, size);
    b->realtime_ns = 0;
    __atomic_store_n(BB_CANCEL(b), bb_cancelled() != 0, __ATOMIC_RELAXED);
    if (active->reseed && !active->system) {
        struct timespec now;
        if (getrandom(b->seed, sizeof b->seed, 0) != sizeof b->seed ||
            clock_gettime(CLOCK_REALTIME, &now)) return -3;
        b->realtime_ns = (uint64_t)now.tv_sec * 1000000000 + now.tv_nsec;
        active->reseed = 0;
    }
    if (active->compat) b->result.code = -1;
    active->free_known = 0;
    int program = op == EXEC || op == SPAWN || op == EXEC_MANY || cell;
    bb_sampler_begin(active, program, program || process || job, quick);
    int rc = quick ? burst_call(active) :
             active->system ? agent_exchange(active, b, ms + 1000) : enter(active, ms + 1000);
    if (!quick) bb_sampler_end(active);
    // Take one private copy. A racing or faulty guest can change its own
    // mailbox, including during this copy, so validate the copy alone.
    *res = *(const volatile struct result *)&b->result;
    atomic_signal_fence(memory_order_seq_cst);
    // The guest is untrusted. Never use guest pointers or unchecked lengths.
    if (rc || res->out_len > limit || res->err_len > limit ||
        ((op == EXEC || op == SPAWN || cell || job) &&
         (res->out_total < res->out_len || res->err_total < res->err_len ||
          (res->out_total > res->out_len) != !!(res->flags & 1) ||
          (res->err_total > res->err_len) != !!(res->flags & 2))) ||
        res->out_len + res->err_len > capacity || res->code < 0 ||
        res->code > 255 || res->flags > (process ? 1023u : stream ? 63u : job ? 31u : term || cell ? 15u : 7u) ||
        ((res->flags & BB_JOB_PAUSED) && !(res->flags & BB_JOB_ACTIVE)) ||
        (stream && (res->flags & BB_WRITE_CLOSED) && !(res->flags & BB_STREAM_OPEN)) ||
        res->accepted > (term || op == STREAM_IO || op == PROCESS_IO ? size : 0)) {
        bb_stop();
        return rc == -2 ? -4 : -5;
    }
    active->terminal = term && (res->flags & BB_TTY_ACTIVE) != 0;
    if (res->out_len) memcpy(out, b->out, res->out_len);
    if (res->err_len) memcpy(out + res->out_len, b->err, res->err_len);
    return 0;
}
