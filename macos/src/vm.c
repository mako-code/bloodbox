/* Machine model on Hypervisor.framework: RAM, in-kernel GICv3, vCPU threads, PSCI, snapshots. */
#include "vmm.h"
#include <Hypervisor/Hypervisor.h>
#include "proto.h"
#include <dispatch/dispatch.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <mach/mach_time.h>
#include <mach/mach.h>
#include <mach/mach_vm.h>
#include <mach/vm_statistics.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <unistd.h>

struct vm vm = {.mu = PTHREAD_MUTEX_INITIALIZER, .rx_cv = PTHREAD_COND_INITIALIZER, .tx_cv = PTHREAD_COND_INITIALIZER};

#define HV(x) do { hv_return_t r_ = (x); if (r_ != HV_SUCCESS) fatal("%s failed: 0x%x", #x, (unsigned)r_); } while (0)

/* EL1 state that matters to Linux with one timer and no debugger attached to the guest. */
static const hv_sys_reg_t sysregs[] = {
    HV_SYS_REG_SCTLR_EL1, HV_SYS_REG_ACTLR_EL1, HV_SYS_REG_CPACR_EL1, HV_SYS_REG_TTBR0_EL1, HV_SYS_REG_TTBR1_EL1, HV_SYS_REG_TCR_EL1,
    HV_SYS_REG_APIAKEYLO_EL1, HV_SYS_REG_APIAKEYHI_EL1, HV_SYS_REG_APIBKEYLO_EL1, HV_SYS_REG_APIBKEYHI_EL1,
    HV_SYS_REG_APDAKEYLO_EL1, HV_SYS_REG_APDAKEYHI_EL1, HV_SYS_REG_APDBKEYLO_EL1, HV_SYS_REG_APDBKEYHI_EL1,
    HV_SYS_REG_APGAKEYLO_EL1, HV_SYS_REG_APGAKEYHI_EL1, HV_SYS_REG_SPSR_EL1, HV_SYS_REG_ELR_EL1, HV_SYS_REG_SP_EL0, HV_SYS_REG_SP_EL1,
    HV_SYS_REG_AFSR0_EL1, HV_SYS_REG_AFSR1_EL1, HV_SYS_REG_ESR_EL1, HV_SYS_REG_FAR_EL1, HV_SYS_REG_PAR_EL1, HV_SYS_REG_MAIR_EL1,
    HV_SYS_REG_AMAIR_EL1, HV_SYS_REG_VBAR_EL1, HV_SYS_REG_CONTEXTIDR_EL1, HV_SYS_REG_TPIDR_EL1, HV_SYS_REG_CNTKCTL_EL1,
    HV_SYS_REG_CSSELR_EL1, HV_SYS_REG_TPIDR_EL0, HV_SYS_REG_TPIDRRO_EL0, HV_SYS_REG_MDSCR_EL1,
    HV_SYS_REG_CNTV_CVAL_EL0, HV_SYS_REG_CNTV_CTL_EL0,
};
static const hv_gic_icc_reg_t iccregs[] = {
    HV_GIC_ICC_REG_SRE_EL1, HV_GIC_ICC_REG_CTLR_EL1, HV_GIC_ICC_REG_PMR_EL1, HV_GIC_ICC_REG_BPR0_EL1, HV_GIC_ICC_REG_BPR1_EL1,
    HV_GIC_ICC_REG_AP0R0_EL1, HV_GIC_ICC_REG_AP1R0_EL1, HV_GIC_ICC_REG_IGRPEN0_EL1, HV_GIC_ICC_REG_IGRPEN1_EL1,
};
/* The interrupts of one vCPU (software and timer), readable by its own thread. Enable, pending and active bits have a
 * register to set and one to clear them, so each is written as "clear all", then "set these". */
static const hv_gic_redistributor_reg_t gicr[] = {
    HV_GIC_REDISTRIBUTOR_REG_GICR_IGROUPR0, HV_GIC_REDISTRIBUTOR_REG_GICR_IPRIORITYR0, HV_GIC_REDISTRIBUTOR_REG_GICR_IPRIORITYR1,
    HV_GIC_REDISTRIBUTOR_REG_GICR_IPRIORITYR2, HV_GIC_REDISTRIBUTOR_REG_GICR_IPRIORITYR3, HV_GIC_REDISTRIBUTOR_REG_GICR_IPRIORITYR4,
    HV_GIC_REDISTRIBUTOR_REG_GICR_IPRIORITYR5, HV_GIC_REDISTRIBUTOR_REG_GICR_IPRIORITYR6, HV_GIC_REDISTRIBUTOR_REG_GICR_IPRIORITYR7,
    HV_GIC_REDISTRIBUTOR_REG_GICR_ICFGR1,
};
#define NGICR (sizeof gicr / sizeof *gicr)
struct gic_bits { uint64_t enabled, pending, active; };
#define TIMER (1ull << 27) /* reads as pending while the virtual timer signals, which it goes on doing after a restore */
/* The same for the interrupts of our devices, INTID 48 to 63: the third to fourth byte of register 1 of each kind. */
struct gic_spis { uint64_t ctlr, group, prio[4], cfg, route[MAX_DEVS]; struct gic_bits b; };
#define SPI_MASK 0xffff0000u
#define NSYS (sizeof sysregs / sizeof *sysregs)
#define NICC (sizeof iccregs / sizeof *iccregs)

struct cpu_state {
    uint64_t on, x[31], pc, fpcr, fpsr, cpsr, sys[NSYS], icc[NICC], vct, gicr[NGICR];
    struct gic_bits gic;
    hv_simd_fp_uchar16_t q[32];
};
#define MAX_CHUNKS 8192 /* 32 GiB in 4 MiB chunks */
struct snap_header {
    char magic[8], host[64];
    uint64_t mem, cpus, ndev, gic_size, cpu_size, proto, cow_len;
    uint64_t gic_partial; /* 0: the GIC state is exact. Else it is to be completed from spis and cpu_state, and is 1: from an earlier moment, 2: a struct gic_rest */
    struct gic_spis spis;
    uint8_t chunks[MAX_CHUNKS / 8]; /* which chunks have data in the ram file */
    struct vdev dev[MAX_DEVS];
};
#define SNAP_MAGIC "BBSNAP5"

static struct {
    pthread_t th;
    hv_vcpu_t id;
    hv_vcpu_exit_t *exit;
    bool ready;
    int on; /* PSCI power state */
    uint64_t entry, ctx;
    pthread_cond_t cv;
    struct cpu_state st;
} cpu[MAX_CPUS];
static pthread_mutex_t cpu_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t cpu_cv = PTHREAD_COND_INITIALIZER;
static int created, halted, parked;
static bool go, restoring, gic_partial;
static int loaded; /* vCPUs that are ready to run */
static volatile bool pausing;
static bool stopping;

