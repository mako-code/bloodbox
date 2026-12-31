// A fork usually differs from the saved boot state of its image in less than
// a megabyte. Its template then holds only the changed pages and a map of the
// others. The branch copies the boot state while the source VM compares its
// memory with it, and adds the changes afterwards.
#define _GNU_SOURCE
#include "machine.h"
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#define BLOCK (2 * MIB)
#define LAYER_PAGES (512 * MIB / 4096)

// This record takes the place of the page hints of a complete template.
struct bb_layer {
    struct bb_file_id boot;
    uint64_t same[LAYER_PAGES / 64]; // pages to take from the boot state
};
_Static_assert(sizeof(struct bb_layer) <= RAM_OFFSET - HINT_OFFSET, "layer record overflow");

static int has(const uint64_t *bits, size_t page) {
    return bits[page / 64] >> (page % 64) & 1;
}

struct comparison {
    const struct machine *m;
    const uint8_t *boot;
    uint8_t *used; // in: pages with contents, out: pages to write
    uint64_t *same;
};

static int compare_block(void *arg, size_t index) {
    static const uint8_t zero[4096];
    const struct comparison *c = arg;
    size_t end = (index + 1) * BLOCK / 4096;
    if (end > c->m->size / 4096) end = c->m->size / 4096;
    for (size_t i = index * BLOCK / 4096; i < end; i++) {
        if (!c->used[i]) continue;
        const uint8_t *page = c->m->ram + i * 4096;
        if (!memcmp(page, c->boot + i * 4096, 4096)) c->same[i / 64] |= 1ull << (i % 64);
        else if (memcmp(page, zero, 4096)) continue;
        c->used[i] = 0;
    }
    return 0;
}

static int write_pages(struct machine *m, int fd, const uint8_t *used) {
    for (size_t i = 0, pages = m->size / 4096; i < pages;) {
        size_t first = i;
        while (i < pages && used[i]) i++;
        if (i == first) { i++; continue; }
        size_t n = (i - first) * 4096;
        if (pwrite(fd, m->ram + first * 4096, n, RAM_OFFSET + first * 4096) != (ssize_t)n) return -1;
        m->saved_bytes += n;
    }
    return 0;
}

// Returns 1 if the empty file now holds the layer, 0 if this VM needs a
// complete template and -1 after a failed write.
int bb_save_layer(struct machine *m, int fd) {
    const char *restore = getenv("BLOODBOX_RESTORE");
    struct stat s;
    // Without a name, the branch could not open the same boot state.
    if (m->boot < 0 || fstat(m->boot, &s) || !s.st_nlink || !m->prefetch ||
        (restore && strcmp(restore, "auto")) || m->size > sizeof ((struct bb_layer *)0)->same * 8 * 4096)
        return 0;
    size_t pages = m->size / 4096, kept = 0;
    int rc = 0;
    uint8_t *used = malloc(pages);
    struct bb_layer *layer = calloc(1, sizeof *layer);
    uint8_t *boot = mmap(NULL, m->size, PROT_READ, MAP_PRIVATE, m->boot, RAM_OFFSET);
    if (!used || !layer || boot == MAP_FAILED || bb_present(m, used, pages)) goto out;
    bb_skip_free(m, used);
    struct comparison job = {m, boot, used, layer->same};
    if (bb_spread((m->size + BLOCK - 1) / BLOCK, compare_block, &job)) goto out;
    for (size_t i = 0; i < pages; i++) kept += used[i] || has(layer->same, i);
    if (kept > BB_EAGER_LIMIT / 4096) goto out;
    layer->boot = bb_id(&s);
    rc = ftruncate(fd, RAM_OFFSET + m->size) || write_pages(m, fd, used) ||
         pwrite(fd, layer, sizeof *layer, HINT_OFFSET) != sizeof *layer ? -1 : 1;
out:
    if (boot != MAP_FAILED) munmap(boot, m->size);
    free(layer);
    free(used);
    return rc;
}

// Read one run of saved pages, each from the file that holds it.
int bb_read_saved(const struct machine *m, uint8_t *to, size_t offset, size_t bytes) {
    for (size_t past = offset + bytes; offset < past;) {
        size_t end = m->layer ? offset + 4096 : past;
        int same = m->layer && has(m->layer->same, offset / 4096);
        while (end < past && has(m->layer->same, end / 4096) == same) end += 4096;
        ssize_t n = end - offset;
        if (pread(same ? m->boot : m->origin, to, n, RAM_OFFSET + offset) != n) return -1;
        to += n;
        offset = end;
    }
    return 0;
}

// Turn a copied boot state into the source VM. Every page is the same as in
// the boot state, or in the template, or zero.
int bb_add_layer(struct machine *m, int fd) {
    struct stat s;
    size_t pages = m->size / 4096;
    struct bb_layer *layer = m->layer = malloc(sizeof *layer);
    m->boot = m->origin;
    m->origin = fd;
    m->extents = calloc(pages / 64, sizeof *m->extents);
    uint64_t *saved = calloc(pages / 64, sizeof *saved);
    int rc = -1;
    if (!layer || !m->extents || !saved || pages > LAYER_PAGES || fstat(m->boot, &s) ||
        pread(fd, layer, sizeof *layer, HINT_OFFSET) != sizeof *layer) goto out;
    struct bb_file_id id = bb_id(&s);
    if (memcmp(&id, &layer->boot, sizeof id) ||
        bb_checkpoint_data(fd, m->size, SIZE_MAX, m->extents) == SIZE_MAX ||
        bb_checkpoint_data(m->boot, m->size, SIZE_MAX, saved) == SIZE_MAX) goto out;
    for (size_t i = 0; i < pages;) {
        size_t first = i;
        while (i < pages && has(m->extents, i)) i++;
        if (i > first) {
            size_t offset = first * 4096, n = (i - first) * 4096;
            if (pread(fd, m->ram + offset, n, RAM_OFFSET + offset) != (ssize_t)n) goto out;
            bb_prefetch(m, 0, offset < LOW_RAM ? offset : offset + BB_HIGH_RAM - LOW_RAM, n);
            continue;
        }
        if (has(saved, i) && !has(layer->same, i)) memset(m->ram + i * 4096, 0, 4096);
        i++;
    }
    for (size_t i = 0; i < pages / 64; i++) m->extents[i] |= layer->same[i];
    rc = 0;
out:
    free(saved);
    return rc;
}
