// A checkpoint may carry an optional access pattern for its first command.
// Page indices are offsets into RAM or the immutable root, never host VAs.
// Hints cannot alter a byte of VM state or relax ordinary dirty tracking.
#define _GNU_SOURCE
#include "machine.h"
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <unistd.h>

#define MAX_HINTS ((RAM_OFFSET - HINT_OFFSET) / sizeof(uint32_t) - 1)
#define MAX_WRITE_HINTS 2048u
#define WRITE_HINT (1u << 31)
#define DIRECT_HINT (1u << 30)
#define DIRECT_SHIFT 22
#define DIRECT_MASK ((1u << DIRECT_SHIFT) - 1)
#define DIRECT_RUNS 1024u
#define DIRECT_PAGES 16384u
_Static_assert((1ull << DIRECT_SHIFT) * 4096 == BB_MAX_DISK, "direct offset bits");
#define OBSERVED (1u << 31)       // in the count field only
#define READ_BUDGET 3584u
#define WRITE_BUDGET 384u
struct pattern {
    uint32_t count;
    uint32_t page[MAX_HINTS];
};
_Static_assert(sizeof(struct pattern) + HINT_OFFSET == RAM_OFFSET, "hint capacity");

// An advisory fingerprint only. A collision simply leaves a page on
// demand. No part of snapshot correctness or dirty tracking uses this.
// Only the index of a candidate page can reach the checkpoint metadata.
static uint8_t sample_page(const uint8_t *page) {
    typedef uint64_t pair __attribute__((vector_size(16), may_alias));
    const pair *words = (const void *)page;
    pair sum = {0};
    for (unsigned i = 0; i < 256; i += 4)
        sum += (words[i] + words[i+1]) + (words[i+2] + words[i+3]);
    uint64_t n = sum[0] + sum[1];
    n ^= n >> 32;
    n ^= n >> 16;
    n ^= n >> 8;
    return 1 + (uint8_t)n % 254;
}

static int observe(const struct machine *m) {
    const char *enabled = getenv("BLOODBOX_OBSERVE");
    return m->prefetch && !m->training && m->size <= 256 * MIB &&
           !m->compat && m->count == 1 && (!enabled || *enabled != '0');
}

// Take a single sample after Linux reports its free pages. Read at most
// 16 MiB of resident memory and retain at most 64 KiB of private scratch.
// Nothing runs in the guest on behalf of this optimization.
void bb_sample_ram(struct machine *m) {
    if (m->base >= 0 || m->sample || m->mark || !observe(m)) return;
    size_t pages = m->size / 4096;
    uint8_t *map = malloc(pages);
    if (!map || mincore(m->ram, m->size, map)) { free(map); return; }
    unsigned budget = 4096;
    for (size_t i = 0; i < pages; i++) {
        if (!(map[i] & 1)) { map[i] = 0; continue; }
        if (!budget) { map[i] = 255; continue; }
        map[i] = sample_page(m->ram + i * 4096);
        budget--;
    }
    m->sample = map;
}

// Reuse the normal KVM dirty-page union for descendants. A fresh VM has
// no dirty log, so compare against the earlier sample. Prefer changes to
// already present pages over new allocations. Cap private preparation at
// 1.5 MiB even after a guest writes its entire RAM.
int bb_observe_changes(struct machine *m, int fd) {
    if (!observe(m) || (m->base < 0 && !m->sample)) return 0;
    size_t pages = m->size / 4096;
    uint8_t *map = malloc(pages);
    if (!map || bb_present(m, map, pages)) { free(map); return 0; }
    unsigned writes = 0, reads = 0;
    for (size_t i = 0; i < pages && writes < WRITE_BUDGET; i++) {
        if (!map[i]) continue;
        if (m->base >= 0 ? (int)((m->dirty[i/64] >> (i%64)) & 1) :
            m->sample[i] && m->sample[i] != 255 && sample_page(m->ram + i*4096) != m->sample[i]) {
            writes++;
            map[i] = 2;
        }
    }
    struct pattern plan = {0};
    for (uint32_t i = 0; i < pages; i++) {
        if (!map[i]) continue;
        if (map[i] == 1 && m->sample && !m->sample[i] && writes < WRITE_BUDGET) {
            writes++;
            map[i] = 2;
        }
        if (map[i] == 1 && ++reads > READ_BUDGET) continue;
        plan.page[plan.count++] = i | (map[i] == 2 ? WRITE_HINT : 0);
    }
    free(map);
    if (!plan.count) return 0;
    size_t bytes = (1 + plan.count) * sizeof(uint32_t);
    plan.count |= OBSERVED;
    return pwrite(fd, &plan, bytes, HINT_OFFSET) == (ssize_t)bytes ? 0 : -1;
}