void *gpa(uint64_t a, uint64_t len)
{
    if (a < RAM_BASE || a - RAM_BASE > vm.cfg.mem || len > vm.cfg.mem - (a - RAM_BASE)) return NULL;
    return vm.ram + (a - RAM_BASE);
}
void *gpa_w(uint64_t a, uint64_t len) { void *p = gpa(a, len); if (p) undo_host(p, len); return p; }
static pthread_t seal_th;
/* A guest escape lands in a process that cannot open files, use the network, start programs or look up system services. */
#define PROFILE "(version 1)(deny default)(allow sysctl-read)"
/* The two halves of sandbox_init, which are not in sandbox.h. Compiling these few words takes 4 ms, all the rest nothing, so the result is
 * kept in a file next to the images and as well protected as this program itself. It is only used with the macOS that it was made by. */
struct sandbox { char *builtin; const void *code; size_t len; };
struct sandbox *sandbox_compile_string(const char *profile, void *params, char **err);
int sandbox_apply(const struct sandbox *s);
struct sandbox_file { char made_by[24], profile[64]; uint64_t len; uint8_t code[4096]; };
static void sandbox_key(struct sandbox_file *f)
{
    size_t n = sizeof f->made_by - 1;
    sysctlbyname("kern.osversion", f->made_by, &n, NULL, 0);
    memcpy(f->profile, PROFILE, sizeof PROFILE);
}
static void sandbox_works(void)
{
    int fd = open("/", O_RDONLY | O_CLOEXEC);
    if (fd >= 0) fatal("sandbox: not in force");
}
static bool sandbox_saved(void)
{
    struct sandbox_file f, want = {0};
    struct stat s;
    if (!vm.cfg.sandbox) return false;
    int fd = open(vm.cfg.sandbox, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) return false;
    ssize_t n = fstat(fd, &s) || !S_ISREG(s.st_mode) || s.st_uid != geteuid() || (s.st_mode & 022) ? 0 : pread(fd, &f, sizeof f, 0);
    close(fd);
    sandbox_key(&want);
    if (n < (ssize_t)offsetof(struct sandbox_file, code) || memcmp(&f, &want, offsetof(struct sandbox_file, len)) || !f.len || f.len != (uint64_t)n - offsetof(struct sandbox_file, code)) return false;
    return !sandbox_apply(&(struct sandbox){NULL, f.code, f.len});
}
static void sandbox_save(const struct sandbox *s) /* without it the next VM only starts later */
{
    struct sandbox_file f = {.len = s->len};
    char tmp[PATH_MAX];
    if (!vm.cfg.sandbox || s->builtin || s->len > sizeof f.code) return;
    sandbox_key(&f);
    memcpy(f.code, s->code, s->len);
    size_t n = offsetof(struct sandbox_file, code) + s->len;
    snprintf(tmp, sizeof tmp, "%.*s/tmp/ck.%d.%08x", (int)(strrchr(vm.cfg.sandbox, '/') - vm.cfg.sandbox), vm.cfg.sandbox, getpid(), arc4random()); /* the helper removes it after a crash */
    int fd = open(tmp, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0) return;
    bool ok = write(fd, &f, n) == (ssize_t)n && !fsync(fd);
    close(fd);
    if (!ok || rename(tmp, vm.cfg.sandbox)) unlink(tmp);
}
static void *seal_main(void *unused)
{
    char *err = NULL;
    pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
    struct sandbox *s = sandbox_compile_string(PROFILE, NULL, &err);
    if (!s) fatal("sandbox: %s", err ? err : "failed");
    sandbox_save(s);
    if (sandbox_apply(s)) fatal("sandbox: %s", strerror(errno));
    sandbox_works();
    return unused;
}
/* Call once every file is open. A sandbox that has to be compiled is so on its own thread while the machine is set up and
 * the trusted kernel boots; vm_sealed() joins it before the guest receives any user input, or before a restored guest runs at all. */
static void seal_begin(void)
{
    if (!vm.cfg.lockdown) return;
    if (sandbox_saved()) sandbox_works();
    else if (pthread_create(&seal_th, NULL, seal_main, NULL)) fatal("cannot create sandbox thread");
}
void vm_sealed(void) { if (seal_th && pthread_join(seal_th, NULL)) fatal("sandbox thread"); seal_th = NULL; }

/* Guest RAM is a row of separately created mappings. macOS frees the pages of a memory object only with
 * the whole object, and the hypervisor holds a reference to each object it maps, so unmapping or
 * madvising part of one big mapping changes the accounting (phys_footprint) but returns nothing. */
static uint64_t chunk_size(void) { return vm.cfg.mem <= 512ull << 20 ? 2ull << 20 : 4ull << 20; }
static void ram_map(uint64_t off, uint64_t n, int fd)
{
    int flags = MAP_PRIVATE | MAP_FIXED | (fd < 0 ? MAP_ANON : 0);
    /* alternating tags keep the kernel from merging neighbours into one object */
    if (mmap(vm.ram + off, n, PROT_READ | PROT_WRITE, flags, fd < 0 ? (int)VM_MAKE_TAG(240u + (unsigned)(off / chunk_size() & 1)) : fd, fd < 0 ? 0 : (off_t)off) != vm.ram + off)
        fatal("cannot map guest memory: %s", strerror(errno));
}
static uint64_t chunk_len(uint64_t off) { return vm.cfg.mem - off < chunk_size() ? vm.cfg.mem - off : chunk_size(); }
static bool file_backed[MAX_CHUNKS]; /* a private file mapping: untouched pages are not zero */
static void *ram_raw;
uint64_t ram_chunk(void) { return chunk_size(); }
void ram_fresh(uint64_t off) { ram_map(off, chunk_len(off), -1); file_backed[off / chunk_size()] = false; }
/* Aligned address space for all of RAM, or NULL. */
static uint8_t *ram_window(void **raw)
{
    uint64_t c = chunk_size();
    *raw = mmap(NULL, vm.cfg.mem + c, PROT_NONE, MAP_ANON | MAP_PRIVATE | MAP_NORESERVE, -1, 0);
    if (*raw == MAP_FAILED) return *raw = NULL;
    return (uint8_t *)(((uintptr_t)*raw + c - 1) & ~(uintptr_t)(c - 1));
}
static bool bit(const uint8_t *m, uint64_t i) { return m[i / 8] >> (i % 8) & 1; }
static void ram_reserve(int fd, const uint8_t *data)
{
    uint64_t c = chunk_size();
    if (!(vm.ram = ram_window(&ram_raw))) fatal("cannot reserve guest memory");
    memset(file_backed, 0, sizeof file_backed);
    /* Only chunks that hold snapshot data are backed by the file, with one mapping per contiguous run:
     * macOS walks all cached pages of a file for every private mapping, and touched holes would be cached
     * as pages of zeros. The price is that a run is one object, so private copies of snapshot pages
     * (tens of MiB at most) are not returned to macOS before exit. */
    for (uint64_t o = 0, n; o < vm.cfg.mem; o += n) {
        n = chunk_len(o);
        if (fd < 0 || !bit(data, o / c)) { ram_map(o, n, -1); continue; }
        file_backed[o / c] = true;
        for (; o + n < vm.cfg.mem && bit(data, (o + n) / c); n += chunk_len(o + n)) file_backed[(o + n) / c] = true;
        ram_map(o, n, fd);
    }
}
static void chunk_attach(uint64_t off, uint64_t access)
{
    HV(hv_vm_map(vm.ram + off, RAM_BASE + off, chunk_len(off), access));
}
/* Replace every chunk that lies entirely inside a free range with untouched zero-fill memory. The guest
 * promises not to use the range meanwhile; a guest that lies only loses its own data. */
