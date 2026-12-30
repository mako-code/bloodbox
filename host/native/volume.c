// Named disks are immutable. A guest writes to an unlinked file or a
// private mapping over an immutable volume, checkpoint or sealed template.
// Only the guest kernel interprets ext4 metadata. A checkpoint stores the
// complete raw disk immediately after RAM, including its sparse holes.
#define _GNU_SOURCE
#include "machine.h"
#include <errno.h>
#include <fcntl.h>
#include <linux/fs.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

static int new_disk(void) {
    char name[] = "state/.disk-XXXXXX";
    int fd = mkstemp(name);
    if (fd >= 0 && unlink(name)) {
        close(fd);
        return -1;
    }
    return fd;
}

// The destination range must be empty. Use sparse positional copies for
// memory templates, cross-filesystem copies and filesystems without reflinks.
static int copy_disk(int src, off_t from, int dst, off_t to, off_t size) {
    struct stat s;
    if (fstat(src, &s) || s.st_size < from + size || ftruncate(dst, to + size)) return -1;
    struct file_clone_range region = {
        .src_fd = src, .src_offset = from, .src_length = size, .dest_offset = to
    };
    if (!ioctl(dst, FICLONERANGE, &region)) return 1;
    const size_t chunk = 256 * 1024;
    uint8_t *buf = malloc(chunk);
    if (!buf) return -1;
    int rc = 0;
    for (off_t pos = from; pos < from + size;) {
        off_t start = lseek(src, pos, SEEK_DATA);
        if (start < 0 && errno == ENXIO) break;
        if (start >= from + size) break;
        off_t end = start < 0 ? -1 : lseek(src, start, SEEK_HOLE);
        if (start < pos || end <= start) {
            start = pos;
            end = from + size;
        }
        if (end > from + size) end = from + size;
        for (off_t at = start; at < end;) {
            size_t n = end - at > (off_t)chunk ? chunk : (size_t)(end - at);
            if (pread(src, buf, n, at) != (ssize_t)n ||
                pwrite(dst, buf, n, to + at - from) != (ssize_t)n) {
                rc = -1;
                break;
            }
            at += n;
        }
        if (rc) break;
        pos = end;
    }
    free(buf);
    return rc;
}

static int map_private(struct machine *m, struct bb_drive *d, int source, off_t offset) {
    if (!bb_can_scan()) return -1;
    // Keep an open description for each fresh drive. A later delete or
    // publication under the same name must not change what a save exports.
    // Embedded drives already have a stable reference in m->base.
    int origin = source == m->base ? -1 : fcntl(source, F_DUPFD_CLOEXEC, 3);
    if (source != m->base && origin < 0) return -1;
    void *view = mmap(NULL, d->size, PROT_READ | PROT_WRITE, MAP_PRIVATE, source, offset);
    if (view == MAP_FAILED) {
        if (origin >= 0) close(origin);
        return -1;
    }
    d->data = view;
    d->fd = -1;
    d->origin = origin;
    return 0;
}

static int map_file(struct bb_drive *d, int source, off_t offset) {
    size_t size = d->size;
    if (d->data && d->fd < 0) return -1;
    int fd = new_disk();
    if (fd < 0) return -1;
    if (copy_disk(source, offset, fd, 0, size) < 0) {
        close(fd);
        return -1;
    }
    // At rewind all vCPUs and devices have stopped. Replace only this
    // drive's own mapping, retaining its exact address and size. KVM
    // observes the new backing through the MMU notifier. Unregistering
    // the slot can also invalidate translations for unrelated guest RAM.
    int flags = MAP_SHARED | (d->data ? MAP_FIXED : 0);
    uint8_t *ptr = mmap(d->data, size, PROT_READ | PROT_WRITE, flags, fd, 0);
    if (ptr == MAP_FAILED) {
        close(fd);
        return -1;
    }
    if (d->data) close(d->fd);
    d->data = ptr;
    d->fd = fd;
    d->origin = -1;
    return 0;
}

