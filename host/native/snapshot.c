#define _GNU_SOURCE
#include "machine.h"
#include <errno.h>
#include <fcntl.h>
#include <linux/fs.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

// Local, trusted, same-host format. No host pointers or mailbox contents.
// Save only at an agent or serial boundary with all vCPUs quiescent.
static const uint32_t registers[] = {
    0x10, 0x174, 0x175, 0x176, 0x1a0, 0x277, 0x2ff, // TSC, SYSENTER, MISC_ENABLE, PAT
    0xc0000081, 0xc0000082, 0xc0000083, 0xc0000084, // STAR through SFMASK
    0xc0000100, 0xc0000101, 0xc0000102, 0xc0000103, // FS, GS, kernel GS, TSC_AUX
    0xda0, 0x4b564d00, 0x4b564d01, 0x6e0 // XSS, KVM wall clock, system time, TSC deadline
};
#define NUM_REGS (sizeof registers / sizeof registers[0])
struct cpu_state {
    struct kvm_regs regs;
    struct kvm_sregs sregs;
    struct kvm_xcrs xcrs;
    struct kvm_lapic_state lapic;
    struct kvm_debugregs debug;
    struct kvm_vcpu_events events;
    struct kvm_mp_state mp;
    struct {
        uint32_t count, pad;
        struct kvm_msr_entry entries[NUM_REGS];
    } msrs;
    uint32_t xsave[4096];
};
#define FORMAT "BLOOD006"
// The template of a fork that depends on a boot state, see layer.c. No other
// reader accepts it.
#define LAYER_FORMAT "BLOODLAY"
// BLOOD006 stores at most eight register sets in its fixed prefix. Place
// additional vCPUs after all RAM and disk extents. Small guests keep both
// their old layout and a short header, with no reservation for unused cores.
#define CPU_PREFIX 8
struct checkpoint {
    char magic[8];
    uint8_t recipe; // how a saved boot state was prepared, 0 in all others
    uint64_t ram;
    struct bb_artifacts files;
    int khz, terminal;
    uint32_t count, xsave_bytes;
    struct kvm_clock_data clock;
    struct kvm_pit_state2 pit;
    struct kvm_irqchip chips[3];
    uint32_t compat;
    struct bb_virtio devices[BB_VIRT_DEVICES];
    struct cpu_state cpu[CPU_PREFIX];
    struct bb_uart uart;
    struct bb_net net;
    uint64_t extra[BB_VIRT_DEVICES-1];
    struct bb_balloon balloon;
    _Alignas(8) char system_cmd[BB_CMDLINE_SIZE];
    struct bb_virtio console_q[2];
    struct bb_port port;
};

static size_t header_size(const struct machine *m) {
    if (m->system) return sizeof(struct checkpoint);
    if (m->compat) return offsetof(struct checkpoint, system_cmd);
    if (m->side) return offsetof(struct checkpoint, extra);
    unsigned count = m->count < CPU_PREFIX ? m->count : CPU_PREFIX;
    return offsetof(struct checkpoint, cpu) + count * sizeof(struct cpu_state);
}
_Static_assert(sizeof(struct checkpoint) <= SHARE_OFFSET, "snapshot header overflow");

static size_t extra_bytes(const struct machine *m) {
    return m->count > CPU_PREFIX ? (m->count - CPU_PREFIX) * sizeof(struct cpu_state) : 0;
}

static off_t checkpoint_bytes(struct machine *m) {
    return bb_image_size(m) + extra_bytes(m);
}

int bb_checkpoint_setup(struct machine *m) {
    // One cumulative RAM write map and a disjoint scratch map for
    // KVM_GET_DIRTY_LOG. Size to the guest, not the maximum possible VM.
    m->dirty = calloc(2, m->size / (4096 * 8));
    if (extra_bytes(m)) m->extra_cpu = calloc(1, extra_bytes(m));
    return !m->dirty || (extra_bytes(m) && !m->extra_cpu) ? -1 : 0;
}

static int artifact(const char *path, struct bb_file_id *id) {
    int fd = bb_open_file(path);
    if (fd < 0) return -1;
    struct stat s;
    int rc = fstat(fd, &s);
    close(fd);
    if (rc || !S_ISREG(s.st_mode)) return -1;
    *id = bb_id(&s);
    return 0;
}

static uint32_t mode(const struct machine *m) {
    // Bit 4 identifies system snapshots with ACPI and a generation ID.
    unsigned extra = m->drive_count ? m->drive_count - 1 : 0;
    // Keep the original /30 endpoints at bits 2-3. Switched networks
    // store the rest of the address above the historical mode flags.
    unsigned endpoint = ((m->side & 3u) << 2) | ((m->side >> 2) << 11);
    return (m->system ? (2u | 16u) : (uint32_t)m->compat) | endpoint |
           (extra << 5) | (m->compat ? 128u : 0u) | (m->direct ? 512u : 0u) |
           (m->count > CPU_PREFIX ? 1024u : 0u);
}

// Timestamp counters sampled at one common kvmclock instant, including
// the original differences between vCPUs. Legacy MSR writes on a running
// KVM can silently retain a newer offset for a rewind shorter than one
// second. Successive short rewinds can then accumulate unbounded skew.
#define BB_SYNC_TSC 256u
// System checkpoints keep the host-supplied boot line outside of guest
// memory. A named restore has no original controller to provide it on reset.
// Older saves without this bit use the restoring controller's arguments.
#define BB_SYSTEM_CMD (1u << 15)
#define BB_HVC (1u << 16)
#define BB_VPORT (1u << 17)

static int compatible(const struct machine *m, uint32_t flags) {
    uint32_t optional = BB_SYNC_TSC | (m->system ? BB_SYSTEM_CMD | BB_HVC | BB_VPORT : 0u);
    if ((flags & (BB_HVC | BB_VPORT)) && !(flags & BB_SYSTEM_CMD)) return 0;
    return (flags & ~optional) == mode(m);
}