void ram_release(uint64_t addr, uint64_t len)
{
    if (!gpa(addr, len)) return;
    uint64_t c = chunk_size(), o = (addr - RAM_BASE + c - 1) & ~(c - 1), end = addr - RAM_BASE + len;
    for (; o + c <= end; o += c) {
        undo_release(o, c, file_backed[o / c]);
        HV(hv_vm_unmap(RAM_BASE + o, c));
        ram_fresh(o);
        chunk_attach(o, HV_MEMORY_READ | HV_MEMORY_WRITE | HV_MEMORY_EXEC);
    }
}
void irq_set(uint32_t spi, bool level) { HV(hv_gic_set_spi(32 + spi, level)); }
void vm_die(const char *why)
{
    pthread_mutex_lock(&vm.mu);
    if (!vm.dead) { vm.dead = true; vm.why = why; }
    pthread_cond_broadcast(&vm.tx_cv); pthread_cond_broadcast(&vm.rx_cv);
    pthread_mutex_unlock(&vm.mu);
}

static uint64_t getx(hv_vcpu_t c, unsigned r) { uint64_t v = 0; if (r < 31) HV(hv_vcpu_get_reg(c, HV_REG_X0 + r, &v)); return v; }
static void setx(hv_vcpu_t c, unsigned r, uint64_t v) { if (r < 31) HV(hv_vcpu_set_reg(c, HV_REG_X0 + r, v)); }
static void skip(hv_vcpu_t c) { uint64_t pc; HV(hv_vcpu_get_reg(c, HV_REG_PC, &pc)); HV(hv_vcpu_set_reg(c, HV_REG_PC, pc + 4)); }

/* Returns false when this vCPU must stop for good. */
static bool psci(int i)
{
    hv_vcpu_t c = cpu[i].id;
    uint32_t fn = (uint32_t)getx(c, 0);
    int64_t r = -1; /* NOT_SUPPORTED */
    switch (fn) {
    case 0x84000000: r = 0x10001; break;                   /* PSCI_VERSION */
    case 0x80000000: r = 0x10001; break;                   /* SMCCC_VERSION */
    case 0x84000006: r = 2; break;                         /* MIGRATE_INFO_TYPE: no trusted OS */
    case 0x8400000a: {                                     /* PSCI_FEATURES */
        uint32_t q = (uint32_t)getx(c, 1);
        if (q == 0x84000002 || q == 0xc4000003 || q == 0x84000008 || q == 0x84000009 || q == 0xc4000004 || q == 0x80000000) r = 0;
        break;
    }
    case 0xc4000003: {                                     /* CPU_ON */
        uint64_t t = getx(c, 1) & 0xff00ffffff;
        if (t >= (uint64_t)vm.cfg.cpus) { r = -2; break; }
        pthread_mutex_lock(&cpu_mu);
        if (cpu[t].on) r = -4;
        else { cpu[t].entry = getx(c, 2); cpu[t].ctx = getx(c, 3); cpu[t].on = 1; pthread_cond_signal(&cpu[t].cv); r = 0; }
        pthread_mutex_unlock(&cpu_mu);
        break;
    }
    case 0xc4000004: { uint64_t t = getx(c, 1) & 0xff00ffffff; r = t < (uint64_t)vm.cfg.cpus ? !cpu[t].on : -2; break; }
    case 0x84000002: pthread_mutex_lock(&cpu_mu); cpu[i].on = 0; pthread_mutex_unlock(&cpu_mu); return true;
    case 0x84000008: vm_die("guest powered off"); return false;
    case 0x84000009: vm_die("guest kernel reset (panic)"); return false;
    }
    setx(c, 0, (uint64_t)r);
    return true;
}

static void mmio(int i, uint64_t esr, uint64_t ipa)
{
    hv_vcpu_t c = cpu[i].id;
    if (!(esr >> 24 & 1)) { fprintf(stderr, "bloodbox: undecodable access at 0x%llx\n", ipa); vm_die("undecodable guest MMIO"); return; }
    int size = 1 << (esr >> 22 & 3);
    unsigned rt = esr >> 16 & 31;
    bool wr = esr >> 6 & 1;
    uint64_t v = wr ? getx(c, rt) : 0;
    if (ipa >= VIO_BASE && ipa < VIO_BASE + VIO_STRIDE * (uint64_t)vm.ndev) {
        struct vdev *d = &vm.dev[(ipa - VIO_BASE) / VIO_STRIDE];
        pthread_mutex_lock(&vm.mu);
        if (wr) vio_write(d, ipa % VIO_STRIDE, v); else v = vio_read(d, ipa % VIO_STRIDE, size);
        pthread_mutex_unlock(&vm.mu);
    } else if (ipa >= UART_BASE && ipa < UART_BASE + 0x1000) {
        if (wr && ipa == UART_BASE && vm.cfg.console) fputc((int)(v & 0xff), stderr);
    } /* anything else reads as zero */
    if (!wr) {
        if (esr >> 21 & 1) { int sh = 64 - size * 8; v = (uint64_t)((int64_t)(v << sh) >> sh); if (!(esr >> 15 & 1)) v = (uint32_t)v; }
        setx(c, rt, v);
    }
    skip(c);
}

