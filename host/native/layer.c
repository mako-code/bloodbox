// A fork usually differs from the saved boot state of its image in less than
// a megabyte. Its template then holds only the changed pages and a map of the
// others. The branch copies the boot state while the source VM compares its
// memory with it, and adds the changes afterwards.
#define _GNU_SOURCE
#include "machine.h"
#include <stdlib.h>
#include <string.h>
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

// Somebody could still truncate or edit the file of a boot state in place.
static int intact(int fd, const struct bb_file_id *id, struct stat *s) {
    if (fstat(fd, s)) return 0;
    struct bb_file_id now = bb_id(s);
    return !memcmp(&now, id, sizeof now);
}

// Keep the boot state that this VM started from. Without it, forks get
// complete templates.
void bb_keep_boot(struct machine *m, int fd) {
    struct stat s;
    if (fd >= 0 && fstat(fd, &s)) { close(fd); fd = -1; }
    m->boot = fd;
    if (fd >= 0) m->boot_id = bb_id(&s);
}

// Whether a fork of this VM could start from its boot state.
int bb_layer_ready(const struct machine *m) {
    const char *restore = getenv("BLOODBOX_RESTORE");
    struct stat s;
    // Without a name, the branch could not open the same boot state.
    return m->boot >= 0 && intact(m->boot, &m->boot_id, &s) && s.st_nlink &&
        (!restore || !strcmp(restore, "auto")) && m->size / 4096 <= LAYER_PAGES;
}

struct comparison {
    const struct machine *m;
    uint8_t *used; // in: pages with contents, out: pages to write
    uint64_t *same;
};

static int compare_block(void *arg, size_t index) {
    enum { STEP = 4 }; // helper threads have small stacks
    static const uint8_t zero[4096];
    const struct comparison *c = arg;
    uint8_t boot[STEP * 4096];
    size_t end = (index + 1) * BLOCK / 4096;
    if (end > c->m->size / 4096) end = c->m->size / 4096;
    for (size_t first = index * BLOCK / 4096; first < end; first += STEP) {
        size_t past = first + STEP < end ? first + STEP : end, i = first;
        while (i < past && !c->used[i]) i++;
        if (i == past) continue;
        // A mapping of the file would raise SIGBUS after a truncation.
        ssize_t n = (past - i) * 4096;
        if (pread(c->m->boot, boot, n, RAM_OFFSET + i * 4096) != n) return -1;
        const uint8_t *saved = boot;
        for (; i < past; i++, saved += 4096) {
            if (!c->used[i]) continue;
            const uint8_t *page = c->m->ram + i * 4096;
            if (memcmp(page, zero, 4096)) {
                if (memcmp(page, saved, 4096)) continue;
                c->same[i / 64] |= 1ull << (i % 64);
            }
            c->used[i] = 0;
        }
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

// For a VM that is ready. Returns 1 if the empty file now holds the layer, 0
// if a complete template is better and -1 after a failed write.
int bb_save_layer(struct machine *m, int fd) {
    size_t pages = m->size / 4096, kept = 0;
    int rc = 0;
    uint8_t *used = malloc(pages);
    struct bb_layer *layer = calloc(1, sizeof *layer);
    if (!used || !layer || bb_present(m, used, pages)) goto out;
    bb_skip_free(m, used);
    struct comparison job = {m, used, layer->same};
    if (bb_spread((m->size + BLOCK - 1) / BLOCK, compare_block, &job)) goto out;
    for (size_t i = 0; i < pages; i++) kept += used[i] || has(layer->same, i);
    if (kept > BB_EAGER_LIMIT / 4096) goto out;
    layer->boot = m->boot_id;
    rc = ftruncate(fd, RAM_OFFSET + m->size) || write_pages(m, fd, used) ||
         pwrite(fd, layer, sizeof *layer, HINT_OFFSET) != sizeof *layer ? -1 : 1;
out:
    free(layer);
    free(used);
    return rc;
}

// A rewind needs the boot state as well.
int bb_check_layer(const struct machine *m) {
    struct stat s;
    return !m->layer || intact(m->boot, &m->layer->boot, &s) ? 0 : -1;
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
    bb_keep_boot(m, m->origin);
    m->origin = fd;
    m->extents = calloc(pages / 64, sizeof *m->extents);
    uint64_t *saved = calloc(pages / 64, sizeof *saved);
    int rc = -1;
    if (!layer || !m->extents || !saved || pages > LAYER_PAGES ||
        pread(fd, layer, sizeof *layer, HINT_OFFSET) != sizeof *layer) goto out;
    if (!intact(m->boot, &layer->boot, &s) ||
        bb_checkpoint_data(fd, m->size, SIZE_MAX, m->extents) == SIZE_MAX ||
        bb_checkpoint_data(m->boot, m->size, SIZE_MAX, saved) == SIZE_MAX) goto out;
    // With huge pages, an extent can reach beyond the written pages.
    for (size_t i = 0; i < pages / 64; i++) m->extents[i] &= ~layer->same[i];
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
