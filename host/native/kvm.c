#define _GNU_SOURCE
#include "machine.h"
#include <errno.h>
#include <fcntl.h>
#include <linux/fs.h>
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

// On fragmented hosts kernel decompression and launching a large program
// can each cause tens of thousands of nested faults. Sample the regions
// actually touched. This timer is independent of the KVM_RUN deadline.
#ifdef MADV_POPULATE_WRITE
static timer_t boot_timer;
static int boot_timer_ok;
static _Thread_local volatile sig_atomic_t boot_tick;
static int heap_scan;
static int mending;
static uint64_t warm_clock; // when the guest last resumed, 0 if not warming
static struct {
    uint8_t *map;
    uint8_t seen[512];
    unsigned scans, windows, program;
} boot_scan;

static void boot_alarm(int signo) {
    (void)signo;
    boot_tick = 1;
}

static void init_boot_timer(void) {
    if (page_policy > 0) return;
    struct sigaction action = {.sa_handler = boot_alarm, .sa_flags = SA_RESTART};
    struct sigevent ev = {.sigev_notify = SIGEV_THREAD_ID, .sigev_signo = SIGUSR2};
    ev._sigev_un._tid = gettid();
    sigset_t alarms;
    sigemptyset(&alarms);
    sigaddset(&alarms, SIGUSR2);
    boot_timer_ok = !sigaction(SIGUSR2, &action, NULL) &&
        !sigprocmask(SIG_UNBLOCK, &alarms, NULL) &&
        !timer_create(CLOCK_MONOTONIC, &ev, &boot_timer);
}
#endif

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
#ifdef MADV_POPULATE_WRITE
    init_boot_timer();
#endif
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

static uint64_t microseconds(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) return 0;
    return (uint64_t)ts.tv_sec * 1000000 + ts.tv_nsec / 1000;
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
#if defined(MADV_POPULATE_WRITE) && defined(PAGEMAP_SCAN)
    const char *readahead = getenv("BLOODBOX_RAM_READAHEAD");
    m->ram_readahead = readahead && !strcmp(readahead, "1") &&
        m->prefetch && boot_timer_ok && bb_can_scan() && !m->system &&
        !m->training && !m->tracing && m->size >= 96*MIB;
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

// Batch stage-2 read faults. Hints are optional and preserve CoW. An older
// KVM, a signal or a partial completion can always fall back to demand paging.
uint64_t bb_prefetch(struct machine *m, unsigned id, uint64_t gpa, uint64_t size) {
#ifdef KVM_PRE_FAULT_MEMORY
    if (!m->prefetch) return 0;
    struct kvm_pre_fault_memory p = {.gpa = gpa, .size = size};
    while (p.size) {
        uint64_t left = p.size;
        if (ioctl(m->cpu[id].fd, KVM_PRE_FAULT_MEMORY, &p) || p.size >= left)
            return size - left;
    }
    return size;
#else
    (void)m; (void)id; (void)gpa; (void)size;
    return 0;
#endif
}

// An opt-in path for write-heavy SMP resumes. A private fault during
// KVM_RUN can invalidate translations across every running vCPU. Prepare
// the same bytes here, while all of them are stopped. Keep the existing
// KVM dirty logs. The copy itself does not change contents. A later
// free-page report, however, may zero pages from the backing file.
static int prepare_span(struct machine *m, size_t offset, size_t bytes, unsigned workers) {
    const size_t block = 2 * MIB;
    if (!m->private_blocks) {
        m->private_blocks = calloc((m->size + 64*block-1)/(64*block), sizeof(uint64_t));
        if (!m->private_blocks) return -4;
    }
    bb_flag_pages(m->private_blocks, offset/block, (offset + bytes + block-1)/block);
    m->reconcile_private = 1;
    while (bytes) {
        size_t n = bytes < 128 * MIB ? bytes : 128 * MIB;
        size_t pad = offset % block;
        if (pad || n < block) {
            if (n > block - pad) n = block - pad;
#ifdef MADV_POPULATE_WRITE
            if (madvise(m->ram + offset, n, MADV_POPULATE_WRITE))
#endif
            {
                volatile uint8_t *p = m->ram + offset;
                for (size_t i = 0; i < n; i += 4096) p[i] = p[i];
            }
        } else {
            n &= ~(block-1);
            uint8_t *copy = bb_aligned_ram(n, -1);
            if (copy == MAP_FAILED) return -4;
            madvise(copy, n, page_policy < 0 ? MADV_NOHUGEPAGE : MADV_HUGEPAGE);
            // Use the live mapping. Re-reading the file here would lose
            // changes made since restore, including pending Virtio state.
            bb_parallel_copy(m, copy, offset, n, workers);
            if (mremap(copy, n, n, MREMAP_MAYMOVE | MREMAP_FIXED, m->ram + offset) == MAP_FAILED) {
                // A failed fixed move can leave a hole in the destination.
                munmap(copy, n);
                bb_stop();
                return -5;
            }
        }
        offset += n;
        bytes -= n;
    }
    return 0;
}