static int state(struct machine *m, struct checkpoint *s, int load) {
    for (unsigned i = 1; i < m->drive_count; i++) {
        if (load && s->extra[i-1] != m->drive[i].size) return -1;
        if (!load) s->extra[i-1] = m->drive[i].size;
    }
    if (load) {
        if (s->terminal != 0 && s->terminal != 1) return -1;
        if (!compatible(m, s->compat)) return -1;
        if (m->compat) {
            if (s->balloon.target > m->size/4096 || s->balloon.actual > m->size/4096 ||
                s->balloon.no_reports > 1) return -1;
            m->balloon = s->balloon;
        }
        if (m->side) m->net = s->net;
        if (m->system) {
            m->hvc = !!(s->compat & BB_HVC);
            if (m->hvc) memcpy(m->console_q, s->console_q, sizeof m->console_q);
            if (s->compat & BB_VPORT) {
                if (!bb_port_valid(&s->port)) return -1;
                m->port = s->port;
            } else m->port = (struct bb_port){0};
            if (s->compat & BB_SYSTEM_CMD) {
                if (!s->system_cmd[0] || !memchr(s->system_cmd, 0, BB_CMDLINE_SIZE)) return -1;
                memcpy(m->system_cmd, s->system_cmd, BB_CMDLINE_SIZE);
            }
            if ((s->terminal && m->port.mode != BB_AGENT_PORT) ||
                s->uart.transmit > BB_TX_DRAINING || s->uart.gap > 1 ||
                s->uart.first >= BB_UART_IN || s->uart.count > BB_UART_IN ||
                s->uart.pending > BB_UART_OUT || s->uart.halted > BB_HALT_CRASH) return -1;
            m->uart = s->uart;
            m->tx_irqs = 0;
        }
        memcpy(m->devices, s->devices, sizeof m->devices);
        m->terminal = s->terminal;
    } else {
        s->compat = mode(m);
        if (m->compat) s->balloon = m->balloon;
        if (m->side) s->net = m->net;
        if (m->system) {
            s->uart = m->uart;
            s->compat |= BB_SYSTEM_CMD;
            if (m->port.mode) {
                s->compat |= BB_VPORT;
                s->port = m->port;
            }
            if (m->hvc) {
                s->compat |= BB_HVC;
                memcpy(s->console_q, m->console_q, sizeof s->console_q);
            }
            memcpy(s->system_cmd, m->system_cmd, BB_CMDLINE_SIZE);
        }
        memcpy(s->devices, m->devices, sizeof s->devices);
        s->terminal = m->terminal;
    }
    int vm = m->vm;
    int khz = m->khz;
    int xsave = ioctl(vm, KVM_CHECK_EXTENSION, KVM_CAP_XSAVE2);
    if (!xsave) xsave = 4096;
    if (khz <= 0 || xsave < 4096 || xsave > (int)sizeof s->cpu[0].xsave ||
        (load && (s->count != m->count || s->khz != khz || s->xsave_bytes != (uint32_t)xsave)))
        return -1;
    s->khz = khz;
    s->count = m->count;
    s->xsave_bytes = xsave;
    // Each pair uses the same fixed-size Linux UAPI structure.
#define TRANSFER(fd, op, field) do { \
    if (ioctl(fd, load ? KVM_SET_##op : KVM_GET_##op, &(field))) return -1; \
} while (0)
    uint64_t anchor;
    if (!load) s->compat |= BB_SYNC_TSC;
    if (bb_clock_anchor(m, &s->clock, load, &anchor)) return -1;
    // Older checkpoints sampled each TSC at a different point in the
    // save loop. Use the BSP's value for all cores of that generation.
    uint64_t legacy = load ? s->cpu[0].msrs.entries[0].data : 0;
    TRANSFER(vm, PIT2, s->pit);
    for (unsigned i = 0; i < 3; i++) {
        s->chips[i].chip_id = i;
        TRANSFER(vm, IRQCHIP, s->chips[i]);
    }
    for (unsigned id = 0; id < m->count; id++) {
        int fd = m->cpu[id].fd;
        struct cpu_state *v = id < CPU_PREFIX ? &s->cpu[id] : &m->extra_cpu[id - CPU_PREFIX];
        uint64_t offset = load ? ((s->compat & BB_SYNC_TSC) ? v->msrs.entries[0].data : legacy) - anchor : 0;
        if (bb_tsc_offset(fd, &offset, load)) return -1;
        // Guest RAM, and so the guest's page tables, may have changed under
        // the same CR3. KVM drops the guest's cached translations only when a
        // paging register changes, so pass through a different CR3 first.
        if (load) {
            struct kvm_sregs other = v->sregs;
            other.cr3 ^= 4096;
            if (ioctl(fd, KVM_SET_SREGS, &other)) return -1;
        }
        TRANSFER(fd, SREGS, v->sregs);
        TRANSFER(fd, REGS, v->regs);
        TRANSFER(fd, XCRS, v->xcrs);
        unsigned long xs = load ? KVM_SET_XSAVE : xsave > 4096 ? KVM_GET_XSAVE2 : KVM_GET_XSAVE;
        if (ioctl(fd, xs, v->xsave)) return -1;
        TRANSFER(fd, LAPIC, v->lapic);
        TRANSFER(fd, DEBUGREGS, v->debug);
        // The precise offset is installed before restoring the APIC timer.
        // Never follow it by a legacy write to IA32_TSC.
        size_t first = load ? 1 : 0;
        if (load) memmove(v->msrs.entries, v->msrs.entries + 1,
                          (NUM_REGS - 1) * sizeof v->msrs.entries[0]);
        v->msrs.count = NUM_REGS - first;
        for (size_t i = first; i < NUM_REGS; i++) v->msrs.entries[i-first].index = registers[i];
        if (ioctl(fd, load ? KVM_SET_MSRS : KVM_GET_MSRS, &v->msrs) != (int)v->msrs.count)
            return -1;
        // CPUID faulting (guest/cpuid.c) fits in the unused word, so the
        // format stays the same. The guest also works without it.
        struct { struct kvm_msrs head; struct kvm_msr_entry entry; } fault = {
            .head.nmsrs = 1, .entry = {.index = 0x140, .data = load ? v->msrs.pad : 0}
        };
        if (ioctl(fd, load ? KVM_SET_MSRS : KVM_GET_MSRS, &fault) != 1) fault.entry.data = 0;
        if (!load) v->msrs.pad = fault.entry.data & 1;
        if (!load) v->msrs.entries[0].data = anchor + offset;
        TRANSFER(fd, MP_STATE, v->mp);
        TRANSFER(fd, VCPU_EVENTS, v->events);
    }
#undef TRANSFER
    return load && m->system ? bb_new_generation(m, 1) : 0;
}

// A checkpoint owns its entire data volume. The original blank disk can
// be deleted independently. Validate the size before mapping any range.
int bb_embedded_volume(struct machine *m) {
    struct checkpoint s;
    struct stat f;
    size_t n = m->drive_count > 1 ? sizeof s : offsetof(struct checkpoint, cpu);
    if (fstat(m->base, &f) || !S_ISREG(f.st_mode) || f.st_uid != geteuid() ||
        (f.st_mode & 0077) || pread(m->base, &s, n, 0) != (ssize_t)n ||
        memcmp(s.magic, FORMAT, 8) || s.ram != m->size ||
        s.files.volume.size < 32 * MIB || s.files.volume.size > BB_MAX_VOLUME ||
        s.files.volume.size % MIB || !compatible(m, s.compat)) return -1;
    m->files.volume = s.files.volume;
    m->drive[0].size = s.files.volume.size;
    for (unsigned i = 1; i < m->drive_count; i++) {
        size_t bytes = s.extra[i-1];
        if (bytes < 32 * MIB || bytes > BB_MAX_VOLUME || bytes % MIB) return -1;
        m->drive[i].size = bytes;
    }
    return f.st_size == checkpoint_bytes(m) ? 0 : -1;
}

int bb_layered(int fd) {
    char magic[8];
    return pread(fd, magic, sizeof magic, 0) == sizeof magic && !memcmp(magic, LAYER_FORMAT, sizeof magic);
}

int bb_recipe(int fd) {
    struct checkpoint s;
    size_t n = offsetof(struct checkpoint, ram);
    return pread(fd, &s, n, 0) == (ssize_t)n ? s.recipe : -1;
}

int bb_load(struct machine *m) {
    struct checkpoint s;
    struct stat f;
    if (!m->files.kernel.size && ((bb_initrd(m) && artifact(bb_initrd(m), &m->files.initrd)) ||
        artifact(bb_kernel(m), &m->files.kernel))) return -1;
    if (fstat(m->base, &f) || !S_ISREG(f.st_mode) || f.st_uid != geteuid() ||
        (f.st_mode & 0077) || f.st_size != checkpoint_bytes(m) ||
        pread(m->base, &s, header_size(m), 0) != (ssize_t)header_size(m) ||
        memcmp(s.magic, m->layer ? LAYER_FORMAT : FORMAT, 8) || s.ram != m->size ||
        memcmp(&s.files, &m->files, sizeof s.files)) return -1;
    size_t n = extra_bytes(m);
    if (n && pread(m->base, m->extra_cpu, n, bb_image_size(m)) != (ssize_t)n) return -1;
    return state(m, &s, 1);
}

// Walk the occupied RAM extents of a checkpoint. SIZE_MAX means that they
// cannot be enumerated cheaply or exceed the limit.
size_t bb_checkpoint_data(int fd, size_t ram, size_t limit, uint64_t *extents) {
    size_t total = 0;
    off_t pos = RAM_OFFSET, end = RAM_OFFSET + ram;
    // Without its free pages, a template can have many thousand extents.
    while (pos < end) {
        off_t data = lseek(fd, pos, SEEK_DATA);
        if (data < 0) return errno == ENXIO ? total : SIZE_MAX;
        off_t hole = lseek(fd, data, SEEK_HOLE);
        if (data < pos || hole <= data) return SIZE_MAX;
        if (data >= end) return total;
        if (hole > end) hole = end;
        total += hole - data;
        if (total > limit) return SIZE_MAX;
        if (extents) bb_flag_pages(extents, (data - RAM_OFFSET) / 4096, (hole - RAM_OFFSET + 4095) / 4096);
        pos = hole;
    }
    return total;
}

// A whole 2 MiB page for a few KiB of data wastes most of its memory. Give
// such blocks small pages before the first touch decides. Dense blocks keep
// huge ones, which are cheaper to fill and to translate. A block in between
// is filled with small pages once a later command has run for a moment.
#define DENSE MIB
#define SPARSE (MIB / 2)
#define PARTIAL_FAULTS 8
#define BOOT_FAULTS 2

static int next_extent(const struct machine *m, off_t pos, size_t *start, size_t *past) {
    off_t end = RAM_OFFSET + m->size;
    off_t data = pos < end ? lseek(m->origin, pos, SEEK_DATA) : end;
    if (data >= end || (data < 0 && errno == ENXIO)) return 0;
    off_t hole = data < pos ? -1 : lseek(m->origin, data, SEEK_HOLE);
    if (hole <= data) return -1;
    if (hole > end) hole = end;
    *start = data - RAM_OFFSET;
    *past = hole - RAM_OFFSET;
    return 1;
}

static size_t thin_blocks(struct machine *m, uint64_t *thin) {
    const size_t block = 2 * MIB;
    size_t start, past, current = SIZE_MAX, used = 0, total = 0;
    off_t pos = RAM_OFFSET;
    for (;;) {
        int more = next_extent(m, pos, &start, &past) > 0;
        size_t at = more ? start : m->size;
        do {
            size_t index = more ? at / block : SIZE_MAX - 1;
            if (index != current) {
                if (current != SIZE_MAX && used < DENSE && (current + 1) * block <= m->size &&
                    !madvise(m->ram + current * block, block, MADV_NOHUGEPAGE)) {
                    thin[current / 64] |= 1ull << (current % 64);
                    if (m->thins < MAX_THINS)
                        m->thin[m->thins++] = (struct growth){.block = current, .half = used >= SPARSE};
                    if (used >= SPARSE) m->partial_faults = PARTIAL_FAULTS;
                    m->torn = 2;
                }
                current = index;
                used = 0;
            }
            if (!more) return total;
            size_t stop = (index + 1) * block < past ? (index + 1) * block : past;
            used += stop - at;
            at = stop;
        } while (at < past);
        total += past - start;
        pos = RAM_OFFSET + past;
    }
}

// Fill one 2 MiB block. Threads work on whole blocks, so that only one of
// them faults in a huge page.
static int fill_block(void *arg, size_t index) {
    const struct machine *m = arg;
    const size_t block = 2 * MIB;
    size_t start, past, end = (index + 1) * block;
    off_t pos = RAM_OFFSET + index * block;
    int more;
    while ((more = next_extent(m, pos, &start, &past)) > 0 && start < end) {
        if (past > end) past = end;
        if (bb_read_saved(m, m->ram + start, start, past - start)) return -1;
        pos = RAM_OFFSET + past;
    }
    return more < 0 ? -1 : 0;
}

// Linux splits aligned groups of pages and can reuse either end of a gap.
// Round out to 32 pages within one full thin block, after copying the saved
// data. Only the private mapping grows, never the checkpoint read.
static void boot_window(struct machine *m, size_t *first, size_t *n, size_t *budget) {
#ifdef MADV_POPULATE_WRITE
    const size_t window = 32 * 4096;
    size_t back = *first % window, ahead = -(*first + *n) % window;
    size_t extra = back + ahead;
    if (!extra || extra > *budget) return;
    // Even a failed request can populate some pages.
    *budget -= extra;
    if (madvise(m->ram + *first - back, *n + extra, MADV_POPULATE_WRITE)) return;
    // A large write can now use many pages before the first fault. Keep
    // the early fill reachable even when most of that growth is invisible.
    if (m->partial_faults) m->partial_faults = BOOT_FAULTS;
    *first -= back;
    *n += extra;
#else
    (void)m; (void)first; (void)n; (void)budget;
#endif
}

int bb_copy_origin(struct machine *m, int fresh) {
    const size_t block = 2 * MIB;
    uint64_t thin[MAX_MIB / 2 / 64 + 1] = {0};
    size_t mapped = 0, start, past;
    off_t pos = RAM_OFFSET;
    int more = 0;
    // On a nearly full boot the guest soon reclaims old pages. Preparing
    // holes there costs more than it saves. Skip those boots and restores.
    size_t budget = 0;
    if (m->huge) {
        size_t data = thin_blocks(m, thin);
        if (fresh && m->prefetch && data < m->size / 2) budget = MIB / 2;
    }
    size_t blocks = (m->size + block - 1) / block;
    int rc = bb_spread(blocks, fill_block, m);
    // The snapshot holds every page. If the boot state changed or a read
    // failed, repeat the copy from the snapshot alone before mapping it.
    if (m->share && (bb_close_share(m) || rc)) rc = bb_spread(blocks, fill_block, m);
    if (rc) return -1;
    while ((more = next_extent(m, pos, &start, &past)) > 0) {
        // Map whole huge pages once and the individual extents elsewhere.
        for (size_t at = start & ~(block-1); at < past; at += block) {
            size_t first = at, n = m->size - at < block ? m->size - at : block;
            if (!m->huge || thin[at / block / 64] & (1ull << (at / block % 64))) {
                // A rounded window can include part or all of the next extent.
                size_t last = past < at + block ? past : at + block;
                if (first < start) first = start;
                if (first < mapped) first = mapped;
                if (first >= last) continue;
                n = last - first;
                if (at && budget) boot_window(m, &first, &n, &budget);
            } else if (at < mapped) {
                continue;
            }
            mapped = first + n;
            bb_prefetch(m, 0, first < LOW_RAM ? first : first + BB_HIGH_RAM - LOW_RAM, n);
        }
        pos = RAM_OFFSET + past;
    }
    return more < 0 ? -1 : 0;
}

// Load the vCPUs and devices that belong to copied RAM.
int bb_load_origin(struct machine *m) {
    m->base = m->origin;
    int rc = bb_load(m);
    m->base = -1;
    return rc;
}

// The first rewind without a mark shows that this VM will be reused. Map
// its checkpoint underneath, as a sealed live VM does, and log writes from
// here on. Later rewinds then touch only the pages which have changed.
static int share_origin(struct machine *m) {
    bb_end_series(m);
    if (mmap(m->ram, m->size, PROT_READ | PROT_WRITE,
             MAP_PRIVATE | MAP_FIXED, m->origin, RAM_OFFSET) != m->ram) return -1;
    madvise(m->ram, m->size, MADV_NOHUGEPAGE);
    m->base = m->origin;
    m->origin = -1;
    m->huge = 0;
    // The anonymous slots held checkpoint data and need a log as well.
    for (unsigned i = 0; i < m->regions; i++) m->region[i].sparse = 0;
    m->sparse = 0;
    m->blanks = 0;
    free(m->sample);
    m->sample = NULL;
    free(m->activity);
    m->activity = NULL;
    m->ahead = 0;
    m->previous[0] = 0;
    memset(m->dirty, 0, m->size / (4096 * 8));
    if (bb_tracking(m, 1) || bb_load(m)) return -1;
    bb_apply_hints(m, "");
    return 0;
}

// One public rollback point, up to 16 user levels and a private mark for
// an agent transaction.
// Never use rewind to hand a VM to a different tenant.
// A page is either a whole immutable image or that image with a short
// vector of changed blocks. The base is always complete. No lookup ever
// walks a chain of differences through all the older levels.
struct page_view {
    const uint8_t *base;
    union {
        const uint8_t *patch;
        uint8_t word[8];
    };
    uint64_t mask;
};

enum { PAGE_GROUP = 64 };
enum group_kind { INDIVIDUAL, REPEATED, CONTIGUOUS };
struct page_group {
    uint32_t first;
    enum group_kind kind;
};

struct savepoint {
    struct checkpoint cpu;
    struct cpu_state *extra_cpu;
    uint8_t *ram;
    struct disk_mark drive[BB_VIRT_DEVICES];
    struct savepoint *parent;
    size_t packed_bytes;
    // Optional index in saved-bit order. A pointer names either our own
    // packed bytes or immutable bytes in an ancestor, never live guest RAM.
    struct page_view *pages;
    struct page_group *groups;
    size_t page_count, index_count, patch_bytes;
    int packed, untracked;
    // Pages actually preserved in a packed mark or an anonymous RAM window.
    uint64_t saved[];
};

// Count data and bookkeeping for active user tickets only. Disk payload
// is separate, including private RAM used for a memory-backed drive. A
// reflink can share physical blocks across layers. This is not host PSS.
uint64_t bb_level_bytes(struct machine *m, unsigned kind) {
    uint64_t total = 0;
    for (unsigned i = 0; i < m->depth; ++i) {
        const struct savepoint *s = m->levels[i].point;
        if (kind == 0) {
            total += sizeof *s + extra_bytes(m) + s->packed_bytes;
            if (s->packed || m->sparse) total += m->size / (8 * 4096);
            if (s->pages) total += s->index_count * sizeof *s->pages;
            if (s->groups) total += (s->page_count/PAGE_GROUP+1)*sizeof *s->groups;
            for (unsigned j = 0; j < m->drive_count; ++j)
                total += s->drive[j].capacity * sizeof(struct disk_run);
        } else if (kind == 1) {
            for (unsigned j = 0; j < m->drive_count; ++j) total += s->drive[j].bytes;
        } else if (kind == 2) {
            if (s->pages) total += s->page_count * 4096 - s->packed_bytes;
        } else if (kind == 3) {
            for (unsigned j = 0; j < m->drive_count; ++j) total += s->drive[j].shared;
        }
    }
    return total;
}

// A pre-fault of private memory may grant write access to every prepared
// page. Re-protecting those pages on the hot path would make a large SMP
// restore pay for write faults all over again. Only compare at the next
// checkpoint or rewind. Prior dirty bits (including host writes) are
// never dropped: they may also describe an active in-memory savepoint.
static void reconcile_slot(struct machine *m, int slot, size_t offset, size_t bytes,
                           uint64_t *bitmap) {
    uint8_t *base = mmap(NULL, bytes, PROT_READ, MAP_PRIVATE, m->base, RAM_OFFSET + offset);
    if (base == MAP_FAILED) return; // fall back to the full dirty log
    size_t first = offset / (4096 * 64);
    size_t words = bytes / (4096 * 64);
    int pruned = 0;
    for (size_t i = 0; i < words; i++) {
        size_t block = (first+i) / 8;
        uint64_t equal = 0;
        if (m->private_blocks[block/64] & (1ull << (block % 64))) {
            equal = bitmap[i] & ~m->dirty[first+i];
            for (uint64_t todo = equal; todo; todo &= todo-1) {
                unsigned bit = __builtin_ctzll(todo);
                size_t at = (i*64 + bit) * 4096;
                if (memcmp(m->ram + offset + at, base + at, 4096))
                    equal &= ~(1ull << bit);
            }
        }
        if (equal) pruned = 1;
        m->dirty[first+i] |= bitmap[i] & ~equal;
        bitmap[i] = equal;
    }
    munmap(base, bytes);
    // GET has already re-armed tracking on hosts without manual protection.
    // If CLEAR fails, retain the suppressed bits in the union as well.
    if (m->manual_dirty && pruned) {
        struct kvm_clear_dirty_log clear = {
            .slot = slot, .num_pages = bytes / 4096, .dirty_bitmap = bitmap
        };
        if (ioctl(m->vm, KVM_CLEAR_DIRTY_LOG, &clear)) return;
    }
    memset(bitmap, 0, words*sizeof(*bitmap));
}

static int collect_slot(struct machine *m, int slot, size_t offset, size_t bytes) {
    uint64_t *bitmap = m->dirty + m->size / 4096 / 64;
    struct kvm_dirty_log log = {.slot = slot, .dirty_bitmap = bitmap};
    if (ioctl(m->vm, KVM_GET_DIRTY_LOG, &log)) return -1;
    if (m->reconcile_private) reconcile_slot(m, slot, offset, bytes, bitmap);
    // Without manual dirty protection this ioctl clears bits. Retain the
    // union for each slot even if a subsequent operation fails.
    size_t base = offset / 4096 / 64;
    for (size_t i = 0; i < bytes / 4096 / 64; i++) m->dirty[base + i] |= bitmap[i];
    return 0;
}

int bb_collect_dirty(struct machine *m) {
    for (unsigned i = 0; i < m->regions; i++) {
        const struct ram_span *s = &m->region[i];
        if (s->sparse) {
            if (bb_scan(m, s)) return -1;
        } else if (collect_slot(m, s->id, s->offset, s->size)) return -1;
    }
    m->reconcile_private = 0;
    return 0;
}

enum page_copy { SAVE_TO_FILE, SAVE_TO_MARK, RESET_FROM_FILE, RESET_FROM_MARK };

// Without a filesystem reflink, inherit the parent's sparse extents plus
// all pages dirtied by this VM. Unsupported filesystems take a full copy.
static int occupied(struct machine *m, unsigned char *map, size_t pages) {
    if (m->base < 0 && !m->seed_ram) return bb_present(m, map, pages);
    // A shmem page remains meaningful after its userspace PTE is gone.
    // Include all actual file extents, even if none are currently resident.
    int fd = m->seed_ram ? m->seed_ram : m->base;
    if (m->seed_ram) memset(map, 0, pages);
    else {
        if (bb_collect_dirty(m)) return -1;
        for (size_t i = 0; i < pages; i++) map[i] = (m->dirty[i/64] >> (i%64)) & 1;
    }
    off_t end = RAM_OFFSET + m->size;
    for (off_t pos = RAM_OFFSET; pos < end;) {
        off_t data = lseek(fd, pos, SEEK_DATA);
        if (data < 0) return errno == ENXIO ? 0 : -1;
        off_t hole = lseek(fd, data, SEEK_HOLE);
        if (data < pos || hole <= data) return -1;
        if (data >= end) break;
        if (hole > end) hole = end;
        size_t first = (data - RAM_OFFSET) / 4096;
        size_t past = (hole - RAM_OFFSET + 4095) / 4096;
        memset(map + first, 1, past - first);
        pos = hole;
    }
    return 0;
}

// Each full MiB of guest RAM contributes four whole bitmap words. Skip
// clean words in bulk so a tiny change on a large VM costs no per-page scan.
static size_t next_bit(const uint64_t *bits, size_t i, size_t pages, uint64_t invert) {
    if (i >= pages) return pages;
    size_t word = i / 64;
    uint64_t mask = (bits[word] ^ invert) & (UINT64_MAX << (i % 64));
    while (!mask) {
        if (++word == pages / 64) return pages;
        mask = bits[word] ^ invert;
    }
    return word * 64 + (size_t)__builtin_ctzll(mask);
}

// Any sparse page absent at the savepoint must be zero after rollback.
// Return those pages to the host without reading holes in the backing
// file. Saved pages are copied by the ordinary restore pass below.
static int discard_new(struct machine *m) {
    for (unsigned i = 0; i < m->regions; i++) {
        const struct ram_span *s = &m->region[i];
        if (!s->sparse) continue;
        size_t first = s->offset/4096, past = first + s->size/4096;
        size_t bytes = s->size / (8 * 4096);
        if (m->mark)
            for (size_t j = first/64; j < past/64; j++) m->dirty[j] &= ~m->mark->saved[j];
        size_t at = first;
        while ((at = next_bit(m->dirty, at, past, 0)) < past) {
            size_t end = next_bit(m->dirty, at, past, UINT64_MAX);
            if (madvise(m->ram + at*4096, (end-at)*4096, MADV_DONTNEED)) return -1;
            at = end;
        }
        if (m->mark)
            memcpy(m->dirty + first/64, m->mark->saved + first/64, bytes);
        else memset(m->dirty + first/64, 0, bytes);
    }
    return 0;
}

static int copy_run(struct machine *m, enum page_copy op, int fd, size_t start, size_t end) {
    while (start < end) {
        size_t count = end - start > 65536 ? 65536 : end - start;
        size_t off = start * 4096, n = count * 4096;
        switch (op) {
        case SAVE_TO_FILE:
            if (pwrite(fd, m->ram + off, n, RAM_OFFSET + off) != (ssize_t)n) return -1;
            m->saved_bytes += n;
            break;
        case RESET_FROM_FILE:
            if (pread(fd, m->ram + off, n, RAM_OFFSET + off) != (ssize_t)n) return -1;
            break;
        case SAVE_TO_MARK:
            // Use THP only for complete 2 MiB spans of an anonymous copy.
            // Never allocate a huge page just to fill a few isolated bytes.
            if (m->huge && n >= 2 * MIB) {
                const uintptr_t mask = 2 * MIB - 1;
                uintptr_t p = (uintptr_t)m->mark->ram + off;
                uintptr_t first = (p + mask) & ~mask, last = (p + n) & ~mask;
                if (last > first) madvise((void *)first, last - first, MADV_HUGEPAGE);
            }
            bb_parallel_copy(m, m->mark->ram + off, off, n, 4);
            m->mark->packed_bytes += n;
            if (m->sparse) bb_flag_pages(m->mark->saved, start, start + count);
            break;
        case RESET_FROM_MARK:
            memcpy(m->ram + off, m->mark->ram + off, n);
            break;
        }
        start += count;
    }
    return 0;
}

// Distribution kernels and large tmpfs workloads may leave many huge
// pages resident with long runs of zeroes inside. An empty destination
// already reads as zero. Bound fragmentation by skipping only >= 128 KiB.
static void skip_zero_runs(const struct machine *m, unsigned char *map, size_t start, size_t pages) {
    static const uint8_t zero[4096];
    for (size_t i = start; i < pages;) {
        size_t first = i;
        while (i < pages && map[i] && !memcmp(m->ram + i*4096, zero, 4096)) i++;
        if (i - first >= 32) memset(map + first, 0, i - first);
        i++;
    }
}

// Leave out pages that the guest freed. It can expect nothing of their
// contents. The destination must be a new, empty template.
void bb_skip_free(const struct machine *m, uint8_t *map) {
    if (!m->free_known) return;
    const uint64_t *bits = bb_free_map(m);
    for (size_t i = 0; i < m->size / 4096; i++) {
        size_t pfn = i < LOW_RAM / 4096 ? i : i + (BB_HIGH_RAM - LOW_RAM) / 4096;
        if (bits[pfn / 64] >> (pfn % 64) & 1) map[i] = 0;
    }
}

// Use the same coalesced runs for persistent checkpoints and local undo.
static int copy_pages(struct machine *m, enum page_copy op, int fd, int delta) {
    size_t pages = m->size / 4096;
    if (delta) {
        if (bb_collect_dirty(m)) return -1;
        if ((op == RESET_FROM_FILE || op == RESET_FROM_MARK) && discard_new(m)) return -1;
        size_t at = 0;
        while ((at = next_bit(m->dirty, at, pages, 0)) < pages) {
            size_t end = next_bit(m->dirty, at, pages, UINT64_MAX);
            if (copy_run(m, op, fd, at, end)) return -1;
            at = end;
        }
        return 0;
    }
    unsigned char *resident = malloc(pages);
    if (!resident) return -1;
    int rc = 0;
    if (occupied(m, resident, pages)) {
        rc = copy_run(m, op, fd, 0, pages);
    } else {
        if (op == SAVE_TO_FILE) bb_skip_free(m, resident);
        // Zeroes in a file cost space, and time in every later copied restore.
        if (m->base < 0 && (op == SAVE_TO_FILE || (op == SAVE_TO_MARK && m->size >= 96*MIB)))
            skip_zero_runs(m, resident, 0, pages);
        for (size_t at = 0; at < pages && !rc;) {
            while (at < pages && !resident[at]) at++;
            size_t start = at;
            while (at < pages && resident[at]) at++;
            rc = copy_run(m, op, fd, start, at);
        }
    }
    free(resident);
    return rc;
}

// A private transaction lasts exactly one operation. For a fresh guest
// compare occupied pages at rollback instead of splitting all huge KVM
// mappings and write-protecting the working set on every transaction.
// A transaction inside a user mark, or on top of a checkpoint, needs only
// the pages differing from the parent. Copy those pages contiguously.
static int resident_bits(struct machine *m, uint64_t *bits) {
    size_t pages = m->size / 4096;
    uint8_t *map = malloc(pages);
    if (!map) return -1;
    int rc = bb_present(m, map, pages);
    if (!rc) {
        memset(bits, 0, pages / 8);
        for (size_t i = 0; i < pages;) {
            while (i < pages && !map[i]) i++;
            size_t first = i;
            while (i < pages && map[i]) i++;
            if (i > first) bb_flag_pages(bits, first, i);
        }
    }
    free(map);
    return rc;
}

// Marker in the temporary index, resolved before exposing the new point.
static const uint8_t repeat_previous;

enum { PIECE_BYTES = 64, PIECES = 4096 / PIECE_BYTES };
_Static_assert(PIECES <= 64, "piece bitmap overflow");

// We only keep masks with <=32 bits. A reserved prefix can therefore
// identify a single inline word, with its aligned byte offset below it.
#define INLINE_WORD (UINT64_MAX << 12)

static int single_word(struct page_view *p, const uint8_t *ram, uint64_t mask) {
    size_t start = (size_t)__builtin_ctzll(mask)*PIECE_BYTES;
    size_t past = start + PIECE_BYTES;
    for (size_t off = start; off < past; off += sizeof p->word) {
        if (!memcmp(ram+off, p->base+off, sizeof p->word)) continue;
        size_t next = off + sizeof p->word;
        if (next != past && memcmp(ram+next, p->base+next, past-next)) return 0;
        p->mask = INLINE_WORD | off;
        memcpy(p->word,ram+off,sizeof p->word);
        return 1;
    }
    return 0;
}

// Keep direct random access in saved-bit order. Long runs of identical
// bytes or adjacent immutable base pages need a single record per group.
static struct page_view page_at(const struct savepoint *s, size_t index) {
    if (!s->groups) return s->pages[index];
    struct page_group g = s->groups[index/PAGE_GROUP];
    size_t i = index % PAGE_GROUP;
    if (g.kind == INDIVIDUAL) return s->pages[g.first+i];
    struct page_view v = s->pages[g.first];
    if (g.kind == CONTIGUOUS) v.base = (const uint8_t *)((uintptr_t)v.base + i*4096);
    return v;
}

static enum group_kind group_kind(const struct page_view *p) {
    if (p->mask || p[1].mask) return INDIVIDUAL;
    uintptr_t base = (uintptr_t)p->base, step = (uintptr_t)p[1].base - base;
    if (step && step != 4096) return INDIVIDUAL;
    for (size_t i = 2; i < PAGE_GROUP; i++)
        if (p[i].mask || (uintptr_t)p[i].base != base + step*i) return INDIVIDUAL;
    return step ? CONTIGUOUS : REPEATED;
}

static void compact_index(struct savepoint *s) {
    size_t count = s->page_count;
    if (count < 4*PAGE_GROUP || count > UINT32_MAX) return;
    size_t whole = count/PAGE_GROUP, out = 0;
    struct page_group *groups = malloc((whole+1)*sizeof *groups);
    if (!groups) return;
    for (size_t i = 0; i < whole; i++) {
        enum group_kind kind = group_kind(s->pages+i*PAGE_GROUP);
        groups[i] = (struct page_group){(uint32_t)out,kind};
        out += kind == INDIVIDUAL ? PAGE_GROUP : 1;
    }
    groups[whole] = (struct page_group){(uint32_t)out,INDIVIDUAL};
    out += count%PAGE_GROUP;
    if (out > count*3/4) { free(groups); return; }
    struct page_view *compact = malloc(out*sizeof *compact);
    if (!compact) { free(groups); return; }
    for (size_t i = 0; i <= whole; i++) {
        size_t n = i == whole ? count%PAGE_GROUP :
            groups[i].kind == INDIVIDUAL ? PAGE_GROUP : 1;
        if (n) memcpy(compact + groups[i].first, s->pages+i*PAGE_GROUP, n*sizeof *compact);
    }
    free(s->pages);
    s->pages = compact;
    s->groups = groups;
    s->index_count = out;
}

static uint64_t differences(const uint8_t *ram, const uint8_t *base) {
    // Don't scan full pages of independent data when the starts of
    // several distant blocks already differ. A whole page is always safe.
    if (*ram != *base && ram[1024] != base[1024] &&
        ram[2048] != base[2048] && ram[3072] != base[3072]) return UINT64_MAX;
    uint64_t mask = 0;
    for (unsigned j = 0; j < PIECES; j += 8) {
        unsigned off = j * PIECE_BYTES;
        if (!memcmp(ram+off, base+off, 8*PIECE_BYTES)) continue;
        for (unsigned k = j; k < j+8; k++, off += PIECE_BYTES)
            if (memcmp(ram+off, base+off, PIECE_BYTES)) mask |= 1ull << k;
    }
    return mask;
}

static int same_patch(const struct page_view *prev, const uint8_t *ram) {
    const uint8_t *patch = prev->patch;
    for (uint64_t bits = prev->mask; bits; bits &= bits-1) {
        size_t off = __builtin_ctzll(bits) * PIECE_BYTES;
        if (memcmp(patch, ram+off, PIECE_BYTES)) return 0;
        patch += PIECE_BYTES;
    }
    return 1;
}

enum { MAX_READERS = 4 };
struct page_slice {
    size_t low, past;         // guest page range, aligned to bitmap words
    size_t first, end, prior; // index range and corresponding parent index
    size_t shared, patch_bytes;
    int error;
};

// Divide by population, not by guest address. A sparse VM may have all
// its saved pages near one end of RAM. Keep each page and its index
// entry in a single worker. Parent data stays immutable during the pass.
static unsigned slices(struct machine *m, size_t count, struct page_slice *s, int saving) {
    unsigned n = count / (8*MIB/4096);
    if (n > m->count) n = m->count;
    if (n > MAX_READERS) n = MAX_READERS;
    if (!n) n = 1;
    struct savepoint *mark = m->mark;
    int parent = saving && mark->parent && mark->parent->packed;
    size_t limit = m->size / 4096, group = 0, index = 0, prior = 0;
    for (unsigned j = 0; j < n; j++) {
        s[j] = (struct page_slice){.low=group*64, .first=index, .prior=prior};
        if (j+1 == n) {
            s[j].past = limit;
            s[j].end = count;
        } else {
            size_t target = count*(j+1)/n;
            while (index < target && group < limit/64) {
                index += __builtin_popcountll(mark->saved[group]);
                if (parent) prior += __builtin_popcountll(mark->parent->saved[group]);
                group++;
            }
            s[j].past = group*64;
            s[j].end = index;
        }
    }
    return n;
}

static void compare_pages(struct machine *m, unsigned id, void *ctx) {
    struct page_slice *s = (struct page_slice *)ctx + id;
    struct savepoint *mark = m->mark, *parent = mark->parent;
    struct page_view *refs = mark->pages;
    size_t limit = s->past, next = 0, index = s->prior, at = s->first;
    size_t shared = 0, patches = 0;
    if (parent->packed) next = next_bit(parent->saved, s->low, limit, 0);
    for (size_t i = next_bit(mark->saved, s->low, limit, 0); i < limit;
         i = next_bit(mark->saved, i+1, limit, 0), at++) {
        struct page_view prev = {0};
        if (parent->packed) {
            while (next < i) {
                next = next_bit(parent->saved, next+1, limit, 0);
                index++;
            }
            if (next == i) {
                if (parent->pages) prev = page_at(parent, index);
                else prev.base = parent->ram + index*4096;
            }
        } else if (m->base < 0) prev.base = parent->ram + i*4096;
        const uint8_t *ram = m->ram + i*4096;
        if (prev.base && !memcmp(ram, prev.base, 4096)) {
            refs[at].base = prev.base;
        } else if (at > s->first && (mark->saved[(i-1)/64] & (1ull << ((i-1)%64))) &&
                   !memcmp(ram, ram-4096, 4096)) {
            struct page_view last = refs[at-1];
            if (last.base && (!last.mask || last.mask >= INLINE_WORD || last.patch)) refs[at] = last;
            else refs[at].base = &repeat_previous;
        } else {
            if (!prev.base) continue;
            uint64_t mask = differences(ram, prev.base);
            unsigned changed = __builtin_popcountll(mask);
            if (!mask || changed > PIECES/2) continue;
            if (mask == prev.mask && same_patch(&prev, ram)) refs[at] = prev;
            else {
                refs[at].base = prev.base;
                if (changed != 1 || !single_word(&refs[at], ram, mask)) {
                    refs[at].mask = mask;
                    patches += changed * PIECE_BYTES;
                }
            }
        }
        shared++;
    }
    s->shared = shared;
    s->patch_bytes = patches;
}

// A cumulative dirty log can cover the same large allocation at every
// level. Keep references only to our own bytes or an immutable ancestor.
// The stack is strictly LIFO, so no reference counting is needed.
static size_t share_packed(struct machine *m, size_t count) {
    struct savepoint *mark = m->mark;
    if (!mark->parent || count < 256) return count;
    mark->pages = calloc(count, sizeof *mark->pages);
    if (!mark->pages) return count;
    struct page_slice part[MAX_READERS];
    unsigned n = slices(m,count,part,1);
    bb_parallel_pages(m,n,compare_pages,part);
    size_t full = count;
    for (unsigned i = 0; i < n; i++) {
        full -= part[i].shared;
        mark->patch_bytes += part[i].patch_bytes;
    }
    if (full == count) {
        free(mark->pages);
        mark->pages = NULL;
        return count;
    }
    mark->index_count = mark->page_count = count;
    return full;
}

static void restore_view(uint8_t *ram, const struct page_view *page) {
    size_t start = 0;
    uint64_t bits = page->mask;
    const uint8_t *patch = NULL;
    if (bits >= INLINE_WORD) {
        size_t off = bits & 4095;
        if (off && memcmp(ram, page->base, off)) memcpy(ram, page->base, off);
        if (memcmp(ram+off,page->word,sizeof page->word)) memcpy(ram+off,page->word,sizeof page->word);
        start = off + sizeof page->word;
        bits = 0;
    } else patch = page->patch;
    for (; bits; bits &= bits-1) {
        size_t off = __builtin_ctzll(bits) * PIECE_BYTES;
        if (off > start && memcmp(ram+start, page->base+start, off-start))
            memcpy(ram+start, page->base+start, off-start);
        if (memcmp(ram+off, patch, PIECE_BYTES)) memcpy(ram+off, patch, PIECE_BYTES);
        patch += PIECE_BYTES;
        start = off + PIECE_BYTES;
    }
    if (start < 4096 && memcmp(ram+start, page->base+start, 4096-start))
        memcpy(ram+start, page->base+start, 4096-start);
}

static void restore_pages(struct machine *m, unsigned id, void *ctx) {
    struct page_slice *s = (struct page_slice *)ctx + id;
    const struct savepoint *mark = m->mark;
    size_t i = s->low, at = s->first;
    while ((i = next_bit(mark->saved, i, s->past, 0)) < s->past) {
        size_t end = next_bit(mark->saved, i, s->past, UINT64_MAX);
        if (end-i > s->end-at) { s->error = 1; return; }
        while (i < end) {
            struct page_view p = page_at(mark, at++);
            if (!p.base) { s->error = 1; return; }
            restore_view(m->ram + i*4096, &p);
            i++;
        }
    }
    s->error = at != s->end;
}

static int load_views(struct machine *m) {
    struct page_slice part[MAX_READERS];
    unsigned n = slices(m,m->mark->page_count,part,0);
    bb_parallel_pages(m,n,restore_pages,part);
    for (unsigned i = 0; i < n; i++) if (part[i].error) return -1;
    return 0;
}

static int save_views(struct machine *m) {
    struct savepoint *mark = m->mark;
    size_t limit = m->size / 4096, at = 0, pos = 0, i = 0, written = 0;
    const size_t full = mark->packed_bytes - ((mark->patch_bytes+4095) & ~(size_t)4095);
    while ((i = next_bit(mark->saved, i, limit, 0)) < limit) {
        size_t end = next_bit(mark->saved, i, limit, UINT64_MAX);
        if (end-i > mark->page_count-at) return -1;
        while (i < end) {
            struct page_view *p = mark->pages + at;
            if (!p->base) {
                // Consecutive private pages can use a single bulk copy.
                size_t start = pos, page = i;
                while (i < end && !mark->pages[at].base) {
                    if (pos >= full) return -1;
                    mark->pages[at++].base = mark->ram + pos;
                    pos += 4096;
                    i++;
                }
                bb_parallel_copy(m,mark->ram + start,page*4096,pos-start,4);
                continue;
            }
            if (p->base == &repeat_previous) {
                if (!at || !p[-1].base) return -1;
                *p = p[-1];
            } else if (p->mask && p->mask < INLINE_WORD && !p->patch) {
                p->patch = mark->ram + full + written;
                for (uint64_t bits = p->mask; bits; bits &= bits-1) {
                    if (mark->patch_bytes - written < PIECE_BYTES) return -1;
                    size_t off = __builtin_ctzll(bits) * PIECE_BYTES;
                    memcpy(mark->ram + full + written,m->ram+i*4096+off,PIECE_BYTES);
                    written += PIECE_BYTES;
                }
            }
            at++;
            i++;
        }
    }
    return at == mark->page_count && pos == full && written == mark->patch_bytes ? 0 : -1;
}

static int packed_copy(struct machine *m, int load) {
    struct savepoint *mark = m->mark;
    if (mark->pages) return load ? load_views(m) : save_views(m);
    size_t pages = m->size / 4096, pos = 0, i = 0;
    while ((i = next_bit(mark->saved, i, pages, 0)) < pages) {
        size_t end = next_bit(mark->saved, i, pages, UINT64_MAX);
        size_t bytes = (end - i)*4096;
        if (bytes > mark->packed_bytes - pos) return -1;
        uint8_t *ram = m->ram + i*4096;
        uint8_t *copy = mark->ram + pos;
        if (!load) bb_parallel_copy(m, copy, i*4096, bytes, 4);
        else if (!mark->untracked) memcpy(ram, copy, bytes);
        else {
            // Preserve clean file-backed text and avoid allocating fresh
            // private copies of a whole run for one changed guest page.
            for (size_t j = 0; j < bytes; j += 4096)
                if (memcmp(ram + j, copy + j, 4096)) memcpy(ram + j, copy + j, 4096);
        }
        i = end;
        pos += bytes;
    }
    return pos == mark->packed_bytes ? 0 : -1;
}

#ifdef MADV_POPULATE_WRITE
static uint64_t mark_time(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) return 0;
    return (uint64_t)t.tv_sec*1000000 + t.tv_nsec/1000;
}
#endif

