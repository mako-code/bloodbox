// Sample and prepare guest memory while a command or a boot is running.
#define _GNU_SOURCE
#include "machine.h"
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <time.h>
#include <unistd.h>

// On fragmented hosts kernel decompression and launching a large program
// can each cause tens of thousands of nested faults. Sample the regions
// actually touched. This timer is independent of the KVM_RUN deadline.
static timer_t boot_timer;
static int boot_timer_ok;
static _Thread_local volatile sig_atomic_t boot_tick;
static int filling;
static int mending;
static uint64_t warm_clock; // when the guest last resumed, 0 if not warming
static struct {
    uint8_t *map;
    uint8_t seen[512];
    unsigned scans, windows, program;
} boot_scan;

static uint64_t fault_count(void) {
    struct rusage use;
    return getrusage(RUSAGE_SELF, &use) ? 0 : (uint64_t)use.ru_minflt;
}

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
    if (!boot_scan.map && !filling && !mending && !warm_clock) return;
    timer_settime(boot_timer, 0, &(struct itimerspec){0}, NULL);
    boot_tick = 0;
    filling = mending = 0;
    warm_clock = 0;
    if (!boot_scan.map) return;
    munmap(boot_scan.map, m->size / 4096);
    boot_scan.map = NULL;
}

// Released free pages leave holes in huge pages. Quick calls never notice,
// and an idle VM keeps the memory saved. A longer program would fill those
// holes with one slow nested fault per 4 KiB page. Prepare them once it
// has run for a moment. The first command after a restore can take over
// 20 ms just to read a small file on a nested host. Give it time to finish.
#define MEND_AFTER_US 15000
#define MEND_FIRST_US 20000
#define MEND_RESTORE_US 26000
#define MEND_BLOCKS 16
// Fill partly used blocks before the repair if the guest needs new pages.
// Even reading a small file can take several ms on a nested host.
#define PARTIAL_AFTER_US 5000
#define PARTIAL_FAULTS 8
static uint64_t mend_faults;
static long mend_us; // what remains until the repair
static void arm_mend(long us, long more) {
    mend_us = more;
    mending = !timer_settime(boot_timer, 0, &(struct itimerspec){.it_value = {0, us * 1000}}, NULL);
}

static int copied_snapshot(const struct machine *m) {
    return m->origin >= 0 && !m->template_base;
}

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
            // A copied snapshot already has translations for its saved pages.
            // Replacing them can invalidate the entire guest's translations.
            if (copied_snapshot(m)) {
                if (madvise(p, block, MADV_POPULATE_WRITE)) continue;
            } else if (madvise(p, block, MADV_HUGEPAGE) || madvise(p, block, MADV_COLLAPSE)) continue;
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

// Without huge pages, each new 4 KiB page of the guest costs a fault, and a
// nested host needs up to 0.1 ms for one. Preparing pages in bulk takes a
// twentieth of that. Look at the fault count of this process while a command
// runs. If faults take much of the time, prepare the rest of the 2 MiB blocks
// that the guest is filling. Prepare the blocks after them as well if it fills
// memory in order, and more of them the longer this goes on.
#define FILL_CHECK_US 2000u
#define FILL_CALM_US 32000u
#define FILL_FAULT_US 500  // ignore a lower rate than one fault in this time
#define FILL_GROWTH 16     // new pages that make a block count as filling
#define FILL_BLOCKS 16u    // prepared at once at most
#define BLOCK_PAGES 512

static struct {
    uint32_t delay;
    uint64_t faults, since;
    size_t block[FILL_BLOCKS];
} fill;

static void arm_fill(uint64_t us) {
    struct itimerspec ts = {.it_value = {us / 1000000, us % 1000000 * 1000}};
    fill.delay = us < FILL_CALM_US ? (uint32_t)us : FILL_CALM_US;
    fill.faults = fault_count();
    fill.since = bb_microseconds();
    filling = !timer_settime(boot_timer, 0, &ts, NULL);
}

// Follow another job of the timer, or start with a new command.
static void begin_fill(struct machine *m) {
    m->ahead = 0;
    // A caller that inflated the balloon wants the memory back.
    if (m->ram_readahead && !m->code_end && !m->balloon.target) arm_fill(FILL_CHECK_US);
}

static size_t block_size(const struct machine *m, size_t index) {
    size_t rest = m->size - index * 2 * MIB;
    return rest < 2 * MIB ? rest : 2 * MIB;
}

// Saved memory has its own preparation. Never copy it here.
static int fresh_block(const struct machine *m, size_t index) {
    size_t first = index * 2 * MIB, past = first + block_size(m, index);
    if (m->base < 0) return 1;
    for (unsigned i = 0; i < m->regions; i++) {
        const struct ram_span *s = &m->region[i];
        if (s->sparse && first >= s->offset && past <= s->offset + s->size) return 1;
    }
    return 0;
}

static int populate_block(void *arg, size_t item) {
    const struct machine *m = arg;
    size_t index = fill.block[item];
    return madvise(m->ram + index * 2 * MIB, block_size(m, index), MADV_POPULATE_WRITE);
}

// Count the resident pages of each block.
static int count_blocks(const struct machine *m, uint16_t *counts) {
    uint8_t map[16 * BLOCK_PAGES];
    for (size_t off = 0; off < m->size; off += sizeof map * 4096) {
        size_t n = m->size - off < sizeof map * 4096 ? m->size - off : sizeof map * 4096;
        if (mincore(m->ram + off, n, map)) return -1;
        for (size_t at = 0; at < n / 4096; at += BLOCK_PAGES) {
            uint16_t present = 0;
            for (size_t i = at; i < at + BLOCK_PAGES && i < n / 4096; i++) present += map[i] & 1;
            *counts++ = present;
        }
    }
    return 0;
}