static void cpu_save(int i)
{
    hv_vcpu_t c = cpu[i].id;
    struct cpu_state *s = &cpu[i].st;
    uint64_t off;
    s->on = (uint64_t)cpu[i].on;
    for (unsigned r = 0; r < 31; r++) s->x[r] = getx(c, r);
    HV(hv_vcpu_get_reg(c, HV_REG_PC, &s->pc)); HV(hv_vcpu_get_reg(c, HV_REG_CPSR, &s->cpsr));
    HV(hv_vcpu_get_reg(c, HV_REG_FPCR, &s->fpcr)); HV(hv_vcpu_get_reg(c, HV_REG_FPSR, &s->fpsr));
    for (unsigned r = 0; r < 32; r++) HV(hv_vcpu_get_simd_fp_reg(c, HV_SIMD_FP_REG_Q0 + r, &s->q[r]));
    for (size_t r = 0; r < NSYS; r++) HV(hv_vcpu_get_sys_reg(c, sysregs[r], &s->sys[r]));
    for (size_t r = 0; r < NICC; r++) HV(hv_gic_get_icc_reg(c, iccregs[r], &s->icc[r]));
    for (size_t r = 0; r < NGICR; r++) HV(hv_gic_get_redistributor_reg(c, gicr[r], &s->gicr[r]));
    HV(hv_gic_get_redistributor_reg(c, HV_GIC_REDISTRIBUTOR_REG_GICR_ISENABLER0, &s->gic.enabled));
    HV(hv_gic_get_redistributor_reg(c, HV_GIC_REDISTRIBUTOR_REG_GICR_ISPENDR0, &s->gic.pending));
    HV(hv_gic_get_redistributor_reg(c, HV_GIC_REDISTRIBUTOR_REG_GICR_ISACTIVER0, &s->gic.active));
    HV(hv_vcpu_get_vtimer_offset(c, &off));
    s->vct = mach_absolute_time() - off;
}
static void cpu_load(int i, uint64_t vtimer_offset)
{
    hv_vcpu_t c = cpu[i].id;
    struct cpu_state *s = &cpu[i].st;
    HV(hv_vcpu_set_vtimer_offset(c, vtimer_offset));
    for (unsigned r = 0; r < 31; r++) setx(c, r, s->x[r]);
    HV(hv_vcpu_set_reg(c, HV_REG_PC, s->pc)); HV(hv_vcpu_set_reg(c, HV_REG_CPSR, s->cpsr));
    HV(hv_vcpu_set_reg(c, HV_REG_FPCR, s->fpcr)); HV(hv_vcpu_set_reg(c, HV_REG_FPSR, s->fpsr));
    for (unsigned r = 0; r < 32; r++) HV(hv_vcpu_set_simd_fp_reg(c, HV_SIMD_FP_REG_Q0 + r, s->q[r]));
    for (size_t r = 0; r < NSYS; r++) HV(hv_vcpu_set_sys_reg(c, sysregs[r], s->sys[r]));
    if (gic_partial) {
        HV(hv_gic_set_redistributor_reg(c, HV_GIC_REDISTRIBUTOR_REG_GICR_ICENABLER0, ~0u));
        HV(hv_gic_set_redistributor_reg(c, HV_GIC_REDISTRIBUTOR_REG_GICR_ICPENDR0, ~0u));
        HV(hv_gic_set_redistributor_reg(c, HV_GIC_REDISTRIBUTOR_REG_GICR_ICACTIVER0, ~0u));
        for (size_t r = 0; r < NGICR; r++) HV(hv_gic_set_redistributor_reg(c, gicr[r], s->gicr[r]));
        HV(hv_gic_set_redistributor_reg(c, HV_GIC_REDISTRIBUTOR_REG_GICR_ISACTIVER0, s->gic.active));
        HV(hv_gic_set_redistributor_reg(c, HV_GIC_REDISTRIBUTOR_REG_GICR_ISPENDR0, s->gic.pending & ~TIMER));
        HV(hv_gic_set_redistributor_reg(c, HV_GIC_REDISTRIBUTOR_REG_GICR_ISENABLER0, s->gic.enabled));
    }
    for (size_t r = 0; r < NICC; r++) HV(hv_gic_set_icc_reg(c, iccregs[r], s->icc[r]));
    /* None may run, and perhaps interrupt another, before that other one has its state. */
    pthread_mutex_lock(&cpu_mu);
    loaded++; pthread_cond_broadcast(&cpu_cv);
    while (loaded < vm.cfg.cpus) pthread_cond_wait(&cpu_cv, &cpu_mu);
    pthread_mutex_unlock(&cpu_mu);
}

