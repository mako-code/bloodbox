#define _GNU_SOURCE
#include "machine.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <string.h>
#include <stdlib.h>
#include <linux/landlock.h>
#include <linux/fs.h>
#include <seccomp.h>
#include <signal.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <unistd.h>

// Defaults for `build/bloodbox-asan` and `build/bloodbox-ubsan`. The SDKs start the controller
// without an environment. The leak check needs ptrace, which seccomp denies.
#if defined(__has_feature)
#if __has_feature(address_sanitizer)
const char *__asan_default_options(void);
const char *__asan_default_options(void) { return "detect_leaks=0"; }
#endif
#if __has_feature(undefined_behavior_sanitizer)
const char *__ubsan_default_options(void);
const char *__ubsan_default_options(void) { return "halt_on_error=1:print_stacktrace=1"; }
#endif
#endif

static int pagemap = -1;

int bb_can_scan(void) {
    return pagemap >= 0;
}

// Count present host PTEs in 2 MiB windows. A cached page that has not
// been mapped into the controller does not count as a guest access.
int bb_activity(const struct machine *m, uint16_t *counts, size_t start, size_t end) {
#ifdef PAGEMAP_SCAN
    uintptr_t base = (uintptr_t)m->ram;
    size_t off = start*2*MIB, limit = end*2*MIB;
    if (limit > m->size) limit = m->size;
    if (off >= limit) return -1;
    struct page_region spans[128];
    struct pm_scan_arg scan = {
        .size = sizeof scan, .start = base + off, .end = base + limit,
        .vec = (uintptr_t)spans, .vec_len = 128,
        .category_mask = PAGE_IS_PRESENT, .return_mask = PAGE_IS_PRESENT
    };
    memset(counts+start, 0, (end-start)*sizeof *counts);
    for (unsigned tries = 0; scan.start < scan.end && tries < 64; tries++) {
        int n = ioctl(pagemap, PAGEMAP_SCAN, &scan);
        if (n < 0 || n > 128 || scan.walk_end <= scan.start || scan.walk_end > scan.end) return -1;
        for (int i = 0; i < n; i++) {
            if (spans[i].start < base+off || spans[i].end <= spans[i].start ||
                spans[i].end > scan.end) return -1;
            size_t first = (spans[i].start-base)/4096;
            size_t past = (spans[i].end-base)/4096;
            while (first < past) {
                size_t stop = (first/512 + 1)*512;
                if (stop > past) stop = past;
                counts[first/512] += stop-first;
                first = stop;
            }
        }
        scan.start = scan.walk_end;
    }
    return scan.start == scan.end ? 0 : -1;
#else
    (void)m;
    (void)counts;
    (void)start;
    (void)end;
    return -1;
#endif
}

void bb_flag_pages(uint64_t *bits, size_t first, size_t past) {
    while (first < past && first % 64) {
        bits[first/64] |= 1ull << (first % 64);
        first++;
    }
    if (past - first >= 64) {
        size_t count = (past - first) / 64;
        memset(bits + first/64, 0xff, count * 8);
        first += count * 64;
    }
    while (first < past) {
        bits[first/64] |= 1ull << (first % 64);
        first++;
    }
}

// A byte map describes a full save or training trace. A bitset describes
// one sparse slot. Include swapped-out pages in both, even if not resident.
// A private disk supplies a newly zeroed bitmap and a directory with one
// bit for each nonempty 64-page word. Clear only recycled maps.
static int present(uint64_t base, size_t size, uint64_t *bits, uint8_t *map, uint64_t *index) {
    if (pagemap < 0) return -1;
    if (!index) {
        if (bits) memset(bits, 0, size / (8 * 4096));
        else memset(map, 0, size / 4096);
    }
#ifdef PAGEMAP_SCAN
    struct page_region spans[128];
    struct pm_scan_arg scan = {
        .size = sizeof scan, .start = base, .end = base + size,
        .vec = (uintptr_t)spans, .vec_len = 128,
        .category_anyof_mask = PAGE_IS_SWAPPED | PAGE_IS_PRESENT,
        .return_mask = PAGE_IS_SWAPPED | PAGE_IS_PRESENT | (index ? PAGE_IS_FILE : 0)
    };
    while (scan.start < scan.end) {
        int n = ioctl(pagemap, PAGEMAP_SCAN, &scan);
        if (n < 0 || n > 128 || scan.walk_end <= scan.start || scan.walk_end > scan.end)
            break;
        for (int i = 0; i < n; i++) {
            if (spans[i].start < base || spans[i].end <= spans[i].start ||
                spans[i].end > scan.end) return -1;
            size_t first = (spans[i].start - base)/4096;
            size_t past = (spans[i].end - base)/4096;
            if (index && (spans[i].categories & PAGE_IS_FILE) &&
                !(spans[i].categories & PAGE_IS_SWAPPED)) continue;
            if (index) bb_flag_pages(index, first / 64, (past + 63) / 64);
            if (bits) bb_flag_pages(bits, first, past);
            else memset(map + first, 1, past - first);
        }
        scan.start = scan.walk_end;
    }
    if (scan.start == scan.end) return 0;
#endif
    // Older kernels only expose ordinary pagemap reads.
    uint64_t block[1024];
    size_t pages = size / 4096;
    for (size_t i = 0; i < pages; i += 1024) {
        size_t n = pages - i < 1024 ? pages - i : 1024;
        size_t bytes = n * sizeof block[0];
        if (pread(pagemap, block, bytes, (base/4096 + i) * 8) != (ssize_t)bytes) return -1;
        for (size_t j = 0; j < n; j++) {
            if (!(block[j] >> 62)) continue;
            if (index && (block[j] & (1ull << 61)) && !(block[j] & (1ull << 62))) continue;
            if (index) index[(i+j)/4096] |= 1ull << ((i+j)/64 % 64);
            if (bits) bits[(i+j)/64] |= 1ull << ((i+j)%64);
            else map[i+j] = 1;
        }
    }
    return 0;
}