struct memory_preparation {
    uint32_t prefetched_kib, private_kib, skipped_kib;
};

// Optional head start for a known, large allocation. The requested range
// counts RAM MiB, skipping the x86 MMIO gap. Never touch a checkpoint,
// shared kernel text or a running vCPU. No guest data changes.
int bb_populate_memory(uint32_t first_mib, uint32_t mib, uint32_t workers,
                       struct memory_preparation *done) {
    struct machine *m = active;
    if (!m || m->base >= 0 || m->origin >= 0 || m->code_end || m->mark || !mib || !workers || workers > MAX_CPUS ||
        (uint64_t)first_mib + mib > m->size / MIB) return -1;
#ifdef MADV_POPULATE_WRITE
    if (!m->prefetch || m->tracing) return -2;
    *done = (struct memory_preparation){0};
    size_t off = (size_t)first_mib * MIB, end = off + (size_t)mib * MIB;
    while (off < end) {
        size_t bytes = end - off;
        if (bytes > 128 * MIB) bytes = 128 * MIB;
        if (off < LOW_RAM && off + bytes > LOW_RAM) bytes = LOW_RAM - off;
        uint64_t done_bytes = bb_parallel_populate(m, off, bytes, workers);
        if (done_bytes == UINT64_MAX) return -4;
        done->prefetched_kib += done_bytes / 1024;
        off += bytes;
    }
    return 0;
#else
    (void)done;
    return -2;
#endif
}

static int prepare_run(struct machine *m, uint64_t offset, size_t bytes, unsigned workers,
                       int writable, struct memory_preparation *done) {
    if (writable) {
        int rc = prepare_span(m, offset, bytes, workers);
        if (rc) return rc;
        done->private_kib += bytes / 1024;
    }
    if (offset >= LOW_RAM) offset += BB_HIGH_RAM - LOW_RAM;
    done->prefetched_kib += bb_parallel_prefetch(m, offset, bytes, workers) / 1024;
    return 0;
}