static uint64_t restore_offset;
static void *cpu_main(void *arg)
{
    int i = (int)(intptr_t)arg;
    pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
    HV(hv_vcpu_create(&cpu[i].id, &cpu[i].exit, NULL));
    HV(hv_vcpu_set_sys_reg(cpu[i].id, HV_SYS_REG_MPIDR_EL1, 0x80000000ull | (uint64_t)i));
    pthread_mutex_lock(&cpu_mu);
    created++; pthread_cond_broadcast(&cpu_cv);
    while (!go) pthread_cond_wait(&cpu_cv, &cpu_mu);
    pthread_mutex_unlock(&cpu_mu);
    hv_vcpu_t c = cpu[i].id;
    if (restoring) cpu_load(i, restore_offset);
    bool running = restoring && cpu[i].on;
    for (;;) {
        if (pausing || !running) {
            pthread_mutex_lock(&cpu_mu);
            if (pausing) {
                /* Save nothing before all have halted. One that still runs may interrupt another, and if that one had been saved already, the copy
                 * would lack the interrupt. For Linux it has been sent, so nobody would send it again: that CPU would never wake up. */
                halted++; pthread_cond_broadcast(&cpu_cv);
                while (pausing && halted < vm.cfg.cpus) pthread_cond_wait(&cpu_cv, &cpu_mu);
                if (pausing) {
                    pthread_mutex_unlock(&cpu_mu);
                    cpu_save(i); /* all at the same time: each only touches its own */
                    pthread_mutex_lock(&cpu_mu);
                    parked++; pthread_cond_broadcast(&cpu_cv);
                    while (pausing) pthread_cond_wait(&cpu_cv, &cpu_mu);
                    parked--;
                }
                if (!--halted) pthread_cond_broadcast(&cpu_cv);
                bool stop = stopping;
                pthread_mutex_unlock(&cpu_mu);
                if (stop) { HV(hv_vcpu_destroy(c)); return NULL; }
                continue;
            }
            while (!cpu[i].on && !pausing) pthread_cond_wait(&cpu[i].cv, &cpu_mu);
            uint64_t entry = cpu[i].entry, ctx = cpu[i].ctx;
            pthread_mutex_unlock(&cpu_mu);
            if (pausing) continue;
            HV(hv_vcpu_set_reg(c, HV_REG_CPSR, 0x3c5)); /* EL1h, DAIF masked */
            HV(hv_vcpu_set_sys_reg(c, HV_SYS_REG_SCTLR_EL1, 0x30d00980)); /* MMU and caches off */
            HV(hv_vcpu_set_reg(c, HV_REG_PC, entry));
            setx(c, 0, ctx);
            running = true;
        }
        HV(hv_vcpu_run(c));
        __atomic_fetch_add(&vm.exits, 1, __ATOMIC_RELAXED);
        hv_vcpu_exit_t *e = cpu[i].exit;
        if (e->reason == HV_EXIT_REASON_CANCELED) continue;
        if (e->reason != HV_EXIT_REASON_EXCEPTION) { fprintf(stderr, "bloodbox: vcpu exit reason %u\n", e->reason); vm_die("unexpected vCPU exit"); return NULL; }
        uint64_t esr = e->exception.syndrome;
        switch (esr >> 26 & 0x3f) {
        case 0x20: /* only by a page table walk that sets the accessed bit */
        case 0x24: if (!undo_fault(e->exception.physical_address)) mmio(i, esr, e->exception.physical_address); break;
        case 0x17: skip(c); /* fallthrough: SMC does not advance PC */
        case 0x16: if (!psci(i)) return NULL; running = cpu[i].on; break;
        case 0x18: if (esr & 1) setx(c, esr >> 5 & 31, 0); skip(c); break; /* trapped sysreg: RAZ/WI */
        case 0x01: { /* WFx: the in-kernel GIC normally idles the vCPU without exiting */
            struct timespec ts = {0, 50000};
            nanosleep(&ts, NULL); skip(c); break;
        }
        default: {
            uint64_t pc; hv_vcpu_get_reg(c, HV_REG_PC, &pc);
            fprintf(stderr, "bloodbox: unhandled exit esr=0x%llx pc=0x%llx ipa=0x%llx\n", esr, pc, e->exception.physical_address);
            vm_die("unhandled guest exception"); return NULL;
        }
        }
    }
}

static void machine(void)
{
    created = 0; loaded = 0; go = false;
    HV(hv_vm_create(NULL));
    for (uint64_t o = 0; o < vm.cfg.mem; o += chunk_size()) chunk_attach(o, undo_access());
    hv_gic_config_t g = hv_gic_config_create();
    HV(hv_gic_config_set_distributor_base(g, GICD_BASE));
    HV(hv_gic_config_set_redistributor_base(g, GICR_BASE));
    HV(hv_gic_create(g));
    os_release(g);
    for (int i = 0; i < vm.cfg.cpus; i++) {
        pthread_cond_init(&cpu[i].cv, NULL);
        if (pthread_create(&cpu[i].th, NULL, cpu_main, (void *)(intptr_t)i)) fatal("cannot create vCPU thread");
        /* creation order fixes the vCPU to redistributor mapping */
        pthread_mutex_lock(&cpu_mu);
        while (created <= i) pthread_cond_wait(&cpu_cv, &cpu_mu);
        pthread_mutex_unlock(&cpu_mu);
    }
}

static size_t load(const char *path, uint64_t off)
{
    struct stat st;
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0 || fstat(fd, &st)) fatal("%s: %s", path, strerror(errno));
    size_t n = (size_t)st.st_size, got = 0;
    if (off > vm.cfg.mem || n > vm.cfg.mem - off) fatal("%s does not fit in guest memory", path);
    while (got < n) {
        ssize_t r = pread(fd, vm.ram + off + got, n - got, (off_t)got);
        if (r <= 0) fatal("%s: read error", path);
        got += (size_t)r;
    }
    close(fd);
    return n;
}

/* Map the kernel copy-on-write: text the guest never patches stays shared between all VMs. */
static void load_kernel(const char *path)
{
    struct stat st;
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0 || fstat(fd, &st)) fatal("%s: %s", path, strerror(errno));
    if (st.st_size < 4096 || (uint64_t)st.st_size > vm.cfg.mem / 2) fatal("%s does not fit in guest memory", path);
    if (mmap(vm.ram, (size_t)st.st_size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_FIXED, fd, 0) != vm.ram) fatal("%s: %s", path, strerror(errno));
    for (uint64_t o = 0; o < (uint64_t)st.st_size; o += chunk_size()) file_backed[o / chunk_size()] = true;
    close(fd);
}

void vm_boot(const struct vm_config *c)
{
    vm.cfg = *c;
    ram_reserve(-1, NULL);
    vio_init();
    load_kernel(c->kernel);
    uint64_t h[2];
    memcpy(h, vm.ram + 8, 16); /* arm64 Image header: text_offset, image_size */
    if (memcmp(vm.ram + 56, "ARM\x64", 4) || h[0] || h[1] > c->mem / 2) fatal("unsupported kernel image");
    uint64_t dtb = (h[1] + 0x1fffff) & ~0x1fffffull, ird = dtb + 0x10000;
    uint64_t ilen = load(c->initrd, ird);
    seal_begin();
    fdt_build(vm.ram + dtb, 0x10000, c, RAM_BASE + ird, ilen, vm.ndev);
    machine();
    cpu[0].entry = RAM_BASE; cpu[0].ctx = RAM_BASE + dtb; cpu[0].on = 1;
}

void vm_start(void)
{
    pthread_mutex_lock(&cpu_mu);
    go = true;
    pthread_cond_broadcast(&cpu_cv);
    pthread_mutex_unlock(&cpu_mu);
}

/* ---- snapshots ---- */
static void host_id(char out[64])
{
    char os[24] = "", hw[32] = "";
    size_t n = sizeof os, m = sizeof hw;
    sysctlbyname("kern.osversion", os, &n, NULL, 0);
    sysctlbyname("machdep.cpu.brand_string", hw, &m, NULL, 0);
    memset(out, 0, 64);
    snprintf(out, 64, "%s/%s", os, hw);
}

