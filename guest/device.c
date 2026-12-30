// SPDX-License-Identifier: GPL-2.0-only
// Built into the guest only. All physical ranges are reserved in e820.
#include <linux/backing-dev.h>
#include <linux/fs.h>
#include <linux/gfp.h>
#include <linux/init.h>
#include <linux/io.h>
#include <linux/miscdevice.h>
#include <linux/mm.h>
#include <linux/blkdev.h>
#include <linux/bio.h>
#include <linux/sched.h>
#include <linux/bitmap.h>
#include <linux/stop_machine.h>
#include <linux/sizes.h>
#include <linux/slab.h>

#include "bloodbox_layout.h"

struct bb_image {
    unsigned long len;
    u8 *ptr;
    u32 recent[64];
    u16 hint_port;
    bool writable;
};
static struct bb_image root, project;
static bool wide;
static struct bb_gate *gate;

static int __init wide_memory(char *arg)
{
    wide = !strcmp(arg, "1");
    return 1;
}
__setup("bloodbox.wide=", wide_memory);

static int __init image_size(char *arg, struct bb_image *img)
{
    if (kstrtoul(arg, 10, &img->len) || img->len > (img->writable ? BB_MAX_VOLUME : BB_MAX_DISK) ||
        !PAGE_ALIGNED(img->len))
        img->len = 0;
    return 1;
}

static int __init root_size(char *arg) { return image_size(arg, &root); }
static int __init project_size(char *arg) { return image_size(arg, &project); }
__setup("bloodbox.disk=", root_size);
__setup("bloodbox.project=", project_size);

#ifdef CONFIG_EXT4_FS
static struct bb_image volume = { .writable = true };
static u8 *read_heat, *write_heat;
static size_t windows;

// Batch stage-2 faults for runs and for scattered writes with locality.
// One access to a single block (even if repeated) leaves the rest sparse.
// A race on the advisory tags can only omit or duplicate a prefetch.
static void volume_windows(u64 off, unsigned int bytes, bool write)
{
    u8 *heat = write ? write_heat : read_heat;
    u64 end = off + bytes;

    if (!heat)
        return;
    // A savepoint, rewind or fork leaves this VM without the mappings that
    // earlier hints prepared. Forget those hints and ask again on demand.
    if (gate && !READ_ONCE(gate->volume_hints)) {
        WRITE_ONCE(gate->volume_hints, 1);
        memset(read_heat, 0, 2 * windows);
    }
    while (off < end) {
        u32 index = off >> BB_VOLUME_SHIFT;
        u64 next = min_t(u64, end, (u64)(index + 1) << BB_VOLUME_SHIFT);
        u8 page = ((off & ((1u << BB_VOLUME_SHIFT) - 1)) >> PAGE_SHIFT) + 1;
        u8 prev = READ_ONCE(heat[index]);

        if (prev != 255 && (write || READ_ONCE(write_heat[index]) != 255)) {
            if ((off >> PAGE_SHIFT) != ((next - 1) >> PAGE_SHIFT) ||
                (prev && prev != page)) {
                outl(index | (write ? BB_WRITE_HINT : 0), BB_VOLUME_HINT);
                WRITE_ONCE(heat[index], 255);
            } else {
                WRITE_ONCE(heat[index], page);
            }
        }
        off = next;
    }
}
static int __init volume_size(char *arg)
{
    return image_size(arg, &volume);
}
__setup("bloodbox.volume=", volume_size);
#endif

static bool read_ahead;
#ifdef CONFIG_FS_DAX
static unsigned long *root_seen;
#endif

static int __init enable_hint(char *arg)
{
    read_ahead = !strcmp(arg, "1");
    return 1;
}
__setup("bloodbox.read_ahead=", enable_hint);

// A hint carries only an index into a read-only disk. Avoid an exit per
// 4 KiB fault, including for files larger than the guest's memory budget.
// Collisions in this small direct-mapped cache just cause an extra hint.
static void hint_windows(struct bb_image *img, u64 off, unsigned int bytes)
{
    u32 window = off >> BB_WINDOW_SHIFT;
    u32 last = (off + bytes - 1) >> BB_WINDOW_SHIFT;

    for (; window <= last; window++) {
        u32 *tag = &img->recent[window % ARRAY_SIZE(img->recent)];

#ifdef CONFIG_FS_DAX
        if (img == &root && root_seen) {
            if (!test_and_set_bit(window, root_seen))
                outl(window, img->hint_port);
            continue;
        }
#endif
        if (READ_ONCE(*tag) == window + 1)
            continue;
        outl(window, img->hint_port);
        WRITE_ONCE(*tag, window + 1);
    }
}

static unsigned long *free_bitmap;