static int prepare(struct machine *m, struct bb_drive *d, int source, off_t offset) {
    const char *mode = getenv("BLOODBOX_DISK_MODE");
    if (!d->size) return -1;
    if (mode && !strcmp(mode, "memory")) return map_private(m, d, source, offset);
    if ((mode && !strcmp(mode, "file")) || getenv("BLOODBOX_COPY_DISK"))
        return map_file(d, source, offset);
    if (mode && strcmp(mode, "auto")) return -1;
    // bb_channel validated this inherited template as either a sealed
    // memfd or the controller's unlinked read-only filesystem checkpoint.
    if (source == m->base && m->template_base && !map_private(m, d, source, offset)) return 0;
    return map_file(d, source, offset);
}

static void close_disk(struct bb_drive *d) {
    if (!d->data) return;
    munmap(d->data, d->size);
    if (d->fd >= 0) close(d->fd);
    if (d->origin >= 0) close(d->origin);
    d->data = NULL;
    d->fd = d->origin = -1;
}

void bb_volume_close(struct machine *m) {
    for (unsigned i = 0; i < m->drive_count; i++) close_disk(m->drive + i);
}

// Called only after all fresh machine setup has succeeded, before its first
// KVM_RUN. Hand off the original mappings. A private drive in a snapshot uses
// the old RAM base as its backing file, so retain an independent descriptor
// and the byte offset for later snapshots and disk exports. A failed reset
// must leave every drive with the old VM.
int bb_volume_adopt(struct machine *m, struct machine *previous) {
    int saved[BB_VIRT_DEVICES];
    if (!m->system || !previous->system || m->drive_count != previous->drive_count ||
        previous->mark || m->size != previous->size) return -1;
    for (unsigned i = 0; i < m->drive_count; i++) {
        const struct bb_drive *src = previous->drive + i;
        saved[i] = -1;
        if (src->fd < 0 && src->origin < 0) {
            saved[i] = fcntl(previous->base, F_DUPFD_CLOEXEC, 3);
            if (saved[i] < 0) {
                for (unsigned j = 0; j < i; j++) if (saved[j] >= 0) close(saved[j]);
                return -1;
            }
        }
    }
    for (unsigned i = 0; i < m->drive_count; i++) {
        struct bb_drive *d = m->drive + i;
        *d = previous->drive[i];
        if (saved[i] >= 0) {
            d->origin = saved[i];
            d->origin_offset = d->offset;
        }
    }
    previous->drive_count = 0;
    return 0;
}

off_t bb_image_size(struct machine *m) {
    off_t n = RAM_OFFSET + m->size;
    for (unsigned i = 0; i < m->drive_count; i++) n += m->drive[i].size;
    return n;
}

// Restore all drives from one immutable descriptor. The original source
// paths may have been deleted, and are never reopened during restore.
int bb_volume_prepare(struct machine *m) {
    off_t at = RAM_OFFSET + m->size;
    for (unsigned i = 0; i < m->drive_count; i++) {
        struct bb_drive *d = m->drive + i;
        if (!i) d->size = m->files.volume.size;
        d->offset = at;
        if (!d->size || prepare(m, d, m->base, at)) return -1;
        at += d->size;
    }
    return 0;
}

static int open_disk(struct machine *m, unsigned index, const char *path) {
    int fd = bb_open_file(path);
    if (fd < 0) return -1;
    struct stat s;
    int rc = -1;
    if (!fstat(fd, &s) && S_ISREG(s.st_mode) && s.st_uid == geteuid() && !(s.st_mode & 0077) &&
        s.st_size >= 32 * MIB && (uint64_t)s.st_size <= BB_MAX_VOLUME && !(s.st_size % MIB)) {
        struct bb_drive *d = m->drive + index;
        if (!index) m->files.volume = bb_id(&s);
        d->offset = bb_image_size(m);
        d->size = s.st_size;
        rc = prepare(m, d, fd, 0);
    }
    close(fd);
    return rc;
}