int bb_direct_pages(const struct machine *m, uint64_t *bits) {
    if (!m->direct || !m->disk || m->files.image.size % (2 * MIB)) return -1;
    return present((uintptr_t)m->disk, m->files.image.size, bits, NULL, NULL);
}

int bb_present(const struct machine *m, uint8_t *map, size_t pages) {
    if (pages != m->size / 4096) return -1;
    int rc = present((uintptr_t)m->ram, m->size, NULL, map, NULL);
    // A nonresident file-backed text page can still be nonzero.
    // Full snapshots and marks must be entirely independent of this cache.
    if (!rc && m->code_end)
        memset(map + m->code_start / 4096, 1, (m->code_end - m->code_start) / 4096);
    return rc;
}

// On rewind most of the anonymous mailbox has never been touched. Clear
// the pages that can hold data, including any swapped ones, and retain
// their existing KVM mappings. A scan failure always falls back to a
// complete discard, as do large transfers which would retain many pages.
int bb_reset_mail(struct machine *m) {
    uint8_t used[BB_MAIL_SIZE / 4096];
    if (!present((uintptr_t)m->box, BB_MAIL_SIZE, NULL, used, NULL)) {
        size_t count = 0;
        for (size_t i = 0; i < sizeof used; i++) count += used[i];
        if (count < 96) {
            for (size_t i = 0; i < sizeof used; i++)
                if (used[i]) memset((uint8_t *)m->box + i*4096, 0, 4096);
            return 0;
        }
    }
    return madvise(m->box, BB_MAIL_SIZE, MADV_DONTNEED);
}

int bb_scan(struct machine *m, const struct ram_span *s) {
    return present((uintptr_t)m->ram + s->offset, s->size,
                   m->dirty + s->offset / (64 * 4096), NULL, NULL);
}

// Unmodified file pages always refer to the immutable source descriptor.
// A MAP_PRIVATE write breaks that association. Include all anonymous and
// swapped pages, including writes performed by Virtio in this process.
uint64_t *bb_private_pages(uint8_t *base, size_t size) {
    if (!size || size > BB_MAX_VOLUME || size % MIB) return NULL;
    size_t words = size / (4096 * 64);
    uint64_t *bits = calloc(words + (words + 63) / 64, sizeof *bits);
    if (!bits) return NULL;
    if (present((uintptr_t)base, size, bits, NULL, bits + words)) {
        free(bits);
        return NULL;
    }
    return bits;
}

int bb_open_file(const char *path) {
    return open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
}