// Complete reads directly in the submitting context. There is no host
// device thread, descriptor ring, writeback queue or interrupt to service.
static void image_io(struct bio *bio)
{
    struct bio_vec part;
    struct bvec_iter it;
    struct bb_image *img = bio->bi_bdev->bd_disk->private_data;
    u64 off = bio->bi_iter.bi_sector << SECTOR_SHIFT;

    bool write = img->writable && bio_op(bio) == REQ_OP_WRITE;

    if (img->writable && bio_op(bio) == REQ_OP_FLUSH) {
        /* Synchronous, disposable disk. The host syncs on publication. */
        mb();
        bio_endio(bio);
        return;
    }
    if ((!write && bio_op(bio) != REQ_OP_READ) || off > img->len ||
        bio->bi_iter.bi_size > img->len - off) {
        bio_io_error(bio);
        return;
    }
    if (read_ahead && bio->bi_iter.bi_size) {
        if (!img->writable)
            hint_windows(img, off, bio->bi_iter.bi_size);
#ifdef CONFIG_EXT4_FS
        else
            volume_windows(off, bio->bi_iter.bi_size, write);
#endif
    }
    bio_for_each_segment(part, bio, it) {
        void *ptr = bvec_kmap_local(&part);
        if (write)
            memcpy(img->ptr + off, ptr, part.bv_len);
        else
            memcpy(ptr, img->ptr + off, part.bv_len);
        kunmap_local(ptr);
        off += part.bv_len;
    }
    bio_endio(bio);
}

static const struct block_device_operations image_ops = {
    .submit_bio = image_io,
};

static int mailbox_mmap(struct file *file, struct vm_area_struct *vma)
{
    if (current->pid != 1 || vma->vm_pgoff || vma->vm_end - vma->vm_start != BB_MAIL_SIZE ||
        !(vma->vm_flags & VM_SHARED) || (vma->vm_flags & VM_EXEC))
        return -EPERM;
    vm_flags_set(vma, VM_DONTCOPY | VM_DONTDUMP);
    vm_flags_clear(vma, VM_MAYEXEC);
    return remap_pfn_range(vma, vma->vm_start, BB_BOX >> PAGE_SHIFT,
                           BB_MAIL_SIZE, vma->vm_page_prot);
}

/*
 * Report the buddy allocator's free ranges in one exit. On SMP the other
 * CPUs are frozen by stop_machine. Keep interrupts off until OUT yields
 * control to the VMM. A page may be reused as soon as we resume, so the
 * VMM must finish discarding pages before re-entry.
 * The bitmap lives outside normal RAM and never includes slab/PCP pages.
 */
static int report_free(void *unused)
{
    unsigned long flags;
    struct zone *zone;
    unsigned int order, type;
    struct page *page;

    bitmap_zero(free_bitmap, min_t(unsigned long, max_pfn, BB_REPORT_SIZE * 8));
    local_irq_save(flags);
    memset(root.recent, 0, sizeof(root.recent));
    memset(project.recent, 0, sizeof(project.recent));
#ifdef CONFIG_EXT4_FS
    if (read_heat)
        memset(read_heat, 0, 2 * windows);
#endif
    for_each_populated_zone(zone) {
        spin_lock(&zone->lock);
        for_each_migratetype_order(order, type) {
            struct free_area *area = &zone->free_area[order];

            list_for_each_entry(page, &area->free_list[type], buddy_list) {
                unsigned long pfn = page_to_pfn(page);
                unsigned int count = 1U << order;

                if (pfn + count <= BB_REPORT_SIZE * 8)
                    bitmap_set(free_bitmap, pfn, count);
            }
        }
        spin_unlock(&zone->lock);
    }
    wmb();
    outb(2, BB_PORT);
    local_irq_restore(flags);
    return 0;
}

// Short synchronous file calls may park in the kernel for a bounded
// handoff. No process may run between publishing the reply and accepting
// the next request. The host can always stop the vCPU independently.
#ifndef CONFIG_SMP
static bool handoff(void)
{
    unsigned long flags;
    unsigned int us;
    bool posted;
    u64 end;

    if (!gate || virt_load_acquire(&gate->state) != BB_POSTED)
        return false;
    us = READ_ONCE(gate->us);
    if (!us || us > BB_GATE_MAX_US)
        return false;
    local_irq_save(flags);
    end = ktime_get_ns() + us * 1000;
    virt_store_release(&gate->state, BB_REPLY);
    do {
        int i;
        for (i = 0; i < 16; i++) {
            unsigned int state = virt_load_acquire(&gate->state);
            if (state != BB_REPLY) {
                posted = state == BB_POSTED;
                goto done;
            }
            cpu_relax();
        }
    } while (ktime_get_ns() < end);
    // The host controller is a concurrent writer even in a UP kernel.
    posted = sync_cmpxchg(&gate->state, BB_REPLY, BB_PARKED) == BB_POSTED;
done:
    if (!posted)
        outb(1, BB_PORT);
    local_irq_restore(flags);
    return true;
}
#endif