// On a file-backed page fault Linux can install neighbouring PTEs, making
// untouched pages appear hot. Limit fault-around to single pages by alternating
// read-ahead policy. Only the disposable training VM ever sees these VMAs.
// Back off on fragmented files, older filesystems or a tight map count limit.
void bb_refine_trace(struct machine *m) {
    if ((!m->training && !m->tracing) || m->base < 0) return;
    const off_t limit = RAM_OFFSET + m->size;
    off_t pos = RAM_OFFSET;
    unsigned budget = 8192;
    for (unsigned i = 0; i < 2048 && pos < limit && budget; i++) {
        off_t first = lseek(m->base, pos, SEEK_DATA);
        if (first < pos || first >= limit) break;
        off_t past = lseek(m->base, first, SEEK_HOLE);
        if (past <= first) break;
        if (past > limit) past = limit;
        for (off_t p = first; p + 4096 <= past && budget; p += 8192) {
            if (madvise(m->ram + (p - RAM_OFFSET), 4096, MADV_RANDOM)) return;
            budget--;
        }
        pos = past;
    }
}

// An EROFS mapping may be live in the guest page tables at the snapshot.
// In that case the guest has no reason to repeat its read-ahead hints on
// restore. Trace the disposable VM's own mapping and pack contiguous runs
// into the end of the same bounded plan. Each word stores a 22-bit offset
// in pages and an 8-bit length minus one. The image is always read-only.
static unsigned direct_runs(const struct machine *trial, uint32_t *runs) {
    if (!trial->direct) return 0;
    size_t pages = trial->files.image.size / 4096;
    uint64_t *present = malloc(pages / 8);
    if (!present || bb_direct_pages(trial, present)) {
        free(present);
        return 0;
    }
    unsigned nr = 0, budget = DIRECT_PAGES;
    for (uint32_t i = 0; i < pages && nr < DIRECT_RUNS && budget;) {
        uint64_t word = present[i >> 6] & (~0ull << (i & 63));
        if (!word) { i = (i | 63) + 1; continue; }
        i = (i & ~63u) + __builtin_ctzll(word);
        uint32_t first = i;
        do {
            i++;
            budget--;
        } while (i < pages && budget && i - first < 256 &&
                 (present[i >> 6] & (1ull << (i & 63))));
        runs[nr++] = DIRECT_HINT | first | ((i - first - 1) << DIRECT_SHIFT);
    }
    free(present);
    return nr;
}

int bb_record_hints(struct machine *trial, int fd) {
    const size_t pages = trial->size / 4096;
    if (bb_collect_dirty(trial)) return -1;
    unsigned char *resident = malloc(pages);
    if (!resident) return -1;
    if (bb_present(trial, resident, pages)) {
        free(resident);
        return -1;
    }
    // Reserve room for writes first. Even a very large compilation is
    // limited to 8 MiB of private copies and <32 MiB of RAM hints.
    unsigned writes = 0;
    for (size_t i = 0; i < pages / 64 && writes < MAX_WRITE_HINTS; i++)
        writes += __builtin_popcountll(trial->dirty[i]);
    if (writes > MAX_WRITE_HINTS) writes = MAX_WRITE_HINTS;
    uint32_t runs[DIRECT_RUNS];
    unsigned nr = direct_runs(trial, runs);
    unsigned reads = MAX_HINTS - writes - nr;
    struct pattern plan = {0};
    for (uint32_t i = 0; i < pages && (reads || writes); i++) {
        if (trial->dirty[i / 64] & (1ull << (i % 64))) {
            if (!writes) continue;
            plan.page[plan.count++] = i | WRITE_HINT;
            writes--;
        } else if (reads && resident[i]) {
            plan.page[plan.count++] = i;
            reads--;
        }
    }
    free(resident);
    memcpy(plan.page + plan.count, runs, nr * sizeof(*runs));
    plan.count += nr;
    size_t bytes = (1 + plan.count) * sizeof(uint32_t);
    return pwrite(fd, &plan, bytes, HINT_OFFSET) == (ssize_t)bytes ? 0 : -1;
}

