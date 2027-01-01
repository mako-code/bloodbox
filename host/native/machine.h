#pragma once
#include "wire.h"
#include "virtio.h"
#include "balloon.h"
#include "link.h"
#include "console.h"
#include "port.h"
#include <linux/kvm.h>
#include <stddef.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <time.h>

#define MIB (1024u * 1024u)
#define RAM_OFFSET 262144
#define HINT_OFFSET (RAM_OFFSET - 32768)
#define SHARE_OFFSET (HINT_OFFSET - 32768)
#define BB_CMDLINE_SIZE 2048
#define MAX_MIB BB_MAX_MIB
#define MAX_CPUS 32
#define BB_WIDE(m) ((m)->size > (16ull << 30))
#define BB_IOAPIC(m) ((m)->count <= 8 ? 8 : MAX_CPUS)
#define LOW_RAM ((size_t)BB_LOW_MIB * MIB)
#define HIGH_SLOT 4
#define VOLUME_SLOT 5
#define BB_GENID_GPA 0xd0005000ull

// Identity is captured from the opened file, never re-read by name at save
// time. A rebuild while a VM is running must not retag old RAM as new.
struct bb_file_id {
    uint64_t size, inode, device;
    struct timespec modified;
};
static inline struct bb_file_id bb_id(const struct stat *st) {
    return (struct bb_file_id){st->st_size, st->st_ino, st->st_dev, st->st_mtim};
}
struct bb_artifacts {
    struct bb_file_id image, project, kernel, initrd, volume;
};

struct training {
    const uint8_t *command;
    size_t length;
    uint32_t timeout;
    int durable;
    uint32_t op;
    int precise;
};

struct bb_vcpu {
    int fd, pending_io;
    struct kvm_run *run;
};

struct ram_span {
    size_t offset, size;
    unsigned id;
    int sparse;
};

struct disk_run {
    uint32_t first, past;   // half-open range in guest pages
    const uint8_t *saved;   // this mark's packed data or an immutable ancestor
};

struct disk_mark {
    int fd;
    uint8_t *data;
    struct disk_run *runs;
    size_t count, capacity;
    uint64_t bytes, shared;
};

struct ram_run { size_t offset, size; };

struct bb_drive {
    uint8_t *data;
    int fd;            // unlinked working file, -1 for MAP_PRIVATE
    int origin;        // read-only named volume, -1 for embedded bytes
    off_t origin_offset; // nonzero when retaining an embedded disk after reset
    size_t size;
    off_t offset;      // location in a VM checkpoint, after RAM
};

// A stack belongs to the controller, never to a transferred VM image.
#define BB_SAVEPOINTS 16
// A partly used 2 MiB block, its resident pages at the last look, and how
// many pages to prepare when it grows again.
#define MAX_THINS 32
struct growth {
    uint16_t block, ahead;
    int half; // holds enough data to fill the rest for a longer command
    uint64_t seen[8];
};

