/* bloodbox VMM internals. One process hosts exactly one VM (a Hypervisor.framework rule). */
#pragma once
#include <pthread.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <sys/uio.h>

#define RAM_BASE 0x80000000ull
#define GICD_BASE 0x08000000ull
#define GICR_BASE 0x10000000ull
#define UART_BASE 0x09000000ull
#define VIO_BASE 0x0a000000ull
#define VIO_STRIDE 0x1000ull
#define VIO_SPI 16 /* first device SPI, i.e. INTID 48 */
#define MAX_CPUS 8
#define MAX_DEVS 4
#define MAX_QUEUES 6
#define QUEUE_SIZE 64
#define HOST_PAGE 16384ull

struct vq { uint32_t num, ready; uint64_t desc, avail, used; uint16_t last, pad[3]; };
/* Plain data: written verbatim into snapshots. */
struct vdev {
    uint32_t id, irq, status, isr, feat_sel, drv_sel, qsel, nq;
    uint64_t features, drv_features, capacity;
    uint32_t read_only, port_open; /* port_open: the agent has opened its end */
    struct vq q[MAX_QUEUES];
};

struct vm_config {
    const char *kernel, *initrd, *cmdline;
    uint64_t mem;
    int cpus;
    int disk_fd[2]; /* -1 when absent */
    bool disk_ro[2];
    bool durable;   /* honour guest flushes; pointless for disposable disks */
    bool console;
    bool lockdown;  /* sandbox this process; off only while writing a snapshot */
    const char *sandbox; /* file that keeps the compiled sandbox, or NULL */
};

struct vm {
    struct vm_config cfg;
    uint8_t *ram;
    struct vdev dev[MAX_DEVS]; /* 0 console, 1.. disks, last balloon */
    int ndev;
    pthread_mutex_t mu;
    pthread_cond_t rx_cv, tx_cv;
    uint8_t *tx; size_t tx_len, tx_cap; /* bytes received from the guest agent */
    bool dead; const char *why;
    uint64_t exits;
};
extern struct vm vm;

/* vm.c */
void vm_boot(const struct vm_config *c);
/* A paused VM kept in this process: device and CPU state, and RAM shared copy-on-write with the running VM. */
struct cow_map;
struct vm_image { bool level; void *state, *raw; size_t len; uint8_t *ram; uint64_t mem, window; uint8_t *from_file; struct cow_map *disk; };
void vm_restore(const struct vm_config *c, int state_fd, int ram_fd, const int *disk_files, int n, size_t extra); /* extra: bytes at the end of the state file that are not ours */
void vm_rewind(const struct vm_config *c, struct vm_image *m); /* a level is used up by this, and only the newest one is possible */
const char *vm_check(int state_fd); /* NULL when the state can be restored here, else why not */
void vm_start(void);
void vm_sealed(void); /* returns once the process sandbox is active */
bool vm_pause(void);  /* parks every vCPU with its registers saved */
void vm_resume(void);
void vm_teardown(bool keep_ram); /* paused VM: destroy it, ready for vm_restore, or with its RAM for vm_rewind to a level */
int vm_save(int state_fd, int ram_fd, const uint8_t *map, size_t map_len, bool exact); /* paused VM: 0 or an errno, and the VM can be resumed either way */
enum { AS_MARK, AS_LEVEL, AS_ATTEMPT };
int vm_keep(struct vm_image *m, int as); /* the same, in memory. AS_ATTEMPT: a level for one command. A level is kept as the newest of the stack in undo.c, with only the pages that change */
void vm_drop(struct vm_image *m); /* what has changed since stays. Of levels only the newest one */
void vm_die(const char *why);
void *gpa(uint64_t addr, uint64_t len); /* NULL when outside guest RAM */
void *gpa_w(uint64_t addr, uint64_t len); /* the same, to write there */
uint64_t ram_chunk(void); /* RAM consists of mappings of this size */
void ram_fresh(uint64_t off); /* no VM: an untouched chunk instead of this one */
void irq_set(uint32_t spi, bool level);
void ram_release(uint64_t addr, uint64_t len); /* give free guest pages back to macOS */

/* undo.c */
#define UNDO_LEVELS 17
bool undo_push(bool at_once);
void undo_commit(void);
void undo_rollback(void);
bool undo_fault(uint64_t addr);
void undo_host(const void *p, uint64_t len);
void undo_release(uint64_t off, uint64_t len, bool file);
uint64_t undo_access(void);
bool undo_idle(void); /* a little work that saves memory. Returns whether there is more */
uint64_t undo_bytes(void);

/* virtio.c */
void vio_init(void);
uint64_t vio_read(struct vdev *d, uint64_t off, int size);
void vio_write(struct vdev *d, uint64_t off, uint64_t v);
bool chan_send(const void *p, size_t n);
bool chan_recv(void *p, size_t n, uint64_t deadline_ns);

/* cow.c */
#define COW_FILES 4 /* that one snapshot may consist of */
int disk_rw(int fd, struct iovec *v, int n, uint64_t off, bool wr);
bool cow_on(void);
void cow_open(int fd); /* start copy-on-write with this empty private file */
void cow_reset(uint64_t bytes);
int cow_rw(const struct iovec *v, int n, uint64_t off, uint64_t bytes, bool wr);
struct cow_map *cow_keep(void);
bool cow_use(const struct cow_map *m);
void cow_drop(struct cow_map *m);
bool cow_plan(int clone[COW_FILES], int *n);
int cow_export(int n, int fd, uint8_t **out, size_t *len);
struct cow_holes *cow_holes(int n, const int *fd);
int cow_cut(struct cow_holes *o, const int *fd); /* needs no lock. Frees o */
void cow_same(bool on);
uint64_t cow_past(void);
void cow_switch(int fd);
bool cow_room(int n);
int cow_import(const uint8_t *p, size_t len, const int *fd, int n);
void cow_stats(uint64_t *file, uint64_t *used, int *stores);

/* broker.c */
#define CK_NAME 49
#define CK_FDS (3 + COW_FILES)
enum { CK_SCRATCH = 1, CK_CREATE, CK_COMMIT, CK_ABORT, CK_OPEN, CK_DELETE, CK_TEMPLATE, CK_SEND };
bool ck_name_ok(const char *s);
int ck_scratch(const char *home); /* an empty file without a name, or -1 */
int ck_open(const char *home, const char *image, const char *name, int fd[CK_FDS], int *n); /* state, ram, base disk, block files */
int ck_delete(const char *home, const char *image, const char *name);
void broker_start(const char *home, const char *image, int controller, const int *not_ours, int n); /* controller: a socket for templates, or -1 */
int ck_receive(int controller, int fd[CK_FDS]);
int broker_call(uint32_t op, const char *name, const int *in, int nin, int *out, int *nout);

/* fdt.c */
size_t fdt_build(uint8_t *out, size_t cap, const struct vm_config *c, uint64_t initrd, uint64_t initrd_len, int ndev);

/* util */
__attribute__((noreturn, format(printf, 1, 2))) void fatal(const char *fmt, ...);
uint64_t now_ns(void);