int bb_volume_start(struct machine *m, const char *path, const char *extra) {
    if (!*path) return *extra ? -1 : 0;
    m->drive_count = 1;
    if (m->base < 0 && open_disk(m, 0, path)) return -1;
    while (*extra) {
        size_t len = strcspn(extra, ",");
        if (!m->system || m->drive_count >= BB_VIRT_DEVICES || !len || len > 48 ||
            strspn(extra, "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-") != len)
            return -1;
        char name[80];
        snprintf(name, sizeof name, "state/volume.%.*s.ext4", (int)len, extra);
        unsigned index = m->drive_count++;
        if (m->base < 0 && open_disk(m, index, name)) return -1;
        extra += len;
        if (*extra && !*++extra) return -1;  // reject trailing commas
    }
    if (m->base < 0) return 0;
    return bb_embedded_volume(m) || bb_volume_prepare(m) ? -1 : 0;
}

// Each private disk has a two-level bitmap of pages owned by this VM.
static size_t next_change(const uint64_t *map, size_t pages, size_t at) {
    const size_t words = pages / 64;
    const uint64_t *index = map + words;
    size_t word = at / 64;
    uint64_t left = map[word] & (~0ull << (at % 64));
    if (left) return word * 64 + __builtin_ctzll(left);
    // One 64-bit directory read skips up to 16 MiB of unchanged disk.
    if (++word == words) return pages;
    size_t group = word / 64;
    left = index[group] & (~0ull << (word % 64));
    while (!left) {
        if (++group * 64 >= words) return pages;
        left = index[group];
    }
    word = group * 64 + __builtin_ctzll(left);
    return word * 64 + __builtin_ctzll(map[word]);
}

static size_t run_end(const uint64_t *map, size_t first, size_t limit) {
    size_t i = first + 1;
    while (i < limit && ((map[i/64] >> (i%64)) & 1)) i++;
    return i;
}

static int write_changes(size_t pages, const uint64_t *map, const uint8_t *source,
                         int fd, off_t offset) {
    for (size_t i = 0; i < pages;) {
        size_t first = next_change(map, pages, i);
        if (first == pages) break;
        i = run_end(map, first, pages-first < 16384 ? pages : first+16384);
        size_t start = first * 4096, bytes = (i - first) * 4096;
        if (pwrite(fd, source + start, bytes, offset + start) != (ssize_t)bytes) return -1;
    }
    return 0;
}

static int copy_drive(struct machine *m, struct bb_drive *d, int destination, off_t offset) {
    size_t bytes = d->size;
    if (d->fd >= 0) {
        int cloned = copy_disk(d->fd, 0, destination, offset, bytes);
        // A reflink write-protects every page of the live mapping. Tell the
        // compact guest's block driver to request writable ranges again.
        if (cloned == 1 && !m->system && m->box) BB_GATE(m->box)->volume_hints = 0;
        return cloned;
    }
    uint64_t *map = bb_private_pages(d->data, bytes);
    if (!map) return -1;
    int rc = d->origin >= 0 ? copy_disk(d->origin, d->origin_offset, destination, offset, bytes)
                           : copy_disk(m->base, d->offset, destination, offset, bytes);
    if (rc >= 0 && write_changes(bytes / 4096, map, d->data, destination, offset))
        rc = -1;
    free(map);
    return rc;
}

int bb_volume_copy(struct machine *m, int destination) {
    for (unsigned i = 0; i < m->drive_count; i++) {
        struct bb_drive *d = m->drive + i;
        if (copy_drive(m, d, destination, d->offset) < 0) return -1;
    }
    return 0;
}