// Choose what the guest needs now, and then what it will probably need next.
// Return the number of blocks in fill.block.
static unsigned choose_blocks(const struct machine *m, const uint16_t *old, const uint16_t *now,
                              size_t blocks, unsigned limit) {
    unsigned chosen = 0;
    for (size_t i = 0; i < blocks && chosen < limit; i++)
        if (now[i] >= old[i] + FILL_GROWTH && now[i] < BLOCK_PAGES - FILL_GROWTH && fresh_block(m, i))
            fill.block[chosen++] = i;
    for (size_t step = 1, added = 1; added && chosen < limit; step++) {
        added = 0;
        for (size_t i = 1; i + step < blocks && chosen < limit; i++) {
            // A full block below this one shows that the guest works upwards.
            if (now[i] < old[i] + FILL_GROWTH || old[i - 1] < BLOCK_PAGES - FILL_GROWTH) continue;
            size_t empty = 1;
            while (empty <= step && now[i + empty] < FILL_GROWTH) empty++;
            if (empty <= step || !fresh_block(m, i + step)) continue;
            fill.block[chosen++] = i + step;
            added = 1;
        }
    }
    return chosen;
}

// Return the number of prepared blocks, or -1 if this can not work.
static int fill_blocks(struct machine *m) {
    size_t blocks = (m->size + 2 * MIB - 1) / (2 * MIB);
    int first = !m->activity;
    if (first && !(m->activity = calloc(blocks * 2, sizeof *m->activity))) return -1;
    uint16_t *old = m->activity, *now = old + blocks;
    if (count_blocks(m, now)) return -1;
    m->scans++;
    unsigned limit = m->ahead ? m->ahead : 2;
    // The first count only shows where the guest starts.
    unsigned chosen = first ? 0 : choose_blocks(m, old, now, blocks, limit);
    memcpy(old, now, blocks * sizeof *old);
    if (!chosen) return 0;
    if (bb_spread(chosen, populate_block, m)) return -1;
    for (unsigned i = 0; i < chosen; i++) {
        size_t off = fill.block[i] * 2 * MIB;
        old[fill.block[i]] = BLOCK_PAGES;
        m->readahead_kib += bb_prefetch(m, 0, off < LOW_RAM ? off : off + BB_HIGH_RAM - LOW_RAM,
                                        block_size(m, fill.block[i])) / 1024;
    }
    m->ahead = limit * 2 < FILL_BLOCKS ? limit * 2 : FILL_BLOCKS;
    return (int)chosen;
}

static void fill_ram(struct machine *m) {
    uint64_t start = bb_microseconds();
    uint32_t longer = fill.delay * 2 < FILL_CALM_US ? fill.delay * 2 : FILL_CALM_US;
    filling = 0;
    if (fault_count() - fill.faults < (start - fill.since) / FILL_FAULT_US) {
        m->ahead /= 2;
        arm_fill(longer);
        return;
    }
    if (bb_interrupted()) { arm_fill(FILL_CHECK_US); return; }
    int filled = fill_blocks(m);
    if (filled < 0) return;
    uint64_t spent = bb_microseconds() - start, wait = filled ? FILL_CHECK_US : longer;
    m->readahead_us += spent;
    // Let the guest run for at least as long as this took.
    arm_fill(wait > spent ? wait : spent);
}

// Only vCPU 0 runs this, between KVM_RUN calls. No memory operations in
// the handler. A one-shot timer avoids interrupting our own batch. Limit
// both extra CPU work and peak allocation, even on a very slow boot.
void bb_sampler_tick(struct machine *m) {
    boot_tick = 0;
    if (mending && mend_us) {
        if (fault_count() - mend_faults >= PARTIAL_FAULTS) bb_fill_halves(m);
        arm_mend(mend_us, 0);
        return;
    }
    if (mending) { mending = 0; mend_ram(m); begin_fill(m); return; }
    if (warm_clock) { warm_ram(m); if (!m->warm) begin_fill(m); return; }
    if (!boot_scan.map) { if (filling) fill_ram(m); return; }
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
        return;
    }
    if (!boot_scan.program) return;
    munmap(boot_scan.map, m->size / 4096);
    boot_scan.map = NULL;
    begin_fill(m);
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
    int undisturbed = !m->rolling && !m->mark;
    if (undisturbed && starts && m->warm) {
        arm_warm(m->late_us ? m->late_us : WARM_AFTER_US);
        return;
    }
    int first = m->torn == 2;
    if (first) m->torn = 1;
    if (m->torn && m->prefetch && boot_timer_ok && m->base < 0 &&
        m->size <= 4096ull * MIB && !m->code_end && undisturbed && !quick) {
        // Without a fault since then, the guest has not touched a new page.
        if (first) bb_note_growth(m);
        else if (fault_count() != mend_faults) bb_follow_growth(m);
        mend_faults = fault_count();
        if (first) arm_mend(copied_snapshot(m) ? MEND_RESTORE_US : MEND_FIRST_US, 0);
        else if (m->partial) arm_mend(PARTIAL_AFTER_US, MEND_AFTER_US - PARTIAL_AFTER_US);
        else arm_mend(MEND_AFTER_US, 0);
    }
    if (!mending && undisturbed && starts) begin_fill(m);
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