static int read_pattern(size_t size, int fd, off_t start, struct pattern *plan, int observed) {
    if (pread(fd, &plan->count, 4, start) != 4 || !!(plan->count & OBSERVED) != observed) return -1;
    plan->count &= ~OBSERVED;
    if (!plan->count || plan->count > (observed ? READ_BUDGET + WRITE_BUDGET : MAX_HINTS)) return -1;
    size_t bytes = plan->count * sizeof(uint32_t);
    if (pread(fd, plan->page, bytes, start + 4) != (ssize_t)bytes) return -1;
    unsigned writes = 0, runs = 0, pages = 0, past = 0;
    for (unsigned i = 0; i < plan->count; i++) {
        uint32_t entry = plan->page[i];
        if (entry & DIRECT_HINT) {
            uint32_t first = entry & DIRECT_MASK;
            uint32_t n = ((entry >> DIRECT_SHIFT) & 255) + 1;
            if (observed || (entry & WRITE_HINT) || first < past ||
                first + n > BB_MAX_DISK / 4096 || ++runs > DIRECT_RUNS ||
                (pages += n) > DIRECT_PAGES) return -1;
            past = first + n;
            continue;
        }
        if (runs) return -1;
        uint32_t page = plan->page[i] & ~WRITE_HINT;
        if (page >= size / 4096 || (i && page <= (plan->page[i-1] & ~WRITE_HINT))) return -1;
        if ((plan->page[i] & WRITE_HINT) && ++writes > (observed ? WRITE_BUDGET : MAX_WRITE_HINTS))
            return -1;
    }
    return 0;
}

// A durable checkpoint series can reuse one explicitly trained page list.
// Only a validated RAM ancestor from this very VM is eligible. No warmup
// command or guest data is recorded here, and a workload change can at
// worst cause needless prefetches. Keep automatic observations separate.
int bb_inherit_hints(struct machine *m, int source, int destination) {
    const char *enabled = getenv("BLOODBOX_OBSERVE");
    struct pattern plan;
    if (!m->prefetch || m->side || m->system || (enabled && *enabled == '0') ||
        read_pattern(m->size, source, HINT_OFFSET, &plan, 0)) return 0;
    size_t bytes = (1 + plan.count) * sizeof(uint32_t);
    return pwrite(destination, &plan, bytes, HINT_OFFSET) == (ssize_t)bytes ? 1 : -1;
}

// A callback runs on an ordinary disposable branch. Keep its page list
// in a separate sealed memory file, bound to this exact sealed template.
// Do not modify the source or import any page bytes from the exercise.
struct plan_header {
    struct bb_file_id source;
    uint64_t ram;
};
static struct pattern external;
static size_t external_ram;

static unsigned ram_entries(const struct pattern *plan) {
    unsigned nr = plan->count;
    while (nr && (plan->page[nr - 1] & DIRECT_HINT)) nr--;
    return nr;
}

int bb_write_plan(struct machine *m, int fd) {
    struct stat s;
    if (!m || !m->tracing || m->base < 0 || fstat(m->base, &s)) return -1;
    struct plan_header header = {bb_id(&s),m->size};
    struct pattern plan;
    if (pwrite(fd, &header, sizeof header, 0) != sizeof header ||
        bb_record_hints(m, fd) || read_pattern(m->size, fd, HINT_OFFSET, &plan, 0) ||
        bb_seal(fd)) return -1;
    return (int)ram_entries(&plan);
}

int bb_import_plan(int fd, int seed) {
    struct stat file, base;
    struct plan_header header;
    if (seed < 0 || fd == seed || fstat(seed, &base) || fstat(fd, &file) ||
        !S_ISREG(file.st_mode) || file.st_nlink || file.st_uid != geteuid() ||
        (file.st_mode & 0077) || file.st_size > RAM_OFFSET ||
        pread(fd, &header, sizeof header, 0) != sizeof header ||
        header.ram < 32*MIB || header.ram > (uint64_t)MAX_MIB*MIB || header.ram % MIB)
        return -1;
    struct bb_file_id source = bb_id(&base);
    if (memcmp(&header.source, &source, sizeof source) ||
        read_pattern(header.ram, fd, HINT_OFFSET, &external, 0) ||
        file.st_size != (off_t)(HINT_OFFSET + (1 + external.count)*4)) return -1;
    external_ram = header.ram;
    return 0;
}