bool vm_pause(void)
{
    hv_vcpu_t ids[MAX_CPUS];
    for (int i = 0; i < vm.cfg.cpus; i++) ids[i] = cpu[i].id;
    pthread_mutex_lock(&cpu_mu);
    pausing = true;
    for (int i = 0; i < vm.cfg.cpus; i++) pthread_cond_signal(&cpu[i].cv);
    /* An exit request is only noticed by a vCPU inside hv_vcpu_run, so repeat it until all have parked. */
    while (parked < vm.cfg.cpus && !vm.dead) {
        HV(hv_vcpus_exit(ids, (uint32_t)vm.cfg.cpus));
        struct timespec ts = {0, 200000};
        pthread_cond_timedwait_relative_np(&cpu_cv, &cpu_mu, &ts);
    }
    pthread_mutex_unlock(&cpu_mu);
    return !vm.dead;
}
void vm_resume(void)
{
    pthread_mutex_lock(&cpu_mu);
    pausing = false;
    pthread_cond_broadcast(&cpu_cv);
    while (halted) { /* a second pause must not count vCPUs that are still leaving the first */
        struct timespec ts = {0, 200000};
        pthread_cond_timedwait_relative_np(&cpu_cv, &cpu_mu, &ts);
    }
    pthread_mutex_unlock(&cpu_mu);
}
void vm_teardown(bool keep_ram)
{
    stopping = true;
    vm_resume();
    for (int i = 0; i < vm.cfg.cpus; i++) pthread_join(cpu[i].th, NULL);
    stopping = false;
    HV(hv_vm_destroy());
    if (!keep_ram) { munmap(ram_raw, vm.cfg.mem + chunk_size()); vm.ram = NULL; }
    vm.tx_len = 0;
}

/* Write the pages of one chunk that are not zero, joining neighbours. */
static int save_chunk(int fd, uint64_t off, bool *any)
{
    static const uint8_t zero[HOST_PAGE];
    int disp[4u << 20 >> 14];
    uint64_t len = chunk_len(off), run = 0;
    mach_vm_size_t n = len / HOST_PAGE;
    /* Looking at an untouched anonymous page would allocate it, so ask first. When in doubt, look. */
    bool ask = !file_backed[off / chunk_size()] &&
        mach_vm_page_range_query(mach_task_self(), (mach_vm_address_t)(uintptr_t)(vm.ram + off), len, (mach_vm_address_t)(uintptr_t)disp, &n) == KERN_SUCCESS && n == len / HOST_PAGE;
    for (uint64_t o = 0; o <= len; o += HOST_PAGE) {
        bool keep = o < len && !(ask && !(disp[o / HOST_PAGE] & (VM_PAGE_QUERY_PAGE_PRESENT | VM_PAGE_QUERY_PAGE_PAGED_OUT))) &&
            memcmp(vm.ram + off + o, zero, HOST_PAGE);
        if (keep) { run += HOST_PAGE; continue; }
        if (!run) continue;
        uint64_t at = off + o - run;
        ssize_t w = pwrite(fd, vm.ram + at, run, (off_t)at);
        if (w != (ssize_t)run) return w < 0 ? errno : ENOSPC;
        *any = true;
        run = 0;
    }
    return 0;
}

/* Apple's calls for the complete GIC state take about 2 ms to save and 1.2 ms to load, for the thousand interrupts it supports. Of
 * these only the ones of the vCPUs and of our few devices ever change after the guest kernel has set up the controller at boot. For
 * the others Linux only chooses group, priority and trigger, and struct gic_rest has these: with it a mark or a template needs no complete
 * state. Should a guest have done more, they combine a complete state from an earlier moment of this VM with the current registers. */
static uint8_t *gic_base; /* that state, or NULL */
static size_t gic_base_len;
static void gic_remember(const uint8_t *p, size_t n)
{
    uint8_t *c = realloc(gic_base, n);
    if (!c) { free(gic_base); gic_base = NULL; return; }
    memcpy(c, p, n);
    gic_base = c; gic_base_len = n;
}
#define GICD(reg) ((hv_gic_distributor_reg_t)(HV_GIC_DISTRIBUTOR_REG_GICD_##reg))
struct gic_rest { uint32_t group[32], prio[255], cfg[64]; }; /* from INTID 32 on */
static struct gic_rest rest;
static enum { REST_UNKNOWN, REST_PLAIN, REST_ODD } rest_is; /* plain: rest is all there is */
static bool gicd(hv_gic_distributor_reg_t first, unsigned i, uint32_t *v)
{
    uint64_t x;
    if (hv_gic_get_distributor_reg(first + 4 * i, &x)) return false;
    *v = (uint32_t)x;
    return true;
}
static void rest_save(void)
{
    uint32_t v[3];
    uint64_t to;
    if (rest_is != REST_UNKNOWN) return;
    rest = (struct gic_rest){0};
    rest_is = REST_ODD;
    for (unsigned i = 1; i < 32; i++) {
        if (!gicd(GICD(IGROUPR0), i, &rest.group[i]) || !gicd(GICD(ISENABLER0), i, &v[0]) || !gicd(GICD(ISPENDR0), i, &v[1]) || !gicd(GICD(ISACTIVER0), i, &v[2])) return;
        if ((v[0] | v[1] | v[2]) & (i == 1 ? ~SPI_MASK : ~0u)) return; /* one that is none of ours is in use */
    }
    for (unsigned i = 8; i < 255; i++) if (!gicd(GICD(IPRIORITYR0), i, &rest.prio[i])) return;
    for (unsigned i = 2; i < 64; i++) if (!gicd(GICD(ICFGR0), i, &rest.cfg[i])) return;
    for (unsigned i = 0; i < 988; i++) if ((i < 16 || i > 31) && (hv_gic_get_distributor_reg(GICD(IROUTER32) + 8 * i, &to) || to)) return;
    rest_is = REST_PLAIN;
}
static void rest_load(const struct gic_rest *r) /* into a new controller, where all this is zero */
{
    for (unsigned i = 1; i < 32; i++) if (r->group[i]) HV(hv_gic_set_distributor_reg(GICD(IGROUPR0) + 4 * i, r->group[i]));
    for (unsigned i = 8; i < 255; i++) if (r->prio[i]) HV(hv_gic_set_distributor_reg(GICD(IPRIORITYR0) + 4 * i, r->prio[i]));
    for (unsigned i = 2; i < 64; i++) if (r->cfg[i]) HV(hv_gic_set_distributor_reg(GICD(ICFGR0) + 4 * i, r->cfg[i]));
}
static bool spis_save(struct gic_spis *s)
{
    bool ok = !hv_gic_get_distributor_reg(GICD(CTLR), &s->ctlr) && !hv_gic_get_distributor_reg(GICD(IGROUPR1), &s->group) && !hv_gic_get_distributor_reg(GICD(ICFGR3), &s->cfg) &&
        !hv_gic_get_distributor_reg(GICD(ISENABLER1), &s->b.enabled) && !hv_gic_get_distributor_reg(GICD(ISPENDR1), &s->b.pending) && !hv_gic_get_distributor_reg(GICD(ISACTIVER1), &s->b.active);
    for (unsigned i = 0; ok && i < 4; i++) ok = !hv_gic_get_distributor_reg(GICD(IPRIORITYR12) + 4 * i, &s->prio[i]);
    for (unsigned i = 0; ok && i < MAX_DEVS; i++) ok = !hv_gic_get_distributor_reg(GICD(IROUTER48) + 8 * i, &s->route[i]);
    return ok;
}
static void spis_load(const struct gic_spis *s)
{
    uint64_t lines = 0;
    HV(hv_gic_set_distributor_reg(GICD(ICENABLER1), SPI_MASK));
    /* First of all: an interrupt that is pending gets its vCPU when it is enabled, and none ever if the controller is off then. */
    HV(hv_gic_set_distributor_reg(GICD(CTLR), s->ctlr));
    /* the level of each line first: pending follows from it, and only what a line does not explain is set by hand */
    for (int i = 0; i < vm.ndev; i++) { bool up = vm.dev[i].isr != 0; irq_set(vm.dev[i].irq, up); if (up) lines |= 1ull << vm.dev[i].irq; }
    HV(hv_gic_set_distributor_reg(GICD(ICPENDR1), SPI_MASK));
    HV(hv_gic_set_distributor_reg(GICD(ICACTIVER1), SPI_MASK));
    HV(hv_gic_set_distributor_reg(GICD(IGROUPR1), s->group));
    HV(hv_gic_set_distributor_reg(GICD(ICFGR3), s->cfg));
    for (unsigned i = 0; i < 4; i++) HV(hv_gic_set_distributor_reg(GICD(IPRIORITYR12) + 4 * i, s->prio[i]));
    for (unsigned i = 0; i < MAX_DEVS; i++) HV(hv_gic_set_distributor_reg(GICD(IROUTER48) + 8 * i, s->route[i]));
    HV(hv_gic_set_distributor_reg(GICD(ISACTIVER1), s->b.active & SPI_MASK));
    HV(hv_gic_set_distributor_reg(GICD(ISPENDR1), s->b.pending & ~lines & SPI_MASK));
    HV(hv_gic_set_distributor_reg(GICD(ISENABLER1), s->b.enabled & SPI_MASK));
}

