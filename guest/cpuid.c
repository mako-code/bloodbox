// SPDX-License-Identifier: GPL-2.0
/*
 * Answer CPUID from user space inside the guest.
 *
 * CPUID always leaves the VM. A glibc process runs about 35 of them before
 * main(), which can cost more than the rest of its startup. KVM can raise #GP
 * for CPUID in user mode instead. The handler answers from a small cache and
 * remembers where the instruction was. The next process that maps the same
 * file gets "int $0xa2" (cd a2) in place of "cpuid" (0f a2) at these places,
 * in its private copy of the page. That instruction raises #GP without
 * leaving the VM. Files and shared pages are never changed.
 *
 * Only addresses at which a CPUID was executed are replaced, so bytes that
 * merely look like one stay as they are. A program can still jump into the
 * middle of an instruction on purpose. What it teaches the kernel is used
 * only for processes that it could also change with ptrace: the same user,
 * group, capabilities, PID namespace and seccomp filter, and no secure exec.
 */
#include <linux/cred.h>
#include <linux/fs.h>
#include <linux/init.h>
#include <linux/mm.h>
#include <linux/percpu.h>
#include <linux/pid_namespace.h>
#include <linux/sched/coredump.h>
#include <linux/sched/mm.h>
#include <linux/seccomp.h>
#include <linux/smp.h>
#include <linux/spinlock.h>
#include <linux/uaccess.h>
#include <asm/debugreg.h>
#include <asm/insn-eval.h>
#include <asm/msr.h>
#include <asm/processor.h>
#include <asm/ptrace.h>

#define VECTOR 0xa2
#define FROM_INT (VECTOR << 3 | 2) /* error code of int $VECTOR in user mode */

bool bloodbox_cpuid(struct pt_regs *regs, long error_code);

struct answer {
    u32 leaf, sub, reg[4];
};
struct answers {
    unsigned int count, next;
    struct answer entry[64];
};
static DEFINE_PER_CPU(struct answers, answers);
static DEFINE_PER_CPU(bool, faulting);

struct trust {
    u64 space;
    const void *filter;
    kernel_cap_t caps;
    kuid_t uid;
    kgid_t gid;
};

struct site {
    struct trust trust;
    const struct super_block *sb;
    u64 ino, size, off;
    s64 changed;
    u32 generation;
    u64 text; /* the instruction and the six bytes after it */
};
static struct site sites[256];
static unsigned int site_count, site_next;
static DEFINE_SPINLOCK(site_lock);

/* ECX does not matter for these leaves, and callers leave garbage in it. */
static bool ignores_ecx(u32 leaf)
{
    return leaf <= 2 || leaf == 6 || (leaf >= 0x80000000 && leaf <= 0x80000008);
}

static void answer(struct pt_regs *regs)
{
    u32 leaf = regs->ax, sub = ignores_ecx(leaf) ? 0 : regs->cx;
    struct answer now = {.leaf = leaf, .sub = sub, .reg = {leaf, 0, sub, 0}};
    struct answers *known;
    unsigned int i;

    /* Leaves can name the CPU, so each CPU keeps its own answers. */
    preempt_disable();
    known = this_cpu_ptr(&answers);
    for (i = 0; i < known->count; i++)
        if (known->entry[i].leaf == leaf && known->entry[i].sub == sub)
            break;
    if (i < known->count) {
        now = known->entry[i];
    } else {
        native_cpuid(&now.reg[0], &now.reg[1], &now.reg[2], &now.reg[3]);
        /* The hypervisor's own leaves may change while the VM runs. */
        if (leaf < 0x40000000 || leaf >= 0x80000000) {
            known->entry[known->next] = now;
            known->next = (known->next + 1) % ARRAY_SIZE(known->entry);
            if (known->count < ARRAY_SIZE(known->entry))
                known->count++;
        }
    }
    preempt_enable();
    regs->ax = now.reg[0];
    regs->bx = now.reg[1];
    regs->cx = now.reg[2];
    regs->dx = now.reg[3];
}

static bool same_origin(const struct site *a, const struct site *b)
{
    return a->sb == b->sb && a->ino == b->ino && a->size == b->size &&
           a->changed == b->changed && a->generation == b->generation &&
           a->trust.space == b->trust.space && a->trust.filter == b->trust.filter &&
           a->trust.caps.val == b->trust.caps.val && uid_eq(a->trust.uid, b->trust.uid) &&
           gid_eq(a->trust.gid, b->trust.gid);
}

/* False for a process that others of the same user may not trace. */
static bool trust(struct trust *t)
{
    const struct cred *cred = current_cred();

    if (get_dumpable(current->mm) != SUID_DUMP_USER ||
        !uid_eq(cred->uid, cred->euid) || !uid_eq(cred->uid, cred->suid) ||
        !gid_eq(cred->gid, cred->egid) || !gid_eq(cred->gid, cred->sgid))
        return false;
    t->space = task_active_pid_ns(current)->ns.ns_id;
#ifdef CONFIG_SECCOMP_FILTER
    t->filter = current->seccomp.filter;
#endif
    t->caps = cred->cap_permitted;
    t->uid = cred->uid;
    t->gid = cred->gid;
    return true;
}