struct machine {
    uint64_t instance; // local creation number, never copied into checkpoints
    struct ram_span region[6];
    unsigned regions;
    size_t sparse, code_start, code_end;
    int vm, base;
    int seed_ram; // positive only while preparing a sealable RAM image
    int origin; // checkpoint already copied into anonymous RAM, or -1
    int boot; // the saved boot state that this VM comes from, or -1
    struct bb_file_id boot_id;
    char boot_name[256];
    struct bb_layer *layer; // which pages origin leaves to boot, or NULL
    struct bb_share *share; // the same for a snapshot, only during its copy
    struct bb_drive drive[BB_VIRT_DEVICES];
    unsigned drive_count;
    unsigned count;
    struct bb_vcpu cpu[MAX_CPUS];
    size_t run_size, size;
    uint8_t *ram, *disk, *project;
    struct mailbox *box;
    struct savepoint *mark;
    struct {
        struct savepoint *point;
        uint32_t ticket;
    } levels[BB_SAVEPOINTS];
    unsigned depth;
    struct bb_artifacts files;
    uint64_t *dirty;
    uint64_t *private_blocks; // one bit per 2 MiB touched by prepare_writes
    int reconcile_private;
    struct cpu_state *extra_cpu;
    int reseed, prefetch, terminal, engine, training, tracing, recipe, huge, refresh_ram, torn;
    unsigned mark_retry;
    int rolling, manual_dirty;
    int wall_clock, khz;
    uint64_t idle_ns, idle_ticks, suspended_ns;
    uint32_t hinted, tuned, observed, shared_kib, direct_hint_kib;
    uint8_t *sample;
    // RAM read-ahead. Sampling has no role in dirty tracking.
    uint16_t *activity;
    int ram_readahead;
    // Restored RAM that later commands may still have to map page by page.
    int warm;
    uint32_t late_us; // when to replace shared RAM by a copy, 0 for never
    size_t warmed;
    uint64_t *extents; // saved pages of a checkpoint with late_us
    unsigned thins; // blocks in small pages, which bb_follow_growth fills
    struct growth thin[MAX_THINS];
    unsigned partial_faults; // faults before filling partly used blocks, 0 to skip
    int owned; // RAM was replaced by a copy, and origin and extents describe it
    struct ram_run *blank; // free pages that the template left out
    unsigned blanks;
    // Keep free pages in the next report. The mailbox has a current map.
    int report_only, free_known;
    unsigned ahead; // blocks to prepare at once, 0 for the start value
    uint64_t scans, readahead_kib, readahead_us;
    uint64_t setup_us, hint_us, saved_bytes;
    uint64_t launch_hint_us;
    uint32_t launch_hint_kib, launch_hints;
    int first_program;
    struct bb_file_id saved_file;
    char previous[262];
    int compat, system, direct, template_base;
    uint32_t console_limit;
    int console_feed;
    unsigned tx_irqs;
    const uint8_t *console_marker;
    size_t console_marker_len;
    int hvc;
    struct bb_virtio console_q[2];
    struct bb_uart uart;
    struct bb_port port;
    struct bb_port_io *port_io;
    unsigned side;
    struct bb_net net;
    struct bb_balloon balloon;
    char bzimage[96], initramfs[96];
    struct bb_virtio devices[BB_VIRT_DEVICES];
    char *system_cmd;
};
static inline const char *bb_kernel(struct machine *m) {
    if (*m->bzimage) return m->bzimage;
    if (m->system) return "build/vmlinux-system";
    if (m->engine) return "build/vmlinux-containers";
    if (m->direct)
        return m->side || m->files.volume.size || m->count > 1 ?
            "build/vmlinux-direct-smp" : "build/vmlinux-direct";
    if (m->side) return "build/vmlinux-link";
    if (m->files.volume.size) return "build/vmlinux-storage";
    return m->count > 1 ? "build/vmlinux-smp" : "build/vmlinux";
}
static inline const char *bb_initrd(struct machine *m) {
    if (m->system && !*m->initramfs) return NULL;
    if (m->compat) return m->initramfs;
    return m->engine ? "build/initrd-containers" : "build/initrd";
}
uint64_t bb_acpi(struct machine *m);
int bb_burst_setup(unsigned count);
int bb_burst_mode(int enabled);
struct bb_metrics {
    uint64_t instance, elapsed_us, cpu_us;
    uint64_t cpu[10], mmu[4];
};
int bb_counters(const struct machine *m, struct bb_metrics *out);
int bb_tsc_offset(int fd, uint64_t *offset, int load);
int bb_clock_anchor(struct machine *m, struct kvm_clock_data *clock, int load, uint64_t *anchor);
void bb_clock_stop(struct machine *m);
int bb_clock_resume(struct machine *m);
int bb_new_generation(struct machine *m, int notify);
int bb_save(struct machine *m, const char *path, const struct training *opt, int incremental,
            const char *published, int track);
void bb_end_series(struct machine *m);
int bb_code_file(struct machine *m, size_t *bytes);
int bb_volume_start(struct machine *m, const char *path, const char *extra);
int bb_volume_prepare(struct machine *m);
int bb_volume_adopt(struct machine *m, struct machine *previous);
void bb_volume_close(struct machine *m);
int bb_volume_copy(struct machine *m, int destination);
off_t bb_image_size(struct machine *m);
int bb_volume_mark(struct machine *m, struct disk_mark *mark, const struct disk_mark *parent);
void bb_volume_forget(struct machine *m, struct disk_mark *mark);
int bb_volume_reset(struct machine *m, const struct disk_mark *mark);
uint64_t *bb_private_pages(uint8_t *base, size_t size);
int bb_volume_publish(struct machine *m, unsigned index, const char *path);
int bb_load(struct machine *m);
int bb_recipe(int fd);
size_t bb_checkpoint_data(int fd, size_t ram, size_t limit, uint64_t *extents);
int bb_cold_source(int fd, const uint8_t *map, size_t pages, size_t limit);
int bb_copy_origin(struct machine *m, int fresh);
int bb_load_origin(struct machine *m);
void bb_skip_free(const struct machine *m, uint8_t *map);
void bb_keep_boot(struct machine *m, int fd, const char *name);
int bb_layer_ready(const struct machine *m);
int bb_save_layer(struct machine *m, int fd);
// A previous-save map has one byte per page: absent, compare, or already equal.
enum { BB_ABSENT, BB_COMPARE, BB_EQUAL };
int bb_save_shared(struct machine *m, int fd, int previous, uint8_t **map);
void bb_open_share(struct machine *m);
int bb_close_share(struct machine *m);
int bb_add_layer(struct machine *m, int fd, const char *name);
int bb_check_layer(const struct machine *m);
int bb_read_saved(const struct machine *m, uint8_t *to, size_t offset, size_t bytes);
int bb_layered(int fd);
int bb_checkpoint_setup(struct machine *m);
int bb_embedded_volume(struct machine *m);
int bb_mark(struct machine *m, int internal);
uint64_t bb_level_bytes(struct machine *m, unsigned kind);
void bb_unmark(struct machine *m);
int bb_reset(struct machine *m);
void bb_flag_pages(uint64_t *bits, size_t first, size_t past);
int bb_can_scan(void);
int bb_reset_mail(struct machine *m);
int bb_scan(struct machine *m, const struct ram_span *s);
uint8_t *bb_aligned_ram(size_t bytes, int fd);
int bb_map_ram(struct machine *m, int large);
int bb_own_ram(struct machine *m);
int bb_restore_owned(struct machine *m);
void bb_note_growth(struct machine *m);
void bb_follow_growth(struct machine *m);
void bb_fill_halves(struct machine *m);
int bb_find_blanks(struct machine *m);
const uint64_t *bb_free_map(const struct machine *m);
void bb_discard_free(struct machine *m);
int bb_trim_zeros(void);
void bb_refresh_ram(struct machine *m);
int bb_tracking(struct machine *m, int enabled);
int bb_channel(int *seed);
int bb_rpc_open(void);
int bb_take_template(void);
int bb_keep_template(int fd);
int bb_take_seed_ram(void);
int bb_seal_live_ram(struct machine *m);
int bb_export(struct machine *m, const struct training *opt, int layered);
int bb_received_file(char opcode, int sealed, uint64_t *size);
int bb_seal(int fd);
int bb_call(uint32_t op, const uint8_t *arg, size_t arg_len,
            const uint8_t *data, size_t size, uint32_t ms, uint32_t limit,
            uint64_t offset, struct result *res, uint8_t *out, size_t capacity);