/* Everything but RAM in one buffer: header, GIC, vCPUs, map of disk blocks. NULL on failure. */
static uint8_t *pack(size_t *len, const uint8_t *chunks, const uint8_t *cow, size_t cow_len, bool exact)
{
    struct gic_spis spis = {0};
    hv_gic_state_t g = NULL;
    size_t gs = gic_base_len, cs = (size_t)vm.cfg.cpus * sizeof(struct cpu_state);
    uint8_t *p = NULL;
    bool brief = false;
    if (!spis_save(&spis)) exact = true;
    if (!exact) { rest_save(); if ((brief = rest_is == REST_PLAIN)) gs = sizeof rest; else exact = !gic_base; }
    if (exact && (!(g = hv_gic_state_create()) || hv_gic_state_get_size(g, &gs))) goto out;
    if (!(p = calloc(1, *len = sizeof(struct snap_header) + gs + cs + cow_len))) goto out;
    struct snap_header *h = (struct snap_header *)p;
    *h = (struct snap_header){.magic = SNAP_MAGIC, .mem = vm.cfg.mem, .cpus = (uint64_t)vm.cfg.cpus, .ndev = (uint64_t)vm.ndev,
        .gic_size = gs, .cpu_size = sizeof(struct cpu_state), .proto = BB_MAGIC, .cow_len = cow_len, .gic_partial = exact ? 0 : brief ? 2 : 1, .spis = spis};
    host_id(h->host);
    if (chunks) memcpy(h->chunks, chunks, sizeof h->chunks);
    memcpy(h->dev, vm.dev, sizeof h->dev);
    uint8_t *at = p + sizeof *h;
    if (!exact) memcpy(at, brief ? (const void *)&rest : gic_base, gs);
    else if (hv_gic_state_get_data(g, at)) { free(p); p = NULL; goto out; }
    else gic_remember(at, gs);
    at += gs;
    for (int i = 0; i < vm.cfg.cpus; i++, at += sizeof(struct cpu_state)) memcpy(at, &cpu[i].st, sizeof(struct cpu_state));
    if (cow_len) memcpy(at, cow, cow_len);
out:
    if (g) os_release(g);
    return p;
}

/* Clone the address range, not the bytes: from here on, whoever writes a page first gets a private copy, whether
 * that is the guest or this process. */
static bool ram_clone(mach_vm_address_t from, mach_vm_address_t *to, uint64_t len, int flags)
{
    vm_prot_t cur, max;
    return mach_vm_remap(mach_task_self(), to, len, 0, flags, mach_task_self(), from, TRUE, &cur, &max, VM_INHERIT_NONE) == KERN_SUCCESS;
}
int vm_keep(struct vm_image *m, int as)
{
    bool level = as != AS_MARK;
    *m = (struct vm_image){.mem = vm.cfg.mem, .window = vm.cfg.mem + chunk_size(), .from_file = malloc(sizeof file_backed)};
    if (!m->from_file || !(m->state = pack(&m->len, NULL, NULL, 0, false)) || (cow_on() && !(m->disk = cow_keep())) || (level ? !undo_push(as == AS_ATTEMPT) : !(m->ram = ram_window(&m->raw)))) { vm_drop(m); return ENOMEM; }
    m->level = level;
    memcpy(m->from_file, file_backed, sizeof file_backed);
    if (level) return 0;
    mach_vm_address_t ram = (mach_vm_address_t)(uintptr_t)m->ram;
    if (!ram_clone((mach_vm_address_t)(uintptr_t)vm.ram, &ram, m->mem, VM_FLAGS_FIXED | VM_FLAGS_OVERWRITE)) { vm_drop(m); return ENOMEM; }
    return 0;
}
void vm_drop(struct vm_image *m)
{
    if (m->level) undo_commit();
    if (m->raw) munmap(m->raw, m->window);
    free(m->state); free(m->from_file);
    pthread_mutex_lock(&vm.mu); /* the guest may be writing */
    cow_drop(m->disk);
    pthread_mutex_unlock(&vm.mu);
    *m = (struct vm_image){0};
}