// A run describes bytes in the original guest address space. A null
// source means we need to copy it. Merge adjacent new writes so a full
// rewrite of a previously fragmented disk only needs one run.
static int add_run(struct disk_mark *mark, size_t first, size_t past, const uint8_t *saved) {
    size_t len = (past - first) * 4096;
    if (saved) mark->shared += len;
    else {
        mark->bytes += len;
        if (mark->count) {
            struct disk_run *last = mark->runs + mark->count - 1;
            if (!last->saved && last->past == first) {
                last->past = past;
                return 0;
            }
        }
    }
    if (mark->count == mark->capacity) {
        size_t cap = mark->capacity ? 2 * mark->capacity : 8;
        struct disk_run *p = reallocarray(mark->runs, cap, sizeof *p);
        if (!p) return -1;
        mark->runs = p;
        mark->capacity = cap;
    }
    mark->runs[mark->count++] = (struct disk_run){first, past, saved};
    return 0;
}

// Intersect the live private pages with the parent's sorted run list.
// Every inherited run points straight at its immutable data. The parent
// outlives its children, including an internal transaction on top.
static int disk_runs(struct disk_mark *mark, const struct disk_mark *parent,
                     const struct bb_drive *d, const uint64_t *map) {
    size_t pages = d->size / 4096, old = 0;
    _Static_assert(BB_MAX_VOLUME / 4096 <= UINT32_MAX, "disk range overflow");
    for (size_t i = 0; i < pages;) {
        i = next_change(map, pages, i);
        if (i == pages) break;
        size_t past = run_end(map, i, pages);
        while (i < past) {
            while (parent && old < parent->count && parent->runs[old].past <= i) ++old;
            const struct disk_run *r = parent && old < parent->count ? parent->runs + old : NULL;
            if (!r || r->first > i) {
                size_t stop = r && r->first < past ? r->first : past;
                if (add_run(mark, i, stop, NULL)) return -1;
                i = stop;
                continue;
            }
            size_t stop = r->past < past ? r->past : past;
            size_t first = i;
            int same = 0;
            for (; i < stop; ++i) {
                int equal = !memcmp(d->data + i*4096, r->saved + (i-r->first)*4096, 4096);
                if (equal != same && first < i) {
                    if (add_run(mark, first, i, same ? r->saved + (first-r->first)*4096 : NULL))
                        return -1;
                    first = i;
                }
                same = equal;
            }
            if (add_run(mark, first, i, same ? r->saved + (first-r->first)*4096 : NULL)) return -1;
        }
    }
    return 0;
}