// A reusable profile contains file identities and bounded page numbers.
// The disposable training VM has no name and never becomes a restore source.
struct profile_id {
    char magic[8];
    uint64_t ram, cpus;
    struct bb_artifacts files;
};

static struct profile_id identity(const struct machine *m) {
    return (struct profile_id){"BBHINT1", m->size, m->count, m->files};
}

int bb_build_profile(struct machine *m, const char *path, const struct training *opt) {
    int trial = open("state", O_TMPFILE | O_RDWR | O_CLOEXEC, 0600);
    if (trial < 0) {
        char unique[] = "state/.trial-XXXXXX";
        trial = mkstemp(unique);
        if (trial < 0) return -1;
        if (unlink(unique)) { close(trial); return -1; }
    }
    int rc = bb_save_template(m, trial, opt, 0);
    struct pattern plan;
    if (!rc) rc = read_pattern(m->size, trial, HINT_OFFSET, &plan, 0);
    close(trial);
    if (rc) return rc;
    struct profile_id id = identity(m);
    size_t bytes = (1 + plan.count) * sizeof(uint32_t);
    char tmp[] = "state/.profile-XXXXXX";
    int fd = mkstemp(tmp);
    if (fd < 0) return -1;
    int ok = write(fd, &id, sizeof id) == sizeof id &&
        write(fd, &plan, bytes) == (ssize_t)bytes && !fdatasync(fd);
    // glibc can translate flags=0 to renameat. Keep the existing narrow
    // renameat2-only seccomp policy for all atomic publications.
    if (close(fd) || !ok || syscall(SYS_renameat2, AT_FDCWD, tmp, AT_FDCWD, path, 0)) {
        unlink(tmp);
        return -1;
    }
    return (int)ram_entries(&plan);
}

static int read_profile(struct machine *m, const char *path, struct pattern *plan) {
    if (!*path || m->engine || m->project || m->drive_count) return -1;
    int fd = bb_open_file(path);
    if (fd < 0) return -1;
    struct stat s;
    struct profile_id id, expected = identity(m);
    int ok = !fstat(fd, &s) && S_ISREG(s.st_mode) && s.st_uid == geteuid() &&
        !(s.st_mode & 0077) && pread(fd, &id, sizeof id, 0) == sizeof id &&
        !memcmp(&id, &expected, sizeof id) && !read_pattern(m->size, fd, sizeof id, plan, 0) &&
        s.st_size == (off_t)(sizeof id + (1 + plan->count) * sizeof(uint32_t));
    close(fd);
    return ok ? 0 : -1;
}

// Filesystem reflinks share storage but the destination starts with its
// own empty page cache. Avoid a chain of blocking 4 KiB reads while
// populating CoW pages. Work only on this VM's named, file-backed RAM.
// Neither memory templates nor warm ranges need speculative I/O.
struct cache_budget { unsigned calls; size_t bytes; };

static void advise_range(struct machine *m, struct cache_budget *b, size_t start, size_t past) {
    size_t pos = start;
    while (pos < past && b->bytes && b->calls) {
        b->calls--;
        off_t data = lseek(m->base, RAM_OFFSET + pos, SEEK_DATA);
        if (data < (off_t)(RAM_OFFSET + pos) || data >= (off_t)(RAM_OFFSET + past)) return;
        off_t hole = lseek(m->base, data, SEEK_HOLE);
        if (hole <= data) return;
        size_t end = (size_t)hole - RAM_OFFSET;
        if (end > past) end = past;
        pos = ((size_t)data - RAM_OFFSET) & ~(size_t)4095;
        while (pos < end && b->bytes && b->calls) {
            size_t bytes = end - pos > MIB ? MIB : end - pos;
            if (bytes > b->bytes) bytes = b->bytes;
            uint8_t resident[MIB / 4096];
            uint8_t *p = m->ram + pos;
            b->calls--;
            if (mincore(p, bytes, resident)) return;
            for (size_t i = 0; i < (bytes + 4095)/4096; i++) {
                if (resident[i] & 1) continue;
                madvise(p, bytes, MADV_WILLNEED);
                break;
            }
            b->bytes -= bytes;
            pos += bytes;
        }
    }
}

