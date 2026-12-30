// Sample and prepare guest memory while a command or a boot is running.
#define _GNU_SOURCE
#include "machine.h"
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

// On fragmented hosts kernel decompression and launching a large program
// can each cause tens of thousands of nested faults. Sample the regions
// actually touched. This timer is independent of the KVM_RUN deadline.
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

void bb_sampler_init(void) {
    if (bb_page_policy() > 0) return;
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

// Both users are limited to fresh anonymous RAM below the MMIO gap.
// Skip the first 24 MiB already populated at boot. Never populate a
// private checkpoint, a shared text mapping or any read-only image.
void bb_watch_launch(struct machine *m, int program) {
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

void bb_sampler_end(struct machine *m) {
    m->launch_hints = 0;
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
            if (!budget-- || bb_interrupted()) return;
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
uint32_t bb_late_copy(size_t bytes) {
    uint32_t us = bytes / MIB * (bb_all_helpers() ? 250 : 500);
    return us > WARM_AFTER_US ? us : WARM_AFTER_US;
}

static void arm_warm(uint64_t us) {
    struct itimerspec ts = {.it_value = {us / 1000000, us % 1000000 * 1000}};
    warm_clock = timer_settime(boot_timer, 0, &ts, NULL) ? 0 : bb_microseconds();
}

static void warm_ram(struct machine *m) {
    uint64_t start = bb_microseconds(), budget = start - warm_clock, spent = 0;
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
            m->readahead_us += bb_microseconds() - start;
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
            spent = bb_microseconds() - start;
            if (bb_interrupted() || spent >= budget) {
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
        spent = bb_microseconds() - start;
        if (bb_interrupted() || spent >= budget) {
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
    m->readahead_us += bb_microseconds() - start;
}

static void sample_heap(struct machine *m) {
    size_t n = (m->size + 2*MIB-1)/(2*MIB);
    uint64_t start = bb_microseconds();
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
    for (size_t i = first; i < limit && !bb_interrupted(); ++i) {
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
    uint64_t elapsed = bb_microseconds()-start;
    m->readahead_us += elapsed;
    if (prepared) m->misses = 0;
    else if (m->misses < 64) m->misses++;
    unsigned delay = prepared ? 2500 : m->misses < 4 ? 4000 :
        m->misses < 8 ? 9000 : m->misses < 16 ? 16000 : 40000;
    // Back off after a costly scan of a large or fragmented address space.
    if (!bb_interrupted() && elapsed < 100000) {
        if (!prepared && delay < elapsed*3) delay = elapsed*3;
        arm_sampler(delay);
    }
}

// Only vCPU 0 runs this, between KVM_RUN calls. No memory operations in
// the handler. A one-shot timer avoids interrupting our own batch. Limit
// both extra CPU work and peak allocation, even on a very slow boot.
void bb_sampler_tick(struct machine *m) {
    boot_tick = 0;
    if (mending) { mending = 0; mend_ram(m); return; }
    if (warm_clock) { warm_ram(m); return; }
    if (!boot_scan.map && heap_scan) { sample_heap(m); return; }
    if (!boot_scan.map) return;
    uint64_t start = bb_microseconds();
    if (mincore(m->ram, m->size, boot_scan.map)) return;
    const size_t window = boot_scan.program ? 2 * MIB : 8 * MIB;
    const unsigned budget = boot_scan.program ? 64 : 28;
    for (size_t off = 0; off < m->size && !bb_interrupted() && boot_scan.windows < budget; off += window) {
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
    if (boot_scan.program) m->launch_hint_us += bb_microseconds() - start;
    else m->hint_us += bb_microseconds() - start;
    if (++boot_scan.scans < 256 && boot_scan.windows < budget && !bb_interrupted()) {
        struct itimerspec ts = {.it_value = {0, boot_scan.program ? 6000000 : 12000000}};
        timer_settime(boot_timer, 0, &ts, NULL);
    }
}

// Arm the sampler for one call. A program is a command or an interpreter
// cell. A quick call, such as a small read, is too short for any repair.
#define LAUNCH_HINTS 32
void bb_sampler_begin(struct machine *m, int program, int starts, int quick) {
    // Match the compact guest's first free-page report. It releases
    // speculative pages before the result is returned to the caller.
    if (m->first_program && program) {
        m->first_program = 0;
        m->launch_hints = LAUNCH_HINTS;
    }
    if (!m->rolling && !m->mark && starts) {
        if (m->warm) arm_warm(m->late_us ? m->late_us : WARM_AFTER_US);
        else if (m->ram_readahead && !m->huge && !m->code_end) arm_sampler(4000);
    }
    int first = m->torn == 2;
    if (first) m->torn = 1;
    if (m->torn && m->prefetch && boot_timer_ok && m->base < 0 &&
        m->size <= 4096ull * MIB && !m->code_end && !m->rolling && !m->mark && !quick) {
        if (!first && m->halves) bb_fill_halves(m);
        long us = first ? MEND_FIRST_US : MEND_AFTER_US;
        mending = !timer_settime(boot_timer, 0, &(struct itimerspec){.it_value = {0, us * 1000}}, NULL);
    }
}

int bb_sampler_ready(void) { return boot_timer_ok; }
int bb_sampler_due(void) { return boot_tick; }

// Prepare translations for fresh RAM only. On the compact and Ubuntu
// x86-64 kernels, struct page occupies 64 bytes per 4 KiB frame. Its
// allocation near the top of RAM grows to 1 GiB on a 64 GiB guest. Let
// KVM batch those faults on fragmented hosts. A different layout is safe
// since these are hints. Never submit addresses in the 3-4 GiB MMIO gap.
void bb_boot_hints(struct machine *m) {
    if (m->huge || !m->prefetch) return;
    uint64_t start = bb_microseconds();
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
    m->hint_us = bb_microseconds() - start;
    if (m->compat) bb_watch_launch(m, 0);
    else if (boot_timer_ok && m->size <= 1024 * MIB) m->first_program = 1;
}