static int mark_drive(struct machine *m, struct bb_drive *d, struct disk_mark *mark,
                      const struct disk_mark *parent) {
    if (d->fd >= 0) {
        mark->fd = new_disk();
        if (mark->fd < 0 || copy_drive(m, d, mark->fd, 0) < 0) return -1;
        struct stat st;
        if (fstat(mark->fd, &st)) return -1;
        mark->bytes = (uint64_t)st.st_blocks * 512;
        return 0;
    }
    uint64_t *map = bb_private_pages(d->data, d->size);
    if (!map) return -1;
    int rc = disk_runs(mark, parent, d, map);
    free(map);
    if (rc || !mark->bytes) return rc;
    mark->data = mmap(NULL, mark->bytes, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (mark->data == MAP_FAILED) return -1;
    size_t pos = 0;
    for (size_t i = 0; i < mark->count; i++) {
        struct disk_run *r = mark->runs + i;
        if (r->saved) continue;
        size_t len = (size_t)(r->past-r->first)*4096;
        memcpy(mark->data+pos, d->data+(size_t)r->first*4096, len);
        r->saved = mark->data+pos;
        pos += len;
    }
    return pos == mark->bytes ? 0 : -1;
}

int bb_volume_mark(struct machine *m, struct disk_mark *mark, const struct disk_mark *parent) {
    for (unsigned i = 0; i < m->drive_count; i++)
        if (mark_drive(m, m->drive + i, mark + i, parent ? parent + i : NULL)) return -1;
    return 0;
}

void bb_volume_forget(struct machine *m, struct disk_mark *mark) {
    for (unsigned i = 0; i < m->drive_count; i++, mark++) {
        if (mark->fd >= 0) close(mark->fd);
        if (mark->data && mark->data != MAP_FAILED) munmap(mark->data, mark->bytes);
        free(mark->runs);
    }
}

// For large disks keep the existing private mapping at saved offsets.
// Only pages dirtied outside those ranges need to revert to the image.
static int discard_new_writes(const struct bb_drive *d, const struct disk_mark *mark,
                              const uint64_t *map) {
    size_t old = 0, pages = d->size/4096;
    for (size_t i = 0; i < pages;) {
        i = next_change(map, pages, i);
        if (i == pages) break;
        while (old < mark->count && mark->runs[old].past <= i) ++old;
        const struct disk_run *r = old < mark->count ? mark->runs + old : NULL;
        if (r && r->first <= i) {
            i = r->past;
            continue;
        }
        size_t end = run_end(map, i, r ? r->first : pages);
        if (madvise(d->data + i*4096, (end-i)*4096, MADV_DONTNEED)) return -1;
        i = end;
    }
    return 0;
}

static int reset_private(const struct bb_drive *d, const struct disk_mark *mark) {
    if (!mark || !mark->count) return madvise(d->data, d->size, MADV_DONTNEED);
    int compare = mark->bytes + mark->shared >= 256*1024;
    uint64_t *map = compare ? bb_private_pages(d->data, d->size) : NULL;
    if (!map) {
        compare = 0;
        if (madvise(d->data, d->size, MADV_DONTNEED)) return -1;
    } else {
        int rc = discard_new_writes(d, mark, map);
        free(map);
        if (rc) return -1;
    }
    for (size_t i = 0; i < mark->count; ++i) {
        const struct disk_run *r = mark->runs + i;
        uint8_t *live = d->data + (size_t)r->first*4096;
        size_t len = (size_t)(r->past-r->first)*4096;
        for (size_t pos = 0; pos < len;) {
            size_t n = compare && len-pos > 65536 ? 65536 : len-pos;
            if (!compare || memcmp(live+pos, r->saved+pos, n))
                memcpy(live+pos, r->saved+pos, n);
            pos += n;
        }
    }
    return 0;
}

static int reset_drive(struct machine *m, struct bb_drive *d, const struct disk_mark *mark) {
    if (d->fd < 0) return reset_private(d, mark);
    // A replacement failure propagates through bb_reset and terminates
    // the VM. Never allow a partial multi-drive rewind to resume.
    return mark ? map_file(d, mark->fd, 0) : map_file(d, m->base, d->offset);
}

int bb_volume_reset(struct machine *m, const struct disk_mark *mark) {
    for (unsigned i = 0; i < m->drive_count; i++)
        if (reset_drive(m, m->drive + i, mark ? mark + i : NULL)) return -1;
    return 0;
}

int bb_volume_publish(struct machine *m, unsigned index, const char *path) {
    if (index >= m->drive_count) return -1;
    char tmp[] = "state/.volume-XXXXXX";
    int fd = mkstemp(tmp);
    if (fd < 0) return -1;
    int cloned = copy_drive(m, m->drive + index, fd, 0);
    int ok = cloned >= 0 && !fdatasync(fd);
    if (close(fd) || !ok || renameat2(AT_FDCWD, tmp, AT_FDCWD, path, RENAME_NOREPLACE)) {
        int exists = ok && errno == EEXIST;
        unlink(tmp);
        return exists ? -3 : -1;
    }
    int dir = open("state", O_DIRECTORY | O_RDONLY | O_CLOEXEC);
    if (dir < 0) return -1;
    int rc = fsync(dir);
    close(dir);
    return rc ? -1 : cloned;
}