static void prepare_cache(struct machine *m, const struct pattern *trained) {
    struct stat s;
    if (fstat(m->base, &s) || !s.st_nlink || m->system) return;
    struct cache_budget b = {512, 32 * MIB};
    if (trained) {
        // Group likely faults by 256 KiB neighborhoods. Nearby hot pages
        // share a single request. The source indices are validated and
        // strictly increasing. This makes no assumption about KASLR.
        size_t last = 0;
        for (size_t i = 0; i < trained->count && b.calls && b.bytes; i++) {
            size_t page = trained->page[i] & ~WRITE_HINT;
            size_t start = (page & ~(size_t)63) * 4096;
            if (start < last) continue;
            last = start + 64 * 4096;
            advise_range(m, &b, start, last);
        }
    } else if (!m->compat) {
        // In the compact layout, the kernel and initrd are at opposite
        // ends of low memory. Never pre-read the large anonymous middle.
        size_t low = m->size < 1024*MIB ? m->size : 1024*MIB;
        advise_range(m, &b, 0, 24 * MIB);
        advise_range(m, &b, low - 8 * MIB, low);
    }
}

int bb_planned(void) { return external_ram != 0; }

int bb_trained(struct machine *m, const char *profile) {
    struct pattern plan;
    return !read_pattern(m->size, m->base, HINT_OFFSET, &plan, 0) || !read_profile(m, profile, &plan);
}

void bb_apply_hints(struct machine *m, const char *profile) {
    int attached = external_ram == m->size;
    external_ram = 0; // the controller may later restore a different snapshot
    if (!m->prefetch || (m->system && !attached)) return;
    struct pattern plan;
    if (attached) {
        plan = external;
    } else if (read_pattern(m->size, m->base, HINT_OFFSET, &plan, 0)) {
        if (!read_profile(m, profile, &plan)) {
            m->tuned = 1;
        } else if (observe(m) && !read_pattern(m->size, m->base, HINT_OFFSET, &plan, 1)) {
            m->observed = plan.count;
        } else {
            prepare_cache(m, NULL);
            // Only our compact ELF has its text at a fixed 2 MiB.
            if (!m->compat) bb_prefetch(m, 0, 2 * MIB, 7 * MIB);
            return;
        }
    }
    unsigned total = plan.count;
    plan.count = ram_entries(&plan);
    if (m->direct) {
        for (unsigned i = plan.count; i < total; i++) {
            uint32_t first = plan.page[i] & DIRECT_MASK;
            uint32_t n = ((plan.page[i] >> DIRECT_SHIFT) & 255) + 1;
            if (first + n > m->files.image.size / 4096) break;
            bb_prefetch(m, 0, BB_DISK(BB_WIDE(m)) + (uint64_t)first * 4096, n * 4096);
            m->direct_hint_kib += n * 4;
        }
    }
    if (!m->observed) m->hinted = plan.count;
    prepare_cache(m, m->observed ? NULL : &plan);
#ifdef MADV_POPULATE_WRITE
    // Copy only likely writers before installing the stage-2 mappings.
    // Remaining pages retain normal file-backed CoW sharing.
    for (unsigned i = 0; i < plan.count;) {
        if (!(plan.page[i] & WRITE_HINT)) { i++; continue; }
        unsigned j = i + 1;
        while (j < plan.count && plan.page[j] == plan.page[j-1] + 1) j++;
        size_t offset = (size_t)(plan.page[i] & ~WRITE_HINT) * 4096;
        madvise(m->ram + offset, (j - i) * 4096, MADV_POPULATE_WRITE);
        i = j;
    }
#endif
    // Coalesce contiguous pages, splitting at the x86 MMIO gap.
    for (unsigned i = 0; i < plan.count;) {
        unsigned j = i + 1;
        uint64_t page = plan.page[i] & ~WRITE_HINT;
        while (j < plan.count && (plan.page[j] & ~WRITE_HINT) == page + j - i &&
               page + j - i != LOW_RAM / 4096) j++;
        uint64_t gpa = page * 4096;
        if (gpa >= LOW_RAM) gpa += BB_HIGH_RAM - LOW_RAM;
        bb_prefetch(m, 0, gpa, (j - i) * 4096);
        i = j;
    }
}