int vm_save(int state_fd, int ram_fd, const uint8_t *map, size_t map_len, bool exact)
{
    static uint8_t chunks[MAX_CHUNKS / 8];
    static bool any[MAX_CHUNKS];
    static uint64_t next;
    static int err;
    memset(chunks, 0, sizeof chunks); memset(any, 0, sizeof any);
    next = 0; err = 0;
    if (ftruncate(ram_fd, (off_t)vm.cfg.mem)) return errno;
    uint64_t count = (vm.cfg.mem + chunk_size() - 1) / chunk_size();
    /* Eight workers: most of the time goes into faulting in pages that only the guest has touched so far. */
    dispatch_apply(8, DISPATCH_APPLY_AUTO, ^(size_t w) {
        for (uint64_t i; (i = __atomic_fetch_add(&next, 1, __ATOMIC_RELAXED)) < count && !__atomic_load_n(&err, __ATOMIC_RELAXED); ) {
            int e = save_chunk(ram_fd, i * chunk_size(), &any[i]);
            if (e) __atomic_store_n(&err, e, __ATOMIC_RELAXED);
        }
    });
    if (err) return err;
    for (uint64_t i = 0; i < count; i++) if (any[i]) chunks[i / 8] |= (uint8_t)(1 << (i % 8));
    size_t len;
    uint8_t *p = pack(&len, chunks, map, map_len, exact);
    if (!p) return EIO;
    ssize_t w = pwrite(state_fd, p, len, 0);
    int e = w == (ssize_t)len ? 0 : w < 0 ? errno : ENOSPC;
    free(p);
    return e;
}

static const char *check(const struct snap_header *h)
{
    char host[64];
    host_id(host);
    if (memcmp(h->magic, SNAP_MAGIC, 8) || h->cpu_size != sizeof(struct cpu_state) || h->proto != BB_MAGIC || memcmp(h->host, host, 64) || h->cpus < 1 || h->cpus > MAX_CPUS ||
        h->ndev < 1 || h->ndev > MAX_DEVS || h->gic_size > 1 << 24 || h->mem < 64ull << 20 || h->mem > 32ull << 30) return "snapshot was made by a different bloodbox, macOS or CPU: create it again";
    return NULL;
}
const char *vm_check(int fd)
{
    static struct snap_header h;
    if (pread(fd, &h, sizeof h, 0) != (ssize_t)sizeof h) return "snapshot is truncated";
    return check(&h);
}

/* st: what pack() made. RAM comes from ram_fd or, when that is -1, from an image in this process. For a level
 * the RAM of the old VM is still there, and is put back. */
static void rebuild(const struct vm_config *c, const uint8_t *st, size_t len, int ram_fd, struct vm_image *m, const int *files, int nfiles)
{
    const struct snap_header *h = (const struct snap_header *)st;
    struct vm_config cfg = *c; /* c may be &vm.cfg */
    const char *why = len < sizeof *h ? "snapshot is truncated" : check(h);
    if (why) fatal("%s", why);
    vm.cfg = cfg;
    vm.cfg.mem = h->mem; vm.cfg.cpus = (int)h->cpus;
    const uint8_t *gic = st + sizeof *h, *cpus = gic + h->gic_size, *map = cpus + h->cpus * sizeof(struct cpu_state);
    if (h->cow_len > len || len != sizeof *h + h->gic_size + h->cpus * sizeof(struct cpu_state) + h->cow_len || (h->gic_partial == 2 && h->gic_size != sizeof rest)) fatal("snapshot is truncated");
    for (int i = 0; i < vm.cfg.cpus; i++) { memcpy(&cpu[i].st, cpus + (size_t)i * sizeof(struct cpu_state), sizeof cpu[i].st); cpu[i].on = (int)cpu[i].st.on; }
    seal_begin();
    if (m) {
        if (m->level) { undo_rollback(); m->level = false; }
        else {
            if (!(vm.ram = ram_window(&ram_raw))) fatal("cannot reserve guest memory");
            mach_vm_address_t to = (mach_vm_address_t)(uintptr_t)vm.ram;
            if (!ram_clone((mach_vm_address_t)(uintptr_t)m->ram, &to, m->mem, VM_FLAGS_FIXED | VM_FLAGS_OVERWRITE)) fatal("cannot map guest memory");
            memcpy(file_backed, m->from_file, sizeof file_backed);
        }
    } else ram_reserve(ram_fd, h->chunks); /* clean pages stay shared in the page cache between all VMs of this snapshot */
    vio_init();
    if ((uint64_t)vm.ndev != h->ndev || (h->cow_len && !cow_on())) fatal("snapshot has a different device set");
    if (m && m->disk && !cow_use(m->disk)) fatal("out of memory");
    int e = 0;
    if (h->cow_len) { /* copied for its alignment: the GIC state before it has any length */
        uint8_t *p = malloc(h->cow_len);
        if (!p) fatal("out of memory");
        memcpy(p, map, h->cow_len);
        e = cow_import(p, h->cow_len, files, nfiles);
        free(p);
    }
    if (e) fatal("snapshot disk: %s", strerror(e));
    memcpy(vm.dev, h->dev, sizeof vm.dev);
    machine();
    if (h->gic_partial == 2) {
        if (rest_is != REST_PLAIN || memcmp(&rest, gic, sizeof rest)) { free(gic_base); gic_base = NULL; } /* it was from another guest */
        memcpy(&rest, gic, sizeof rest);
        rest_load(&rest);
        rest_is = REST_PLAIN;
    } else {
        HV(hv_gic_set_state(gic, h->gic_size));
        gic_remember(gic, h->gic_size);
        rest_is = REST_UNKNOWN;
    }
    gic_partial = h->gic_partial;
    if (gic_partial) spis_load(&h->spis);
    /* The guest's virtual counter continues where it stopped, identically on every vCPU. */
    restore_offset = mach_absolute_time() - cpu[0].st.vct;
    restoring = true;
}
/* The descriptors are not modified and the image is not consumed: each can be restored any number of times. */
void vm_restore(const struct vm_config *c, int state_fd, int ram_fd, const int *files, int n, size_t extra)
{
    struct stat a, b;
    if (fstat(state_fd, &a) || a.st_size > 1 << 30) fatal("snapshot has a bad state file");
    uint8_t *p = malloc((size_t)a.st_size + 1);
    if (!p || pread(state_fd, p, (size_t)a.st_size, 0) != a.st_size) fatal("snapshot is truncated");
    if ((size_t)a.st_size < extra) fatal("snapshot is truncated");
    a.st_size -= (off_t)extra;
    if (fstat(ram_fd, &b) || (size_t)a.st_size < sizeof(struct snap_header) || (uint64_t)b.st_size != ((struct snap_header *)p)->mem) fatal("snapshot ram has the wrong size");
    rebuild(c, p, (size_t)a.st_size, ram_fd, NULL, files, n);
    free(p);
}
void vm_rewind(const struct vm_config *c, struct vm_image *m) { rebuild(c, m->state, m->len, -1, m, NULL, 0); }