// Bound both private copies and read translations by the requested budget.
// File offsets stop at the RAM section, before drives and vCPU records.
int bb_prefetch_memory(uint32_t limit_mib, uint32_t workers, int writable, int resident_only,
                       struct memory_preparation *done) {
    struct machine *m = active;
    // Copied RAM has the same layout. Its checkpoint still names the extents.
    int file = !m ? -1 : m->base >= 0 ? m->base : m->origin;
    if (file < 0 || !limit_mib || limit_mib > MAX_MIB ||
        !workers || workers > MAX_CPUS) return -1;
    if (!m->prefetch || m->tracing) return -2;
    size_t left = (size_t)limit_mib * MIB;
    *done = (struct memory_preparation){0};
    unsigned walks = 0, runs = 0;
    for (unsigned i = 0; i < m->regions && left; i++) {
        const struct ram_span *span = &m->region[i];
        if (span->sparse) continue;
        off_t pos = RAM_OFFSET + span->offset, end = pos + span->size;
        while (pos < end && left && ++walks <= 65536) {
            off_t data = lseek(file, pos, SEEK_DATA);
            if (data < 0 && errno == ENXIO) break;
            if (data >= end) break;
            if (data < pos) return -3;
            off_t hole = lseek(file, data, SEEK_HOLE);
            if (hole <= data) return -3;
            if (hole > end) hole = end;
            data &= ~(off_t)4095;
            pos = (hole + 4095) & ~(off_t)4095;
            size_t bytes = pos - data;
            if (bytes > left) bytes = left;
            uint64_t offset = data - RAM_OFFSET;
            left -= bytes;
            // An unlinked template may have already left the page cache.
            // On slow storage, reading every compiler page can take much
            // longer than restoring on demand. Check before any faults.
            // Residency is a point-in-time hint, never a page pin.
            uint8_t resident[128*MIB / 4096];
            while (bytes) {
                size_t n = bytes <= 128*MIB ? bytes : 128*MIB - offset % (2*MIB);
                int probed = !mincore(m->ram + offset, n, resident);
                size_t pages = n/4096;
                if (!resident_only) {
                    // Parallel readers of distant ranges can defeat
                    // sequential file readahead. Submit cold ranges in
                    // order before the workers copy the live view.
                    if (probed) {
                        for (size_t j = 0; j < pages; j += 256) {
                            size_t end = pages-j < 256 ? pages : j+256;
                            size_t i = j;
                            while (i < end && (resident[i] & 1)) i++;
                            if (i < end)
                                madvise(m->ram + offset + i*4096, (end-i)*4096, MADV_WILLNEED);
                        }
                    }
                    int rc = prepare_run(m, offset, n, workers, writable, done);
                    if (rc) return rc;
                } else if (!probed) return -6;
                else for (size_t j = 0; j < pages;) {
                    if (!(resident[j] & 1)) {
                        done->skipped_kib += 4;
                        j++;
                        continue;
                    }
                    if (++runs > 65536) return 0;
                    size_t first = j++;
                    while (j < pages && (resident[j] & 1)) j++;
                    int rc = prepare_run(m, offset + first*4096, (j-first)*4096,
                                         workers, writable, done);
                    if (rc) return rc;
                }
                offset += n;
                bytes -= n;
            }
        }
    }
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

// Merely unmapping part of a THP may leave the entire 2 MiB folio
// charged to the host. A cold hint on an edge being discarded lets
// Linux split a partly retained folio. No guest data depends on it.
static size_t release_pages(struct machine *m, size_t first, size_t past, size_t *last) {
    if (past - first < 8) return 0;
    // Discarding anonymous replacements zeros the bytes instead of
    // reverting to the backing file. Account for that host write before
    // madvise, even if the kernel discards only part of the range.
    if (m->private_blocks) {
        for (size_t i = first; i < past;) {
            size_t block = i / 512;
            size_t end = (block + 1) * 512;
            if (end > past) end = past;
            if (m->private_blocks[block/64] & (1ull << (block % 64)))
                bb_flag_pages(m->dirty, i, end);
            i = end;
        }
    }
    uint8_t *base = m->ram + first*4096;
    size_t n = (past - first)*4096;
#ifdef MADV_COLD
    if (m->huge) {
        if (first%512 && first/512 != *last) {
            madvise(base, 4096, MADV_COLD);
            *last = first / 512;
        }
        if (past%512 && past/512 != *last) {
            madvise(base + n - 4096, 4096, MADV_COLD);
            *last = past / 512;
        }
    }
#else
    (void)last;
#endif
    return madvise(base, n, m->seed_ram ? MADV_REMOVE : MADV_DONTNEED) ? 0 : n;
}

// A conventional guest has no Bloodbox free-list ioctl. In addition to
// asynchronous Virtio reports, an operator may reclaim runs we can prove
// contain only zeroes. A discarded file-backed page could expose old disk
// contents, so scan only anonymous spans. Never execute a vCPU here.
int bb_trim_zeros(void) {
    struct machine *m = active;
    if (!m || !m->compat) return -1;
    if (m->mark) return -2;
    bb_end_series(m);
    uint8_t resident[4096];
    static const uint8_t zero[4096];
    size_t released = 0, last = SIZE_MAX;
    for (unsigned i = 0; i < m->regions; i++) {
        const struct ram_span *s = &m->region[i];
        if (m->base >= 0 && !s->sparse) continue;
        size_t end = (s->offset+s->size)/4096;
        size_t first = s->offset/4096;
        for (size_t j = first; j < end;) {
            size_t n = end-j > sizeof resident ? sizeof resident : end-j;
            if (mincore(m->ram + j*4096, n*4096, resident)) return -1;
            for (size_t k = 0; k < n; k++, j++) {
                if ((resident[k] & 1) && !memcmp(m->ram + j*4096, zero, 4096)) continue;
                released += release_pages(m, first, j, &last);
                first = j+1;
            }
        }
        released += release_pages(m, first, end, &last);
    }
    return (int)(released / 1024);
}

// Partial releases also invalidate stage-2 mappings of retained pages.
// On the next tool call, batch those faults on small, fresh guests.
// Do not pull discarded or swapped-out pages back in for this hint.
static void refresh_ram(struct machine *m) {
    m->refresh_ram = 0;
    if (!m->prefetch || !m->huge || m->size > 256*MIB || m->base >= 0) return;
    size_t pages = m->size / 4096;
    uint8_t map[256*MIB / 4096];
    if (mincore(m->ram, m->size, map)) return;
    size_t budget = 4096;
    for (size_t i = 0; i < pages && budget;) {
        while (i < pages && !(map[i] & 1)) i++;
        size_t first = i;
        while (i < pages && (map[i] & 1)) i++;
        // Full huge pages never lost their original translations.
        while (first < i && budget) {
            size_t past = (first | 511) + 1;
            if (past > i) past = i;
            if (past - first < 512) {
                size_t n = past - first;
                if (n > budget) n = budget;
                bb_prefetch(m, 0, first*4096, n*4096);
                budget -= n;
            }
            first = past;
        }
    }
}

// One bit per guest page frame, written by the guest's last free-page report.
const uint64_t *bb_free_map(const struct machine *m) {
    return (const void *)((const uint8_t *)m->box + BB_MAIL_SIZE - BB_REPORT_SIZE);
}

// The vCPU cannot allocate from the buddy lists while stopped at OUT.
// Only discard bounded ranges in this VM, never follow a guest pointer.
// Anonymous pages become zero and private snapshot pages revert to base.
// Neither case promises secure deletion. Linux clears user allocations.
static void discard_free(struct machine *m) {
    // The guest may free pages without writing them. Discarding such a
    // page would be an invisible host write relative to a live savepoint.
    if (m->mark || m->training) return;
    bb_end_series(m);
    // Drop host mappings of compressed input. The guest has its own page
    // cache, and the original files stay available on the next page fault.
    // DAX file pages back executable guest mappings directly. Keep those
    // translations hot. They are shared file pages reclaimable by Linux.
    if (!m->direct) madvise(m->disk, m->files.image.size, MADV_DONTNEED);
    if (m->project) madvise(m->project, m->files.project.size, MADV_DONTNEED);
    // A private template drive holds the only copy of the guest's changes.
    if (m->drive_count && m->drive[0].fd >= 0)
        madvise(m->drive[0].data, m->files.volume.size, MADV_DONTNEED);
    const uint64_t *bits = bb_free_map(m);
    const size_t pages = m->size / 4096;
    _Static_assert(((size_t)MAX_MIB + 1024) * MIB / 4096 <= 8 * BB_REPORT_SIZE, "bitmap too small");
    // On a fresh anonymous mapping, long runs of zeroes are also
    // discardable without changing a byte. Bound this extra scan to
    // the kernel's low-memory area irrespective of the VM's RAM size.
    // File-backed mappings must never reveal an older nonzero page here.
    static const uint8_t zero[4096];
    const size_t scan = m->base < 0 ? 24 * MIB / 4096 : 0;
    size_t start = 0, last = SIZE_MAX;
    for (size_t i = 0; i <= pages; i++) {
        size_t pfn = i < LOW_RAM / 4096 ? i : i + (BB_HIGH_RAM - LOW_RAM) / 4096;
        // The text cache may back even a zero page with different bytes.
        if (m->code_end && i == m->code_start / 4096) {
            release_pages(m, start, i, &last);
            start = m->code_end / 4096;
            i = start - 1;
            continue;
        }
        if (i < pages && (bits[pfn/64] & (1ull << (pfn%64)))) continue;
        if (i < scan && !memcmp(m->ram + i * 4096, zero, 4096)) continue;
        // Avoid excessive invalidations for tiny holes.
        release_pages(m, start, i, &last);
        start = i + 1;
    }
    m->refresh_ram = 1;
    m->torn = m->huge;
}

#ifdef MADV_POPULATE_WRITE
// Both users are limited to fresh anonymous RAM below the MMIO gap.
// Skip the first 24 MiB already populated at boot. Never populate a
// private checkpoint, a shared text mapping or any read-only image.
static void start_scan(struct machine *m, int program) {
    if (!boot_timer_ok || m->size > 1024 * MIB || m->base >= 0 || m->mark ||
        m->code_end || m->system || m->huge || !m->prefetch || m->rolling) return;
    uint8_t *map = mmap(NULL, m->size / 4096, PROT_READ | PROT_WRITE,
                        MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (map == MAP_FAILED) return;
    boot_scan.map = map;
    boot_scan.program = program;
    boot_scan.scans = boot_scan.windows = 0;
    memset(boot_scan.seen, 0, sizeof boot_scan.seen);
    memset(boot_scan.seen, 1, program ? 12 : 3);
    boot_tick = 1;
}

static void end_scan(struct machine *m) {
    if (!boot_scan.map && !heap_scan && !mending && !warm_clock) return;
    timer_settime(boot_timer, 0, &(struct itimerspec){0}, NULL);
    boot_tick = 0;
    heap_scan = mending = 0;
    warm_clock = 0;
    if (!boot_scan.map) return;
    munmap(boot_scan.map, m->size / 4096);
    boot_scan.map = NULL;
}

static void arm_sampler(uint32_t us) {
    struct itimerspec ts = {.it_value = {0, us*1000}};
    if (!timer_settime(boot_timer, 0, &ts, NULL)) heap_scan = 1;
}

// Released free pages leave holes in huge pages. Quick calls never notice,
// and an idle VM keeps the memory saved. A longer program would fill those
// holes with one slow nested fault per 4 KiB page. Rebuild the huge pages
// once it has run for a moment. This changes no guest byte. It costs several
// milliseconds on a nested host, so a short command should end before it.
// The first command of a copied VM faults in its own pages and is slow anyway.
#define MEND_AFTER_US 4500
#define MEND_FIRST_US 20000
#define MEND_BLOCKS 16
static void mend_ram(struct machine *m) {
#ifdef MADV_COLLAPSE
    const size_t block = 2 * MIB;
    uint8_t map[32 * MIB / 4096];
    unsigned budget = MEND_BLOCKS;
    m->torn = 0;
    for (size_t off = 0; off < m->size; off += sizeof map * 4096) {
        size_t n = m->size - off;
        if (n > sizeof map * 4096) n = sizeof map * 4096;
        if (mincore(m->ram + off, n, map)) return;
        for (size_t at = 0; at + block <= n; at += block) {
            unsigned present = 0;
            for (size_t i = 0; i < 512; i++) present += map[at / 4096 + i] & 1;
            if (!present || present == 512) continue;
            if (!budget-- || fired) return;
            uint8_t *p = m->ram + off + at;
            if (madvise(p, block, MADV_HUGEPAGE) || madvise(p, block, MADV_COLLAPSE)) continue;
            size_t gpa = off + at;
            bb_prefetch(m, 0, gpa < LOW_RAM ? gpa : gpa + BB_HIGH_RAM - LOW_RAM, block);
        }
    }
#else
    m->torn = 0;
#endif
}

// A restored guest pays one nested fault for each page of its old memory
// that it reads again. Map the saved pages in bulk instead, once a command
// has run for a moment. Spend no more time here than the guest has run, so
// a short command costs at most twice as much. This maps shared pages that
// are already in host memory. It never reads storage or makes a copy.
// Even a trivial first command needs about 12 ms on a nested host.
#define WARM_AFTER_US 15000
// The copy of a large checkpoint takes about 0.5 ms per MiB on one thread and
// half of that or less with all helpers. Let a command run for as long first,
// so that a shorter one never pays for the copy.
// Mapping a smaller checkpoint in bulk is about as fast and saves memory.
#define LATE_LIMIT (256 * MIB)
#define LATE_MINIMUM (96 * MIB)
static uint32_t late_copy(size_t bytes) {
    uint32_t us = bytes / MIB * (bb_all_helpers() ? 250 : 500);
    return us > WARM_AFTER_US ? us : WARM_AFTER_US;
}

static void arm_warm(uint64_t us) {
    struct itimerspec ts = {.it_value = {us / 1000000, us % 1000000 * 1000}};
    warm_clock = timer_settime(boot_timer, 0, &ts, NULL) ? 0 : microseconds();
}

static void warm_ram(struct machine *m) {
    uint64_t start = microseconds(), budget = start - warm_clock, spent = 0;
    warm_clock = 0;
    if (m->late_us) {
        m->late_us = 0;
        // Neither a vCPU nor the network thread may touch RAM meanwhile. A
        // vCPU may need the device lock to get to its holding point.
        int rc = m->count > 1 ? bb_hold_workers() : 0;
        if (!rc) {
            if (m->side) pthread_mutex_lock(&bb_device_lock);
            rc = bb_own_ram(m);
            if (m->side) pthread_mutex_unlock(&bb_device_lock);
            if (m->count > 1) bb_release_workers();
        }
        if (!rc) {
            m->warm = 0;
            m->readahead_us += microseconds() - start;
            return;
        }
    }
    for (unsigned i = 0; i < m->regions; i++) {
        const struct ram_span *s = &m->region[i];
        size_t past = s->offset + s->size;
        if (s->sparse || m->warmed >= past) continue;
        if (m->warmed < s->offset) m->warmed = s->offset;
        while (m->warmed < past) {
            // A regular look at the client also sets this flag.
            spent = microseconds() - start;
            if (fired || spent >= budget) {
                m->readahead_us += spent;
                arm_warm(spent);
                return;
            }
            uint8_t resident[512];
            size_t at = m->warmed, n = past - at < 2*MIB ? past - at : 2*MIB;
            m->warmed += n;
            if (mincore(m->ram + at, n, resident)) { m->warm = 0; return; }
            uint64_t gpa = at < LOW_RAM ? at : at + BB_HIGH_RAM - LOW_RAM;
            for (size_t j = 0; j < n / 4096;) {
                size_t first = j;
                while (j < n / 4096 && (resident[j] & 1)) j++;
                if (j > first) m->readahead_kib += bb_prefetch(m, 0, gpa + first*4096, (j-first)*4096) / 1024;
                else j++;
            }
        }
    }
    // The guest reuses its scattered free pages first. Give it zeroed ones
    // in bulk instead of one nested fault for each.
    while (m->blanks) {
        spent = microseconds() - start;
        if (fired || spent >= budget) {
            m->readahead_us += spent;
            arm_warm(spent);
            return;
        }
        struct ram_run *r = &m->blank[--m->blanks];
        if (madvise(m->ram + r->offset, r->size, MADV_POPULATE_WRITE)) continue;
        m->readahead_kib += bb_prefetch(m, 0, r->offset + (r->offset < LOW_RAM ? 0 : BB_HIGH_RAM - LOW_RAM),
                                   r->size) / 1024;
    }
    m->warm = 0;
    m->readahead_us += microseconds() - start;
}

static void sample_heap(struct machine *m) {
    size_t n = (m->size + 2*MIB-1)/(2*MIB);
    uint64_t start = microseconds();
    if (!m->activity) m->activity = calloc(n*2, sizeof *m->activity);
    size_t first = 0, limit = n;
    if (m->ahead > 1 && m->predicted < n && m->misses < 3) {
        first = m->predicted;
        limit = first+1;
    }
    if (!m->activity || bb_activity(m, m->activity+n, first, limit)) {
        m->ram_readahead = 0;
        return;
    }
    m->scans++;
    // Infer a bulk read or allocation from consecutive new mappings. Never
    // prepare a private copy of restored data without an explicit request.
    unsigned prepared = 0;
    for (size_t i = first; i < limit && !fired; ++i) {
        unsigned prior = m->activity[i], count = m->activity[i+n];
        m->activity[i] = count;
        if (count < prior+8 || count >= 496 || prepared >= 8) continue;
        size_t off = i*2*MIB;
        unsigned ahead = m->ahead && m->predicted == i ?
            (m->ahead >= 4 ? 8 : m->ahead * 2) : 1;
        if (ahead > 8-prepared) ahead = 8-prepared;
        size_t bytes = (size_t)ahead * 2*MIB;
        if (bytes > m->size-off) bytes = m->size-off;
        if (off < LOW_RAM && off+bytes > LOW_RAM) bytes = LOW_RAM-off;
        if (m->base < 0) {
            if (madvise(m->ram+off, bytes, MADV_POPULATE_WRITE)) continue;
        } else {
            uint8_t resident[4096];
            if (mincore(m->ram+off, bytes, resident)) continue;
            // Only bit zero of each mincore byte specifies residency.
            size_t pages = 0;
            while (pages < bytes / 4096 && (resident[pages] & 1)) pages++;
            bytes = pages * 4096;
            if (bytes < 1024*1024) continue;
        }
        uint64_t gpa = off < LOW_RAM ? off : off + BB_HIGH_RAM - LOW_RAM;
        m->readahead_kib += bb_prefetch(m, 0, gpa, bytes)/1024;
        unsigned covered = (bytes+2*MIB-1)/(2*MIB);
        m->predicted = i+covered;
        m->ahead = covered;
        prepared += covered;
        while (covered > 1) {
            m->activity[++i] = 512;
            --covered;
        }
    }
    uint64_t elapsed = microseconds()-start;
    m->readahead_us += elapsed;
    if (prepared) m->misses = 0;
    else if (m->misses < 64) m->misses++;
    unsigned delay = prepared ? 2500 : m->misses < 4 ? 4000 :
        m->misses < 8 ? 9000 : m->misses < 16 ? 16000 : 40000;
    // Back off after a costly scan of a large or fragmented address space.
    if (!fired && elapsed < 100000) {
        if (!prepared && delay < elapsed*3) delay = elapsed*3;
        arm_sampler(delay);
    }
}

// Only vCPU 0 runs this, between KVM_RUN calls. No memory operations in
// the handler. A one-shot timer avoids interrupting our own batch. Limit
// both extra CPU work and peak allocation, even on a very slow boot.
static void sample_boot(struct machine *m) {
    boot_tick = 0;
    if (mending) { mending = 0; mend_ram(m); return; }
    if (warm_clock) { warm_ram(m); return; }
    if (!boot_scan.map && heap_scan) { sample_heap(m); return; }
    if (!boot_scan.map) return;
    uint64_t start = microseconds();
    if (mincore(m->ram, m->size, boot_scan.map)) return;
    const size_t window = boot_scan.program ? 2 * MIB : 8 * MIB;
    const unsigned budget = boot_scan.program ? 64 : 28;
    for (size_t off = 0; off < m->size && !fired && boot_scan.windows < budget; off += window) {
        if (boot_scan.seen[off / window]) continue;
        size_t bytes = m->size - off < window ? m->size - off : window;
        size_t j = 0;
        while (j < bytes / 4096 && !(boot_scan.map[off / 4096 + j] & 1)) j++;
        if (j == bytes / 4096) continue;
        boot_scan.seen[off / window] = 1;
        boot_scan.windows++;
        if (!madvise(m->ram + off, bytes, MADV_POPULATE_WRITE)) {
            uint64_t prepared = bb_prefetch(m, 0, off, bytes);
            if (boot_scan.program) m->launch_hint_kib += prepared / 1024;
        }
    }
    if (boot_scan.program) m->launch_hint_us += microseconds() - start;
    else m->hint_us += microseconds() - start;
    if (++boot_scan.scans < 256 && boot_scan.windows < budget && !fired) {
        struct itimerspec ts = {.it_value = {0, boot_scan.program ? 6000000 : 12000000}};
        timer_settime(boot_timer, 0, &ts, NULL);
    }
}
#endif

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
    uint64_t now = microseconds();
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
#ifdef MADV_POPULATE_WRITE
        if (!id && boot_tick) sample_boot(m);
#endif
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
#ifdef MADV_POPULATE_WRITE
            // A short command need not allocate a bitmap or arm a timer.
            // Root read hints are 64 KiB windows and may repeat.
            if (!id && r->io.port == BB_ROOT_HINT && m->launch_hints && !--m->launch_hints)
                start_scan(m, 1);
#endif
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
    if (m->refresh_ram) refresh_ram(m);
    if (bb_clock_resume(m)) return -1;
    struct kvm_run *r = m->cpu[0].run;
    fired = r->immediate_exit = 0;
    if (m->compat && bb_mmio_resume(m)) return -1;
    running = r;
    uint64_t now = microseconds();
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
        discard_free(m);
        bb_sample_ram(m);
        return 0;
    }
    return rc;
}