void bb_stop(void);
int bb_save_template(struct machine *m, int fd, const struct training *opt, int layered);
int bb_train(struct machine *m, int fd, const struct training *opt);
int bb_collect_dirty(struct machine *m);
int bb_record_hints(struct machine *m, int fd);
int bb_inherit_hints(struct machine *m, int source, int destination);
int bb_import_plan(int fd, int seed);
int bb_write_plan(struct machine *m, int fd);
void bb_sample_ram(struct machine *m);
int bb_observe_changes(struct machine *m, int fd);
void bb_refine_trace(struct machine *m);
int bb_planned(void);
int bb_attend(struct machine *m);
int bb_cancelled(void);
int bb_trained(struct machine *m, const char *profile);
void bb_apply_hints(struct machine *m, const char *profile);
int bb_build_profile(struct machine *m, const char *path, const struct training *opt);
// The running session, kvm.c.
struct machine *bb_active(void);
int bb_interrupted(void); // the client or the deadline wants the vCPU to stop
int bb_page_policy(void); // -1 small, 0 automatic, 1 huge
static inline uint64_t bb_microseconds(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) return 0;
    return (uint64_t)ts.tv_sec * 1000000 + ts.tv_nsec / 1000;
}
// Memory work while the guest runs, warm.c. A checkpoint from LATE_MINIMUM to
// LATE_LIMIT is copied once a command has run for bb_late_copy() microseconds.
// Mapping a smaller one in bulk is about as fast and saves memory.
#define LATE_LIMIT (1024 * MIB)
#define LATE_MINIMUM (96 * MIB)
// The largest checkpoint to copy into huge pages before a VM starts.
#define BB_EAGER_LIMIT LATE_MINIMUM
uint32_t bb_late_copy(size_t bytes);
void bb_sampler_init(void);
int bb_sampler_ready(void);
int bb_sampler_due(void);
void bb_sampler_tick(struct machine *m);
void bb_sampler_begin(struct machine *m, int program, int starts, int quick);
void bb_sampler_end(struct machine *m);
void bb_watch_launch(struct machine *m, int program);
void bb_boot_hints(struct machine *m);
uint64_t bb_prefetch(struct machine *m, unsigned id, uint64_t gpa, uint64_t size);
uint64_t bb_parallel_prefetch(struct machine *m, uint64_t gpa, uint64_t size, unsigned limit);
uint64_t bb_parallel_populate(struct machine *m, uint64_t offset, uint64_t size, unsigned limit);
void bb_parallel_copy(struct machine *m, uint8_t *dest, size_t offset, size_t size, unsigned limit);
void bb_prepare_copy(struct machine *m, uint8_t *dest, size_t size, unsigned limit);
typedef void (*bb_page_job)(struct machine *, unsigned worker, void *context);
void bb_parallel_pages(struct machine *m, unsigned readers, bb_page_job job, void *context);
int bb_boot(struct machine *m, const char *cmdline);
int bb_guard(unsigned count, int kvm);
void bb_helpers(void);
int bb_all_helpers(void);
int bb_spread(size_t items, int (*work)(void *arg, size_t item), void *arg);
int bb_workers(unsigned count);
void bb_resume_workers(struct machine *m);
int bb_pause_workers(void);
int bb_hold_workers(void);
void bb_release_workers(void);
void bb_hold_point(void);
int bb_stopping(void);
int bb_run(struct machine *m, unsigned id);
int bb_cpuid(struct machine *m, unsigned id, int kvm);
void bb_mp_table(struct machine *m);
int bb_present(const struct machine *m, uint8_t *map, size_t pages);
int bb_direct_pages(const struct machine *m, uint64_t *bits);
int bb_open_file(const char *path);
