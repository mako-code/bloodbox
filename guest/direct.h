// SPDX-License-Identifier: GPL-2.0-only
// The direct kernel serves EROFS file data out of the immutable image slot.
// The metadata path still uses image_io. There is no writable DAX mapping.
#include <linux/dax.h>
#include <linux/memremap.h>

static struct dev_pagemap root_map = {
    .type = MEMORY_DEVICE_FS_DAX,
    .nr_range = 1,
};

static long root_access(struct dax_device *device, pgoff_t index, long pages,
                        enum dax_access_mode mode, void **address, unsigned long *pfn)
{
    struct bb_image *img = dax_get_private(device);
    unsigned long count = img->len >> PAGE_SHIFT;

    if (mode != DAX_ACCESS)
        return -EROFS;
    if (index >= count || pages <= 0)
        return -ERANGE;
    if (address)
        *address = img->ptr + (index << PAGE_SHIFT);
    if (pfn)
        *pfn = (root_map.range.start >> PAGE_SHIFT) + index;
    if (read_ahead)
        hint_windows(img, index << PAGE_SHIFT, PAGE_SIZE);
    return min_t(long, pages, count - index);
}

static int root_zero(struct dax_device *dev, pgoff_t index, size_t count)
{
    return -EROFS;
}

static const struct dax_operations root_ops = {
    .direct_access = root_access,
    .zero_page_range = root_zero,
};

static int __init register_direct(struct gendisk *disk)
{
    struct dax_device *dax;
    int err;

    if (!IS_ALIGNED(root.len, SZ_2M))
        return -EINVAL;
    root_map.range.start = BB_DISK(wide);
    root_map.range.end = root_map.range.start + root.len - 1;
    root.ptr = memremap_pages(&root_map, 0);
    if (IS_ERR(root.ptr))
        return PTR_ERR(root.ptr);

    dax = alloc_dax(&root, &root_ops);
    if (IS_ERR(dax)) {
        err = PTR_ERR(dax);
        goto unmap;
    }
    set_dax_synchronous(dax);
    err = dax_add_host(dax, disk);
    if (err)
        goto release;

    // At most 32 KiB per root. Independent of file size or page order,
    // issue at most one stage-2 hint per window over the VM's lifetime.
    if (read_ahead)
        root_seen = bitmap_zalloc(root.len >> BB_WINDOW_SHIFT, GFP_KERNEL);
    err = add_disk(disk);
    if (!err)
        return 0;
    bitmap_free(root_seen);
    dax_remove_host(disk);
release:
    kill_dax(dax);
    put_dax(dax);
unmap:
    memunmap_pages(&root_map);
    return err;
}