static int permit(int rules, const char *path, uint64_t access) {
    int fd = open(path, O_PATH | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return -1;
    struct landlock_path_beneath_attr rule = {.parent_fd = fd, .allowed_access = access};
    int rc = syscall(SYS_landlock_add_rule, rules, LANDLOCK_RULE_PATH_BENEATH, &rule, 0);
    close(fd);
    return rc;
}

// Files opened by the launcher are outside Landlock's open-time checks.
// Keep stdio, KVM and our validated controller descriptors only. The shared
// buffer has already been mapped and its descriptor closed.
static int close_ambient(int kvm, int channel, int seed, int link) {
    int keep[] = {kvm, channel, seed, link};
    unsigned first = 3;
    for (;;) {
        unsigned next = UINT_MAX;
        for (size_t i = 0; i < sizeof keep / sizeof keep[0]; i++)
            if (keep[i] >= 3 && (unsigned)keep[i] >= first && (unsigned)keep[i] < next)
                next = keep[i];
        if (next == UINT_MAX) return syscall(SYS_close_range, first, UINT_MAX, 0);
        if (first < next && syscall(SYS_close_range, first, next - 1, 0)) return -1;
        first = next + 1;
    }
}

// The only writable host location is the private checkpoint directory.
// Open /dev/kvm before restricting the host process. Fail closed on old hosts.
int bb_guard(unsigned count, int kvm) {
    int seed = -1;
    int channel = bb_channel(&seed);
    int link = bb_link_open();
    if (channel < -1 || link < -1 || bb_rpc_open() || close_ambient(kvm, channel, seed, link)) return -1;
    struct stat s;
    if (!geteuid() || lstat("state", &s) || !S_ISDIR(s.st_mode) ||
        s.st_uid != geteuid() || (s.st_mode & 0077) ||
        prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)) return -1;
    pagemap = open("/proc/self/pagemap", O_RDONLY | O_CLOEXEC);
    struct landlock_ruleset_attr attr = {
        .handled_access_fs = (LANDLOCK_ACCESS_FS_TRUNCATE << 1) - 1
    };
    int rules = syscall(SYS_landlock_create_ruleset, &attr, sizeof attr, 0);
    if (rules < 0 || permit(rules, "build", LANDLOCK_ACCESS_FS_READ_FILE) ||
        permit(rules, "state", LANDLOCK_ACCESS_FS_READ_FILE | LANDLOCK_ACCESS_FS_READ_DIR |
            LANDLOCK_ACCESS_FS_WRITE_FILE | LANDLOCK_ACCESS_FS_MAKE_REG |
            LANDLOCK_ACCESS_FS_REMOVE_FILE | LANDLOCK_ACCESS_FS_TRUNCATE) ||
        syscall(SYS_landlock_restrict_self, rules, 0)) return -1;
    close(rules);
    // Workers inherit Landlock and no_new_privs. Seccomp synchronizes all
    // threads before a guest or any untrusted command can run.
    if (count > 1 && bb_workers(count)) return -1;
    if (bb_burst_setup(count)) return -1;
    if (bb_link_worker()) return -1;
    bb_helpers();

    const int allowed[] = {
        SYS_read, SYS_write, SYS_writev, SYS_pread64, SYS_pwrite64,
        SYS_close, SYS_openat, SYS_newfstatat, SYS_fstat, SYS_fcntl, SYS_lseek,
        SYS_ftruncate, SYS_fsync, SYS_fdatasync, SYS_renameat2,
        SYS_renameat, SYS_unlink,
        SYS_mmap, SYS_munmap, SYS_mprotect, SYS_mremap, SYS_madvise,
        SYS_mincore, SYS_brk, SYS_getrandom, SYS_clock_gettime, SYS_timer_settime,
        SYS_rt_sigreturn, SYS_rt_sigprocmask, SYS_futex, SYS_getpid,
        SYS_gettid, SYS_geteuid, SYS_exit, SYS_exit_group, SYS_sched_yield
    };
    scmp_filter_ctx filter = seccomp_init(SCMP_ACT_ERRNO(EPERM));
    if (!filter) return -1;
    if (seccomp_attr_set(filter, SCMP_FLTATR_CTL_TSYNC, 1)) return -1;
    if (count > 1 && seccomp_rule_add(filter, SCMP_ACT_ALLOW, SYS_tgkill, 2,
            SCMP_A0(SCMP_CMP_EQ, getpid()), SCMP_A2(SCMP_CMP_EQ, SIGUSR1))) return -1;
    for (size_t i = 0; i < sizeof allowed / sizeof allowed[0]; i++)
        if (seccomp_rule_add(filter, SCMP_ACT_ALLOW, allowed[i], 0)) return -1;
    // Blood's atomic file writes. They never remove a directory, and a file
    // that replaces another one stays private.
    if (seccomp_rule_add(filter, SCMP_ACT_ALLOW, SYS_unlinkat, 1,
            SCMP_A2(SCMP_CMP_EQ, 0)) ||
        seccomp_rule_add(filter, SCMP_ACT_ALLOW, SYS_fchmod, 1,
            SCMP_A1(SCMP_CMP_EQ, 0600))) return -1;
    if (seccomp_rule_add(filter, SCMP_ACT_ALLOW, SYS_poll, 1,
            SCMP_A1(SCMP_CMP_EQ, 2))) return -1;
    if (channel >= 0 && seccomp_rule_add(filter, SCMP_ACT_ALLOW, SYS_recvmsg, 2,
            SCMP_A0(SCMP_CMP_EQ, channel),
            SCMP_A2(SCMP_CMP_EQ, MSG_CMSG_CLOEXEC | MSG_DONTWAIT))) return -1;
#ifdef PAGEMAP_SCAN
    if (pagemap >= 0 && seccomp_rule_add(filter, SCMP_ACT_ALLOW, SYS_ioctl, 2,
            SCMP_A0(SCMP_CMP_EQ, pagemap), SCMP_A1(SCMP_CMP_EQ, PAGEMAP_SCAN))) return -1;
#endif
    // The remaining ioctls handle only KVM and filesystem reflinks.
    if (seccomp_rule_add(filter, SCMP_ACT_ALLOW, SYS_ioctl, 1,
            SCMP_A1(SCMP_CMP_MASKED_EQ, 0xff00, KVMIO << 8)) ||
        seccomp_rule_add(filter, SCMP_ACT_ALLOW, SYS_ioctl, 1,
            SCMP_A1(SCMP_CMP_EQ, FICLONE)) ||
        seccomp_rule_add(filter, SCMP_ACT_ALLOW, SYS_ioctl, 1,
            SCMP_A1(SCMP_CMP_EQ, FICLONERANGE))) return -1;
    int rc = seccomp_load(filter);
    seccomp_release(filter);
    return rc;
}