/* Remember this CPUID and replace all known ones in the same mapping. */
static void replace(unsigned long ip)
{
    struct mm_struct *mm = current->mm;
    struct vm_area_struct *vma;
    unsigned long start, end, base;
    struct site here = {}, s;
    const u8 byte = 0xcd;
    unsigned int i;

    /* No other thread may run this code while it changes. */
    if (atomic_read(&mm->mm_users) != 1 || !trust(&here.trust) ||
        get_user(here.text, (u64 __user *)ip))
        return;
    if (mmap_read_lock_killable(mm))
        return;
    vma = vma_lookup(mm, ip);
    if (!vma || !vma->vm_file || (vma->vm_flags & (VM_SHARED | VM_WRITE))) {
        mmap_read_unlock(mm);
        return;
    }
    {
        const struct inode *inode = file_inode(vma->vm_file);
        struct timespec64 changed = inode_get_ctime(inode);

        here.sb = inode->i_sb;
        here.ino = inode->i_ino;
        here.size = i_size_read(inode);
        here.generation = inode->i_generation;
        here.changed = timespec64_to_ns(&changed);
    }
    start = vma->vm_start;
    end = vma->vm_end;
    base = start - (vma->vm_pgoff << PAGE_SHIFT);
    here.off = ip - base;
    mmap_read_unlock(mm);

    spin_lock(&site_lock);
    for (i = 0; i < site_count; i++)
        if (same_origin(&sites[i], &here) && sites[i].off == here.off)
            break;
    if (i == site_count) {
        sites[site_next] = here;
        site_next = (site_next + 1) % ARRAY_SIZE(sites);
        if (site_count < ARRAY_SIZE(sites))
            site_count++;
    } else {
        sites[i].text = here.text;
    }
    spin_unlock(&site_lock);

    for (i = 0; i < ARRAY_SIZE(sites); i++) {
        unsigned long at;
        u64 text;

        spin_lock(&site_lock);
        s = sites[i];
        spin_unlock(&site_lock);
        if (!s.sb)
            break;
        at = base + s.off;
        if (!same_origin(&s, &here) || at < start || at >= end)
            continue;
        if (get_user(text, (u64 __user *)at) || text != s.text)
            continue;
        access_process_vm(current, at, (void *)&byte, 1, FOLL_FORCE | FOLL_WRITE);
    }
}

/* Called for #GP in user mode with interrupts on. True if it is handled. */
bool bloodbox_cpuid(struct pt_regs *regs, long error_code)
{
    u8 code[MAX_INSN_SIZE];
    int len, at = 0;

    if (error_code && error_code != FROM_INT)
        return false;
    len = insn_fetch_from_user(regs, code);
    if (len <= 0) {
        /* Code that cannot be read. Let the CPU run it as usual. */
        if (error_code || !this_cpu_read(faulting))
            return false;
        preempt_disable();
        this_cpu_write(faulting, false);
        wrmsrq_safe(MSR_MISC_FEATURES_ENABLES, 0);
        preempt_enable();
        return true;
    }
    if (error_code) {
        if (len < 2 || code[0] != 0xcd || code[1] != VECTOR)
            return false;
    } else {
        /* CPUID ignores these prefixes, LOCK is invalid. */
        while (at < len && (code[at] == 0x66 || code[at] == 0x67 || code[at] == 0xf2 ||
                            code[at] == 0xf3 || code[at] == 0x2e || code[at] == 0x36 ||
                            code[at] == 0x3e || code[at] == 0x26 || code[at] == 0x64 ||
                            code[at] == 0x65 || (user_64bit_mode(regs) && (code[at] & 0xf0) == 0x40)))
            at++;
        if (len - at < 2 || code[at] != 0x0f || code[at + 1] != 0xa2)
            return false;
    }
    /* A process may ask for SIGSEGV with arch_prctl(ARCH_SET_CPUID, 0). */
    if (test_thread_flag(TIF_NOCPUID))
        return false;
    if (!error_code && !at && user_64bit_mode(regs))
        replace(regs->ip);
    answer(regs);
    regs->ip += at + 2;
    if (regs->flags & X86_EFLAGS_TF) {
        current->thread.virtual_dr6 |= DR_STEP;
        send_sigtrap(regs, 0, TRAP_TRACE);
    }
    return true;
}

static void __init enable(void *unused)
{
    if (!wrmsrq_safe(MSR_MISC_FEATURES_ENABLES, MSR_MISC_FEATURES_ENABLES_CPUID_FAULT))
        this_cpu_write(faulting, true);
}

static int __init bloodbox_cpuid_init(void)
{
    /* Nothing changes on hosts whose KVM cannot do this, or with FRED. */
    if (!cpu_feature_enabled(X86_FEATURE_FRED))
        on_each_cpu(enable, NULL, 1);
    return 0;
}
device_initcall(bloodbox_cpuid_init);