// Probe one huge page at a time. If the allocator stalls, populate
// the rest on ordinary pages without changing the host's THP policy.
static void prepare_mark(struct machine *m, uint8_t *ram, size_t n) {
    size_t off = 0;
#ifdef MADV_POPULATE_WRITE
    const size_t block = 2*MIB;
    if (n >= block && m->huge) {
        if (m->mark_retry) m->mark_retry--;
        else if (!madvise(ram, n, MADV_HUGEPAGE)) {
            while (n-off >= block) {
                uint64_t start = mark_time();
                if (madvise(ram+off, block, MADV_POPULATE_WRITE)) break;
                off += block;
                if (mark_time()-start > 1200) {
                    m->mark_retry = 3;
                    break;
                }
            }
        }
    }
#endif
    if (off < n) {
        madvise(ram + off, n - off, MADV_NOHUGEPAGE);
        bb_prepare_copy(m, ram + off, n - off, 4);
    }
}

static int pack_mark(struct machine *m) {
    struct savepoint *mark = m->mark;
    if (mark->untracked) {
        if (resident_bits(m, mark->saved)) return -1;
    } else {
        if (bb_collect_dirty(m)) return -1;
        memcpy(mark->saved, m->dirty, m->size / (8 * 4096));
    }
    size_t pages = 0;
    for (size_t i = 0; i < m->size / (64 * 4096); i++)
        pages += __builtin_popcountll(mark->saved[i]);
    pages = share_packed(m, pages);
    if (!pages && !mark->patch_bytes) {
        compact_index(mark);
        return 0;
    }
    mark->packed_bytes = pages*4096 + ((mark->patch_bytes + 4095) & ~(size_t)4095);
    size_t n = mark->packed_bytes;
    mark->ram = n >= 2*MIB && m->huge && !m->mark_retry ? bb_aligned_ram(n, -1) :
        mmap(NULL, n, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (mark->ram == MAP_FAILED) return -1;
    prepare_mark(m, mark->ram, n);
    if (packed_copy(m, 0)) return -1;
    compact_index(mark);
    return 0;
}

static int unpack_mark(struct machine *m) {
    struct savepoint *mark = m->mark;
    // Each packed layer saves the cumulative dirty set relative to the
    // outer full-address mark (or the file). Its immediate parent may be
    // packed too. Only the outer mark is addressable by guest RAM offset.
    struct savepoint *base = mark->parent;
    while (base && base->packed) base = base->parent;
    size_t pages = m->size/4096;
    if (mark->untracked) {
        if (resident_bits(m, m->dirty)) return -1;
    } else if (bb_collect_dirty(m) || discard_new(m)) return -1;
    if (packed_copy(m, 1)) return -1;

    // Pages first written during the operation have to return to the
    // parent's bytes. Sparse slots have already reverted to zero above.
    // Temporarily remove the saved set from the union. A failed restore
    // always destroys the VM and never resumes a partially updated guest.
    for (size_t i = 0; i < pages/64; i++) m->dirty[i] &= ~mark->saved[i];
    size_t i = 0;
    while ((i = next_bit(m->dirty, i, pages, 0)) < pages) {
        size_t end = next_bit(m->dirty, i, pages, UINT64_MAX);
        size_t off = i*4096, bytes = (end-i)*4096;
        if (mark->untracked) {
            if (madvise(m->ram + off, bytes, MADV_DONTNEED)) return -1;
        } else if (base) {
            memcpy(m->ram + off, base->ram + off, bytes);
        } else if (copy_run(m, RESET_FROM_FILE, m->base, i, end)) return -1;
        i = end;
    }
    for (size_t j = 0; j < pages/64; j++) m->dirty[j] |= mark->saved[j];
    return 0;
}

void bb_unmark(struct machine *m) {
    if (!m->mark) return;
    struct savepoint *parent = m->mark->parent;
    bb_volume_forget(m, m->mark->drive);
    if (m->mark->ram != MAP_FAILED)
        munmap(m->mark->ram, m->mark->packed ? m->mark->packed_bytes : m->size);
    free(m->mark->pages);
    free(m->mark->groups);
    free(m->mark);
    m->mark = parent;
}

static int mark_cpu(struct machine *m) {
    if (state(m, &m->mark->cpu, 0)) return -1;
    if (extra_bytes(m)) memcpy(m->mark->extra_cpu, m->extra_cpu, extra_bytes(m));
    return 0;
}

int bb_mark(struct machine *m, int internal) {
    // One ordinary mark, bounded user layers and at most one temporary
    // operation above them. Temporary points never acquire tickets.
    if (m->mark && (!internal || (m->mark->packed &&
        (!m->depth || m->mark != m->levels[m->depth - 1].point)))) return -4;
    bb_end_series(m);
    int packed = internal && (m->base >= 0 || m->mark || (!m->seed_ram && bb_can_scan()));
    size_t bytes = packed || m->sparse ? m->size / (8 * 4096) : 0;
    struct savepoint *mark = calloc(1, sizeof *mark + bytes + extra_bytes(m));
    if (!mark) return -1;
    mark->extra_cpu = (struct cpu_state *)((uint8_t *)mark->saved + bytes);
    mark->ram = MAP_FAILED;
    mark->parent = m->mark;
    const struct disk_mark *prior = mark->parent ? mark->parent->drive : NULL;
    m->mark = mark;
    for (unsigned i = 0; i < m->drive_count; i++) mark->drive[i].fd = -1;
    int fresh = m->base < 0;
    if (packed) {
        mark->packed = 1;
        mark->untracked = fresh && !mark->parent;
        if (bb_volume_mark(m, mark->drive, prior) || mark_cpu(m) || pack_mark(m)) {
            bb_unmark(m);
            return -1;
        }
        return 0;
    }
    m->mark->ram = mmap(NULL, m->size, PROT_READ | PROT_WRITE,
        MAP_PRIVATE | (fresh ? MAP_ANONYMOUS : 0), m->base, fresh ? 0 : RAM_OFFSET);
    if (m->mark->ram == MAP_FAILED ||
        bb_volume_mark(m, mark->drive, prior) ||
        mark_cpu(m) ||
        copy_pages(m, SAVE_TO_MARK, -1, !fresh) ||
        (fresh && !mark->parent && bb_tracking(m, 1))) {
        bb_unmark(m);
        return -1;
    }
    return 0;
}

int bb_reset(struct machine *m) {
    m->free_known = 0;
    if (bb_volume_reset(m, m->mark ? m->mark->drive : NULL)) return -1;
    if (m->mark) {
        struct checkpoint s;
        memcpy(&s, &m->mark->cpu, header_size(m));
        if (extra_bytes(m)) memcpy(m->extra_cpu, m->mark->extra_cpu, extra_bytes(m));
        if ((m->mark->packed ? unpack_mark(m) : copy_pages(m, RESET_FROM_MARK, -1, 1)) || state(m, &s, 1)) return -1;
    } else if (m->owned) {
        bb_end_series(m);
        m->previous[0] = 0;
        if (bb_restore_owned(m)) return -1;
        if (bb_load_origin(m)) return -1;
    } else if (m->origin >= 0) {
        if (share_origin(m)) return -1;
    } else {
        m->late_us = 0; // a reused VM keeps sharing its checkpoint
        if (copy_pages(m, RESET_FROM_FILE, m->base, 1) || bb_load(m)) return -1;
    }
    if (bb_net_reset(m) || (!m->system && bb_reset_mail(m))) return -1;
    // A private disk that returned to a savepoint kept its mappings.
    if (!m->system && m->mark && m->drive_count && m->drive[0].fd < 0 && m->mark->drive[0].count)
        BB_GATE(m->box)->volume_hints = 1;
    m->reseed = 1;
    return 0;
}

// A fresh VM can save a series of independent durable files without
// write-protecting its memory between checkpoints. Only reuse ranges of
// the last successful save from this machine. Reopen by name so deleting
// that file never leaves its allocation pinned by the live VM.
enum { RAM_FULL, RAM_BACKING, RAM_PREVIOUS, RAM_TRACKED, RAM_CODE, RAM_BOOT };

// Tracking every write, including writes to sparse RAM, is useful when a
// large VM takes frequent checkpoints with little work between them. Keep
// it separate from marks, whose dirty set refers to a different baseline.
void bb_end_series(struct machine *m) {
    if (!m->rolling) return;
    m->rolling = 0;
    (void)bb_tracking(m, 0);
    memset(m->dirty, 0, m->size / (4096 * 8));
}

static int gather_series(struct machine *m) {
    for (unsigned i = 0; i < m->regions; i++) {
        const struct ram_span *s = &m->region[i];
        if (collect_slot(m, s->id, s->offset, s->size)) return -1;
    }
    return 0;
}

// Called only after a new capture takes ownership of m->previous. On
// failed saves, retain the previous file and the entire dirty union.
static void record_series(struct machine *m, int enable) {
    if (!enable || m->mark || m->base >= 0) {
        bb_end_series(m);
        return;
    }
    if (!m->rolling) {
        m->rolling = 1;
        if (bb_tracking(m, 2)) goto fail;
    }
    // Drain any earlier writes, including a failed attempt or a full save.
    // No vCPU or DMA can run between collection and re-protection.
    if (gather_series(m)) goto fail;
    if (m->manual_dirty) {
        for (unsigned i = 0; i < m->regions; i++) {
            const struct ram_span *s = &m->region[i];
            struct kvm_clear_dirty_log clear = {
                .slot = s->id, .num_pages = s->size / 4096,
                .dirty_bitmap = m->dirty + s->offset / (64 * 4096)
            };
            if (ioctl(m->vm, KVM_CLEAR_DIRTY_LOG, &clear)) goto fail;
        }
    }
    memset(m->dirty, 0, m->size / (4096 * 8));
    return;
fail:
    bb_end_series(m);
}

static int clone_ram(int src, int dst, size_t start, size_t past) {
    off_t offset = RAM_OFFSET + start*4096;
    struct file_clone_range region = {
        .src_fd = src, .src_offset = offset, .src_length = (past-start)*4096,
        .dest_offset = offset
    };
    return ioctl(dst, FICLONERANGE, &region);
}

static int write_map(struct machine *m, int fd, const unsigned char *map, size_t pages) {
    for (size_t i = 0; i < pages;) {
        if (!map[i]) { i++; continue; }
        size_t first = i++;
        while (i < pages && map[i]) i++;
        if (copy_run(m, SAVE_TO_FILE, fd, first, i)) return -1;
    }
    return 0;
}

// An exact comparison against a cold reflink can cost a complete disk read.
// Residency is only a cost estimate, never an equality test.
int bb_cold_source(int fd, const uint8_t *map, size_t pages, size_t limit) {
    uint8_t *base = mmap(NULL, pages * 4096, PROT_READ, MAP_PRIVATE, fd, RAM_OFFSET);
    if (base == MAP_FAILED) return 1;
    size_t cold = 0;
    uint8_t cache[8192];
    for (size_t i = 0; i < pages;) {
        while (i < pages && map[i] != BB_COMPARE) i++;
        size_t first = i;
        while (i < pages && map[i] == BB_COMPARE && i - first < sizeof cache) i++;
        if (i == first || mincore(base + first*4096, (i - first)*4096, cache)) break;
        for (size_t j = 0; j < i - first; j++) cold += !(cache[j] & 1);
        if (cold > limit / 4096) break;
    }
    munmap(base, pages * 4096);
    return cold > limit / 4096;
}

static int same_previous(struct machine *m, int src) {
    struct stat s;
    if (fstat(src, &s) || !S_ISREG(s.st_mode) || s.st_uid != geteuid() ||
        s.st_mode & 0077 || s.st_size != checkpoint_bytes(m)) return 0;
    struct bb_file_id id = bb_id(&s);
    return !memcmp(&m->saved_file, &id, sizeof id);
}

static int open_previous(struct machine *m) {
    if (!*m->previous) return -1;
    int src = bb_open_file(m->previous);
    if (src < 0 || same_previous(m, src)) return src;
    close(src);
    return -1;
}

// Takes ownership of the optional map from bb_save_shared.
static int reuse_ram(struct machine *m, int fd, int src, uint8_t *map) {
    size_t pages = m->size / 4096;
    if (m->rolling) {
        if (gather_series(m) || clone_ram(src, fd, 0, pages)) return -1;
        size_t at = 0;
        while ((at = next_bit(m->dirty, at, pages, 0)) < pages) {
            size_t end = next_bit(m->dirty, at, pages, UINT64_MAX);
            if (copy_run(m, SAVE_TO_FILE, fd, at, end)) return -1;
            at = end;
        }
        return RAM_TRACKED;
    }
    int rc = -1;
    uint8_t *base = MAP_FAILED;
    if (!map) {
        map = malloc(pages);
        if (!map || occupied(m, map, pages)) goto out;
        if (m->base < 0) bb_skip_free(m, map);
        if (m->base < 0 && m->size >= 96*MIB && bb_cold_source(src, map, pages, 32*MIB)) goto out;
    }
    base = mmap(NULL, m->size, PROT_READ, MAP_PRIVATE, src, RAM_OFFSET);
    if (base == MAP_FAILED) goto out;
    // On descendants, non-sparse dirty logs are cumulative since boot.
    // Clean pages are identical in both checkpoints. Never pull those
    // pages into the live VM just to compare them. Anonymous slots are
    // zero unless a page is currently resident or swapped.
    if (m->base >= 0) {
        for (unsigned i = 0; i < m->regions; i++) {
            const struct ram_span *s = &m->region[i];
            if (!s->sparse) continue;
            for (size_t j = s->offset/4096; j < (s->offset+s->size)/4096; j++)
                map[j] = (m->dirty[j/64] >> (j%64)) & 1;
        }
    }
    // Leave all holes unallocated. In particular a page that has been
    // reclaimed since the previous save cannot accidentally come back.
    size_t ranges = 0;
    for (size_t i = 0; i < pages;) {
        if (!map[i]) { i++; continue; }
        size_t first = i++;
        while (i < pages && map[i]) i++;
        if (++ranges > 4096 || clone_ram(src, fd, first, i)) goto out;
        for (size_t j = first; j < i; j++) {
            size_t off = j*4096;
            if (map[j] == BB_EQUAL ||
                (m->base >= 0 && !(m->dirty[j/64] & (1ull << (j%64)))) ||
                !memcmp(m->ram + off, base + off, 4096)) map[j] = 0;
        }
    }
    if (!write_map(m, fd, map, pages)) rc = RAM_PREVIOUS;
out:
    if (base != MAP_FAILED) munmap(base, m->size);
    free(map);
    return rc;
}

// On an initial save, share already-patched, immutable kernel text from
// a trusted local boot. Only equal, occupied pages may survive cloning.
static int reuse_code(struct machine *m, int fd) {
    size_t bytes;
    int src = bb_code_file(m, &bytes);
    if (src < 0) return -1;
    size_t pages = m->size / 4096, start = 2 * MIB;
    unsigned char *map = malloc(pages);
    uint8_t *code = mmap(NULL, bytes, PROT_READ, MAP_PRIVATE, src, 0);
    int rc = -1;
    if (!map || code == MAP_FAILED || bb_present(m, map, pages)) goto out;
    bb_skip_free(m, map);
    size_t same = 0;
    for (size_t i = 0; i < bytes; i += 4096) {
        size_t j = (start+i)/4096;
        if (!map[j]) goto out;
        if (!memcmp(m->ram + start+i, code+i, 4096)) {
            map[j] = 0;
            same += 4096;
        }
    }
    struct file_clone_range region = {
        .src_fd = src, .src_length = bytes, .dest_offset = RAM_OFFSET + start
    };
    if (m->size >= 96*MIB) {
        // The cloned code range is already populated. Even zeroes in
        // that range must overwrite mismatching kernel bytes.
        size_t past = (start + bytes) / 4096;
        skip_zero_runs(m, map, 0, start / 4096);
        skip_zero_runs(m, map, past, pages);
    }
    if (same >= bytes*3/4 && !ioctl(fd, FICLONERANGE, &region) &&
        !write_map(m, fd, map, pages)) rc = RAM_CODE;
out:
    if (code != MAP_FAILED) munmap(code, bytes);
    close(src);
    free(map);
    return rc;
}

static int save_ram(struct machine *m, int fd, int incremental, int durable, int *inherited) {
    // Sharing takes longer than writing to the page cache, and only pays when
    // the save waits for the disk. An earlier save can be the better source
    // for a VM that has changed a lot since its boot.
    if (incremental) {
        int src = open_previous(m);
        uint8_t *map = NULL;
        int rc = 0;
        if (durable && m->base < 0 && !m->rolling) {
            rc = bb_save_shared(m, fd, src, &map);
            if (rc > 0) rc = RAM_BOOT;
        }
        if (src >= 0) {
            if (!rc) {
                rc = reuse_ram(m, fd, src, map);
                // Some cloned pages were equal by construction. Check that the
                // source of those pages was still the same after the clone.
                if (rc > 0 && !same_previous(m, src)) rc = -1;
            }
            if (rc > 0 && inherited) *inherited = bb_inherit_hints(m, src, fd);
            close(src);
        }
        if (rc > 0) return rc;
        // A partial clone may already have populated some extents.
        if (rc < 0 && ftruncate(fd, 0)) return -1;
        m->saved_bytes = 0;
    }
    int cloned = 0;
    if (incremental && m->base >= 0) {
        cloned = !clone_ram(m->base, fd, 0, m->size / 4096);
        if (!cloned && ftruncate(fd, 0)) return -1;
    } else if (incremental) {
        if (reuse_code(m, fd) == RAM_CODE) return RAM_CODE;
        if (ftruncate(fd, 0)) return -1;
        m->saved_bytes = 0;
    }
    // Set the size first. XFS reserves space behind the end of a growing file
    // and would turn the gaps between our writes into stored zeroes.
    if (!cloned && ftruncate(fd, RAM_OFFSET + m->size)) return -1;
    if (copy_pages(m, SAVE_TO_FILE, fd, cloned)) return -1;
    if (cloned && inherited) *inherited = bb_inherit_hints(m, m->base, fd);
    return cloned ? RAM_BACKING : RAM_FULL;
}

static int can_layer(const struct machine *m) {
    return !extra_bytes(m) && bb_layer_ready(m);
}

int bb_can_layer(void) {
    return bb_active() && can_layer(bb_active());
}

static int write_image(struct machine *m, int fd, int incremental, const struct training *opt, int layered) {
    struct checkpoint s;
    memset(&s, 0, header_size(m));
    memcpy(s.magic, FORMAT, 8);
    s.recipe = m->recipe;
    s.ram = m->size;
    s.files = m->files;
    m->saved_bytes = 0;
    if (extra_bytes(m)) memset(m->extra_cpu, 0, extra_bytes(m));
    if (state(m, &s, 0)) return -1;
    if (layered && can_layer(m)) {
        int rc = bb_save_layer(m, fd);
        if (rc < 0) return -1;
        if (rc) {
            memcpy(s.magic, LAYER_FORMAT, 8);
            return pwrite(fd, &s, header_size(m), 0) == (ssize_t)header_size(m) ? RAM_FULL : -1;
        }
    }
    int inherited = 0;
    int method = m->seed_ram && fd == m->seed_ram ? RAM_FULL :
                 save_ram(m, fd, incremental, opt->durable, opt->length ? NULL : &inherited);
    if (method < 0 || inherited < 0 || ftruncate(fd, RAM_OFFSET + m->size) || bb_volume_copy(m, fd) ||
        (extra_bytes(m) && pwrite(fd, m->extra_cpu, extra_bytes(m), bb_image_size(m)) != (ssize_t)extra_bytes(m)) ||
        pwrite(fd, &s, header_size(m), 0) != (ssize_t)header_size(m)) return -1;
    // Cloning only the RAM region leaves the new header independent,
    // including the page hints and any unused space between records.
    if (inherited) return method;
    int rc = opt->length ? bb_train(m, fd, opt) : bb_observe_changes(m, fd);
    return rc ? rc : method;
}

int bb_save_template(struct machine *m, int fd, const struct training *opt, int layered) {
    return write_image(m, fd, 0, opt, layered);
}

// All vCPUs are stopped at an I/O boundary. No writable shared mapping
// may survive F_SEAL_WRITE. The source stays at the same host address,
// now a private branch of the exact image exported to the controller.
int bb_seal_live_ram(struct machine *m) {
    const struct training opt = {0};
    int fd = m->seed_ram;
    bb_end_series(m);
    if (write_image(m, fd, 0, &opt, 0) != RAM_FULL) return -1;
    if (mmap(m->ram, m->size, PROT_READ | PROT_WRITE,
             MAP_PRIVATE | MAP_FIXED, fd, RAM_OFFSET) != m->ram ||
        bb_seal(fd)) return -2;
    m->base = fd;
    m->seed_ram = 0;
    free(m->sample);
    m->sample = NULL;
    free(m->activity);
    m->activity = NULL;
    m->ahead = 0;
    m->template_base = 1;
    // A previous file can predate the seal by many writes. From here on
    // "clean" means identical to the seal, not to that older checkpoint.
    // Never use an older file to supply clean pages for an incremental save.
    m->previous[0] = 0;
    memset(m->dirty, 0, m->size / (4096 * 8));
    if (bb_tracking(m, 1)) return -2;
    return 0;
}

int bb_save(struct machine *m, const char *path, const struct training *opt, int incremental,
            const char *published, int track) {
    char tmp[] = "state/.building-XXXXXX";
    int fd = mkstemp(tmp);
    if (fd < 0) return -2;
    int rc = write_image(m, fd, incremental, opt, 0);
    int ok = rc >= 0 && (!opt->durable || !fdatasync(fd));
    struct stat saved;
    const char *reference = opt->durable ? path : published;
    int remember = ok && *reference && strlen(reference) < sizeof m->previous && !fstat(fd, &saved);
    if (close(fd) || !ok || renameat2(AT_FDCWD, tmp, AT_FDCWD, path, RENAME_NOREPLACE)) {
        int exists = ok && errno == EEXIST;
        unlink(tmp);
        return exists ? -3 : rc <= -5 ? rc : -2;
    }
    if (opt->durable) {
        int dir = open("state", O_DIRECTORY | O_RDONLY | O_CLOEXEC);
        if (dir < 0) return -2;
        int flush = fsync(dir);
        close(dir);
        if (flush) return -2;
    }
    // The controller may publish a staged file under this name later.
    // A pending/failed publication or a competing writer cannot match its
    // file identity. A subsequent save then takes the ordinary full path.
    if (remember) {
        m->saved_file = bb_id(&saved);
        strcpy(m->previous, reference);
        record_series(m, track);
    }
    return rc;
}

int bb_delete(const char *path) {
    return unlink(path);
}