#include "burst.h"

// Prepare translations for fresh RAM only. On the compact and Ubuntu
// x86-64 kernels, struct page occupies 64 bytes per 4 KiB frame. Its
// allocation near the top of RAM grows to 1 GiB on a 64 GiB guest. Let
// KVM batch those faults on fragmented hosts. A different layout is safe
// since these are hints. Never submit addresses in the 3-4 GiB MMIO gap.
static void boot_hints(struct machine *m) {
#ifdef MADV_POPULATE_WRITE
    if (m->huge || !m->prefetch) return;
    uint64_t start = microseconds();
    size_t top = m->size < LOW_RAM ? m->size : LOW_RAM;
    size_t end = m->size;
    size_t bytes = end < 512 * MIB ? 4 * MIB :
        ((end / 64 + 2 * MIB - 1) & ~(2ull * MIB - 1)) + 8 * MIB;
    size_t low = end - bytes;
    size_t high = low < LOW_RAM ? LOW_RAM : low;
    if (end > LOW_RAM) {
        // Linux reserves a 64 MiB DMA bounce buffer below the 4 GiB
        // boundary and more metadata at the top of large guests. If the
        // high bank is tiny the metadata can also occupy low memory.
        // These are translation hints, independent of kernel correctness.
        size_t tail = bytes + ((end/640 + 2*MIB-1) & ~(2ull*MIB-1));
        high = end - LOW_RAM > tail ? end - tail : LOW_RAM;
        low = LOW_RAM - 64 * MIB;
        if (high == LOW_RAM) low -= tail;
        size_t head = high - LOW_RAM < 16 * MIB ? high - LOW_RAM : 16 * MIB;
        if (head) bb_parallel_populate(m, LOW_RAM, head, 4);
    }
    if (low > top - 4 * MIB) low = top - 4 * MIB;
    bb_parallel_populate(m, 0, 24 * MIB, 4);
    bb_parallel_populate(m, low, top - low, 4);
    if (end > high) bb_parallel_populate(m, high, end - high, 4);
    m->hint_us = microseconds() - start;
    if (m->compat) start_scan(m, 0);
    else if (boot_timer_ok && m->size <= 1024 * MIB) m->first_program = 1;
#else
    (void)m;
#endif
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
#define EAGER_LIMIT LATE_MINIMUM
// Without huge pages the copy costs more, and new memory faults in slowly
// either way. It pays off for a guest that has only run a shell.
#define SCARCE_EAGER_LIMIT (20 * MIB)
// A saved boot of the same kernel, image and shape replaces a cold boot.
// It must end up as an ordinary fresh machine or not be used at all.
static int pristine;
// Increase the recipe when a boot state should contain something else. Launches
// then replace the states of earlier versions.
#define BOOT_RECIPE 1
void bb_pristine(int enabled) { pristine = enabled; }

static int eager_restore(struct machine *m, const char *profile) {
    size_t data;
    if (pristine) return bb_checkpoint_data(m->base, m->size, EAGER_LIMIT, NULL) != SIZE_MAX;
    if (m->base < 0 || m->system || m->drive_count || m->tracing || bb_planned()) return 0;
    const char *opt = getenv("BLOODBOX_RESTORE"), *prefetch = getenv("BLOODBOX_PREFETCH");
    if (opt && !strcmp(opt, "shared")) return 0;
    int forced = opt && !strcmp(opt, "copy");
    if (!forced && ((prefetch && !strcmp(prefetch, "0")) || bb_trained(m, m->side ? "" : profile))) return 0;
    unsigned long needed = 16 + m->size / (128 * MIB);
    int scarce = page_policy < 0 || (!page_policy && huge_frames < needed);
    size_t limit = scarce ? SCARCE_EAGER_LIMIT : EAGER_LIMIT;
    // Decide about a larger copy when a command turns out to take long.
    int late = !forced && !scarce && huge_frames >= needed + LATE_LIMIT / (2 * MIB);
    m->extents = calloc(m->size / (64 * 4096), sizeof *m->extents);
    data = bb_checkpoint_data(m->base, m->size, forced ? SIZE_MAX : late ? LATE_LIMIT : limit, m->extents);
    if (late && m->extents && data != SIZE_MAX && data > limit) {
        if (data >= LATE_MINIMUM) m->late_us = late_copy(data);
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
    uint64_t begin = microseconds();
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
    m->vm = m->base = m->origin = -1;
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
    m->base = bb_take_template();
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
        uint64_t mapped = microseconds();
        if (bb_copy_origin(m)) { rc = -4; goto fail; }
        m->setup_us = mapped - begin;
        m->hint_us = microseconds() - mapped;
        if (pristine) {
            close(m->origin);
            m->origin = -1;
        } else if (m->extents) {
            m->owned = 1;
            // Everything saved is mapped. Without huge pages, a long command
            // still gains from free pages in bulk.
            m->warmed = m->size;
            if (!m->huge && !bb_find_blanks(m))
                m->warm = m->blanks && m->prefetch && boot_timer_ok && !m->training && !m->tracing;
        }
    } else if (m->base >= 0) {
        if (bb_load(m)) { rc = -4; goto fail; }
        uint64_t loaded = microseconds();
        m->setup_us = loaded - begin;
        if (!m->tracing) bb_apply_hints(m, m->side ? "" : profile);
        else if (m->tracing == 2) bb_refine_trace(m);
        m->hint_us = microseconds() - loaded;
        m->warm = m->prefetch && boot_timer_ok && !m->system && !m->training && !m->tracing;
    } else {
        if (bb_boot(m, system ? m->system_cmd : cmdline)) { rc = -5; goto fail; }
        m->setup_us = microseconds() - begin;
        boot_hints(m);
        // Large guests, and hosts which cannot prepare translations, take
        // seconds to boot when the host is busy.
        uint32_t boot_ms = engine || m->compat || BB_WIDE(m) || count > 16 ||
            m->size > 1024 * MIB || !m->prefetch ? 30000 : 5000;
        int failed = !system && enter(m, boot_ms);
#ifdef MADV_POPULATE_WRITE
        end_scan(m);
#endif
        if (failed) { rc = -6; goto fail; }
    }
    if (cycle && bb_volume_adopt(m, active)) { rc = -8; goto fail; }
    if (bb_net_reset(m)) goto fail; // this machine replaces an earlier one
    m->reseed = 1;
    bb_stop();
    active = m;
    if (m->base < 0 && m->compat && !m->system && !m->huge && m->prefetch && m->size <= 1024 * MIB) {
        uint64_t start = microseconds();
        bb_trim_zeros();
        m->hint_us += microseconds() - start;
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
// shell command loads the shell and the interpreter of the image into the
// guest's page cache and makes the guest report its free pages, so no later
// VM repeats these steps. The programs have ended when the state is saved.
// This is only a cache: a stale file is replaced and a lost race is harmless.
// On -2 the VM has stopped. On -3 the programs need more memory than a launch
// can copy quickly. The lean form loads the shell alone.
#define BOOT_WARMUP \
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
    if (used > EAGER_LIMIT / 4096) return lean ? -1 : -3;
    const struct training none = {0};
    (void)unlink(path);
    m->recipe = BOOT_RECIPE;
    int rc = bb_save(m, path, &none, 0, "", 0);
    m->recipe = 0;
    return rc < 0 ? -1 : 0;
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
    trial->origin = -1;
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
        if (finish_io()) return bb_export(NULL, &opt);
        if (!length) find_free_pages();
        // The report ran the guest once more.
        return bb_export(finish_io() ? NULL : active, &opt);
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
    uint64_t end = microseconds() + (uint64_t)ms * 1000;
    m->port_io = &io;
    m->console_limit = m->hvc ? BB_UART_OUT : 8192;
    m->console_feed = 0;
    int rc = bb_port_resume(m);
    while (rc >= 0 && !io.done && bb_port_connected()) {
        uint64_t now = microseconds();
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
#ifdef MADV_POPULATE_WRITE
    // Match the compact guest's first free-page report. It releases
    // speculative pages before the result is returned to the caller.
    if (active->first_program && (op == EXEC || op == SPAWN || op == EXEC_MANY || cell)) {
        active->first_program = 0;
        active->launch_hints = 32;
    }
    if (!active->rolling && !active->mark &&
        (process || cell || job || op == EXEC || op == SPAWN || op == EXEC_MANY)) {
        if (active->warm) arm_warm(active->late_us ? active->late_us : WARM_AFTER_US);
        else if (active->ram_readahead && !active->huge && !active->code_end) arm_sampler(4000);
    }
    long mend_us = active->torn == 2 ? MEND_FIRST_US : MEND_AFTER_US;
    int first = active->torn == 2;
    if (first) active->torn = 1;
    if (active->torn && active->prefetch && boot_timer_ok && active->base < 0 &&
        active->size <= 4096ull * MIB && !active->code_end && !active->rolling && !active->mark &&
        !quick) {
        if (!first && active->halves) bb_fill_halves(active);
        mending = !timer_settime(boot_timer, 0, &(struct itimerspec){.it_value = {0, mend_us * 1000}}, NULL);
    }
#endif
    int rc = quick ? burst_call(active) :
             active->system ? agent_exchange(active, b, ms + 1000) : enter(active, ms + 1000);
#ifdef MADV_POPULATE_WRITE
    if (!quick) {
        active->launch_hints = 0;
        end_scan(active);
    }
#endif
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