static long mailbox_yield(struct file *file, unsigned int cmd, unsigned long arg)
{
    if (current->pid != 1 || (cmd != BB_YIELD && cmd != BB_YIELD_REPORT))
        return -EPERM;
#ifdef CONFIG_SMP
    // Keep the command boundary on vCPU 0. Auxiliary vCPUs can be stopped
    // even when idle in HLT. User processes keep the full CPU mask.
    if (set_cpus_allowed_ptr(current, cpumask_of(0)))
        return -EINVAL;
#endif
    if (cmd == BB_YIELD_REPORT && free_bitmap) {
        // Linux keeps up to an eighth of RAM in per-CPU caches after a large
        // program exits. Return those pages to the lists that we report.
#ifdef CONFIG_SMP
        drain_all_pages(NULL);
        if (stop_machine(report_free, NULL, cpumask_of(0)))
            return -EIO;
#else
        drain_local_pages(NULL);
        report_free(NULL);
#endif
    } else {
#ifndef CONFIG_SMP
        if (handoff())
            return 0;
#endif
        outb(1, BB_PORT);
    }
#ifdef CONFIG_SMP
    return set_cpus_allowed_ptr(current, cpu_online_mask);
#else
    return 0;
#endif
}

static const struct file_operations ops = {
    .mmap = mailbox_mmap, .unlocked_ioctl = mailbox_yield,
};
static struct miscdevice mailbox = {
    .minor = MISC_DYNAMIC_MINOR, .name = "bloodbox", .fops = &ops, .mode = 0600,
};

#ifdef CONFIG_FS_DAX
#include "bloodbox_direct.h"
#endif

static int __init register_disk(struct bb_image *img, u64 address, const char *name)
{
    struct queue_limits limits = {
        .features = BLK_FEAT_SYNCHRONOUS,
        .physical_block_size = PAGE_SIZE,
    };
    struct gendisk *disk;
    int err;

    if (!img->len)
        return -EINVAL;
#ifdef CONFIG_FS_DAX
    if (img == &root)
        limits.features |= BLK_FEAT_DAX;
    else
#endif
    {
        img->ptr = memremap(address, img->len, MEMREMAP_WB);
        if (!img->ptr)
            return -ENOMEM;
    }
    disk = blk_alloc_disk(&limits, NUMA_NO_NODE);
    if (IS_ERR(disk))
        return PTR_ERR(disk);
    disk->flags = GENHD_FL_NO_PART;
    disk->fops = &image_ops;
    disk->private_data = img;
    strscpy(disk->disk_name, name);
    set_capacity(disk, img->len >> SECTOR_SHIFT);
    set_disk_ro(disk, !img->writable);
#ifdef CONFIG_FS_DAX
    if (img == &root)
        err = register_direct(disk);
    else
#endif
        err = add_disk(disk);
    if (err) {
        put_disk(disk);
        if (!(limits.features & BLK_FEAT_DAX))
            memunmap(img->ptr);
        return err;
    }
    /*
     * Programs touch small, scattered parts of an image, and a read costs
     * no seek. More than 32 KiB only fills guest memory with unused pages.
     */
    if (!img->writable)
        disk->bdi->ra_pages = SZ_32K >> PAGE_SHIFT;
    return 0;
}

static int __init bloodbox_register(void)
{
    int err;

    if (!root.len)
        return 0;
    root.hint_port = BB_ROOT_HINT;
    project.hint_port = BB_PROJECT_HINT;
    err = register_disk(&root, BB_DISK(wide), "bbroot");
    if (err)
        return err;
    if (project.len) {
        err = register_disk(&project, BB_PROJECT(wide), "bbproject");
        if (err)
            return err;
    }
#ifdef CONFIG_EXT4_FS
    if (volume.len) {
        if (read_ahead) {
            windows = DIV_ROUND_UP(volume.len, 1ul << BB_VOLUME_SHIFT);
            read_heat = kvcalloc(windows, 2, GFP_KERNEL);
            if (read_heat)
                write_heat = read_heat + windows;
        }
        err = register_disk(&volume, BB_VOLUME(wide), "bbdata");
        if (err)
            return err;
    }
#endif
    // Register the mailbox only after all requested disks are present.
    free_bitmap = memremap(BB_BOX + BB_MAIL_SIZE - BB_REPORT_SIZE,
                           BB_REPORT_SIZE, MEMREMAP_WB);
#if !defined(CONFIG_SMP) || defined(CONFIG_EXT4_FS)
    gate = memremap(BB_BOX + BB_GATE_OFFSET, PAGE_SIZE, MEMREMAP_WB);
#endif
    return misc_register(&mailbox);
}
device_initcall(bloodbox_register);
