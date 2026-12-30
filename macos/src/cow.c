/* The disposable disk: a shared read-only base image plus whatever this VM wrote, kept as 4 KiB blocks in private files.
 *
 * A map leads from disk clusters to blocks. Marks share the map copy-on-write and every block counts the maps that lead
 * to it, so a mark or a rewind needs no file operation at all. A block that something else still needs is never
 * overwritten: the new content goes to another block. Blocks that nobody needs any more are reused, and free space at the
 * end of the file is returned.
 *
 * While there are savepoints, a block that is written gets no place of its own if one with the same content is there already.
 *
 * What a snapshot gets are only the blocks that lead to the present state: copied, or in a clone of the file from which all others are
 * cut out. They are gone from the files that way, not wiped from the drive.
 *
 * Exactly one file, the current store, is ever written. macOS can stall writes to a file for seconds after cloning it, so
 * when a snapshot clones the current store, a new empty one takes its place and the old one is only read from then on.
 * A snapshot that this VM was restored from is such a read-only store too. A read-only store is closed with its last block.
 *
 * Called with vm.mu held or while no vCPU runs. */
#include "vmm.h"
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define COW 4096u
#define LEAD 256u     /* Every block file starts with one block of zeros and a hole up to 1 MiB: macOS 27.3 takes writes to a
                       * file with a hole about 40% faster than to a dense one (bench/hostfile.c). */
#define NODE 1024u     /* clusters per node, i.e. 4 MiB of disk */
#define IDX_BITS 26
#define IDX_MAX ((1u << IDX_BITS) - 1) /* 256 GiB per store */
#ifndef COW_TEST      /* tests/cow_test.c uses small limits */
#define STORES 64u     /* number 0 stands for the base image */
#define TRUNCATE_MIN 4096u /* return free blocks at the end of the file from 16 MiB */
#define COPY_MAX 8192u     /* snapshots copy up to 32 MiB of blocks and clone beyond */
#endif

struct node { uint32_t refs, slot[NODE]; }; /* slot: store << IDX_BITS | block, or 0 for the base image */
struct cow_map { uint64_t bytes, n; struct node *node[]; };
struct store { int fd; dev_t dev; ino_t ino; uint16_t *refs; uint32_t cap, high, used, hint, peak; };
struct blob { uint64_t bytes; uint32_t nodes, stores; };
struct blob_node { uint32_t at, slot[NODE]; };

static struct store st[STORES]; /* in use when refs is set */
static uint32_t cur;            /* 0: this VM has no copy-on-write disk */
static struct cow_map *live;

int disk_rw(int fd, struct iovec *v, int n, uint64_t off, bool wr)
{
    while (n) {
        ssize_t r = wr ? pwritev(fd, v, n, (off_t)off) : preadv(fd, v, n, (off_t)off);
        if (r < 0 && errno == EINTR) continue;
        if (r < 0) return -1;
        if (r == 0) { /* past EOF: the tail of an unaligned archive reads as zeros */
            if (wr) return -1;
            for (int i = 0; i < n; i++) memset(v[i].iov_base, 0, v[i].iov_len);
            return 0;
        }
        off += (uint64_t)r;
        while (n && (size_t)r >= v->iov_len) { r -= (ssize_t)v->iov_len; v++; n--; }
        if (n && r) { v->iov_base = (char *)v->iov_base + r; v->iov_len -= (size_t)r; }
    }
    return 0;
}
/* The part [skip, skip + len) of v as a new vector. */
static int slice(const struct iovec *v, int n, uint64_t skip, uint64_t len, struct iovec *out)
{
    int k = 0;
    for (int i = 0; i < n && len; i++) {
        if (skip >= v[i].iov_len) { skip -= v[i].iov_len; continue; }
        uint64_t m = v[i].iov_len - skip;
        if (m > len) m = len;
        out[k++] = (struct iovec){(char *)v[i].iov_base + skip, m};
        len -= m; skip = 0;
    }
    return k;
}

/* ---- stores ---- */
static bool grow(struct store *s, uint32_t cap)
{
    uint16_t *p = realloc(s->refs, cap * sizeof *p);
    if (!p) return false;
    memset(p + s->cap, 0, (cap - s->cap) * sizeof *p);
    s->refs = p; s->cap = cap;
    return true;
}
static uint32_t add_store(int fd, uint32_t cap)
{
    struct stat b;
    uint32_t i = 1;
    while (i < STORES && st[i].refs) i++;
    if (i == STORES || fstat(fd, &b)) return 0;
    st[i] = (struct store){.fd = fd, .dev = b.st_dev, .ino = b.st_ino};
    return grow(&st[i], cap ? cap : 1) ? i : 0;
}
static void close_store(uint32_t i) { close(st[i].fd); free(st[i].refs); st[i] = (struct store){.fd = -1}; }
static uint32_t block_new(void)
{
    struct store *s = &st[cur];
    for (bool wrapped = false;;) {
        while (s->hint < s->high && s->refs[s->hint]) s->hint++;
        if (s->hint < s->high) break;
        if (!wrapped && s->high - s->used > s->high / 2) { wrapped = true; s->hint = 0; continue; } /* half free: worth a scan */
        if (s->high >= IDX_MAX - 1 || (s->high == s->cap && !grow(s, s->cap < 4096 ? 4096 : s->cap * 2 > IDX_MAX ? IDX_MAX : s->cap * 2))) return 0;
        s->high++;
        if (s->high > s->peak) s->peak = s->high;
        break;
    }
    s->refs[s->hint] = 1;
    s->used++;
    return cur << IDX_BITS | s->hint++;
}
static void block_ref(uint32_t slot) { if (slot) st[slot >> IDX_BITS].refs[slot & IDX_MAX]++; }
static void block_drop(uint32_t slot)
{
    if (!slot) return;
    struct store *s = &st[slot >> IDX_BITS];
    if (--s->refs[slot & IDX_MAX]) return;
    if (!--s->used && slot >> IDX_BITS != cur) close_store(slot >> IDX_BITS);
}
static void give_back(void)
{
    struct store *s = &st[cur];
    while (s->high && !s->refs[s->high - 1]) s->high--;
    if (s->hint > s->high) s->hint = s->high;
    if (s->peak - s->high >= TRUNCATE_MIN && !ftruncate(s->fd, (off_t)(s->high + LEAD) * COW)) s->peak = s->high;
}

/* ---- maps ---- */
static struct cow_map *map_new(uint64_t bytes)
{
    uint64_t n = (bytes + (uint64_t)NODE * COW - 1) / ((uint64_t)NODE * COW);
    struct cow_map *m = calloc(1, sizeof *m + n * sizeof m->node[0]);
    if (m) { m->bytes = bytes; m->n = n; }
    return m;
}
static struct cow_map *map_share(const struct cow_map *m)
{
    struct cow_map *c = map_new(m->bytes);
    for (uint64_t i = 0; c && i < m->n; i++) if ((c->node[i] = m->node[i])) c->node[i]->refs++;
    return c;
}
static void map_drop(struct cow_map *m)
{
    for (uint64_t i = 0; m && i < m->n; i++) {
        struct node *d = m->node[i];
        if (!d || --d->refs) continue;
        for (uint32_t k = 0; k < NODE; k++) block_drop(d->slot[k]);
        free(d);
    }
    free(m);
}
/* The node of the live map as one that may be changed. */
static struct node *own_node(uint64_t i)
{
    struct node *d = live->node[i], *c;
    if (d && d->refs == 1) return d;
    if (!(c = calloc(1, sizeof *c))) return NULL;
    if (d) {
        memcpy(c->slot, d->slot, sizeof c->slot);
        for (uint32_t k = 0; k < NODE; k++) block_ref(c->slot[k]);
        d->refs--;
    }
    c->refs = 1;
    return live->node[i] = c;
}
static uint32_t slot_of(const struct cow_map *m, uint64_t c) { const struct node *d = m->node[c / NODE]; return d ? d->slot[c % NODE] : 0; }
static int slot_fd(uint32_t slot) { return slot ? st[slot >> IDX_BITS].fd : vm.cfg.disk_fd[0]; }
static uint64_t slot_off(uint32_t slot, uint64_t c) { return (slot ? (slot & IDX_MAX) + LEAD : c) * (uint64_t)COW; }
static bool follows(uint32_t next, uint32_t slot, uint64_t k) { return slot ? next == slot + k : !next; }

static void lead_in(int fd) { static const char zero[COW]; pwrite(fd, zero, COW, 0); } /* only speed depends on it */
bool cow_on(void) { return cur != 0; }
void cow_open(int fd) { lead_in(fd); if (!(cur = add_store(fd, 0))) fatal("out of memory"); }
void cow_reset(uint64_t bytes)
{
    struct cow_map *old = live;
    if (!(live = map_new(bytes))) fatal("out of memory");
    map_drop(old);
    give_back();
}
struct cow_map *cow_keep(void) { return map_share(live); }
bool cow_use(const struct cow_map *m)
{
    struct cow_map *c = map_share(m), *old = live;
    if (!c) return false;
    live = c;
    map_drop(old);
    give_back();
    return true;
}
void cow_drop(struct cow_map *m) { if (!m) return; map_drop(m); give_back(); }

/* ---- guest requests. The caller has checked that they lie within the disk. ---- */
static int cow_read(const struct iovec *v, int n, uint64_t off, uint64_t bytes)
{
    struct iovec t[QUEUE_SIZE];
    for (uint64_t at = off, end = off + bytes; at < end; ) {
        uint64_t c = at / COW, k = 1;
        uint32_t slot = slot_of(live, c);
        while ((c + k) * COW < end && follows(slot_of(live, c + k), slot, k)) k++;
        uint64_t to = (c + k) * COW < end ? (c + k) * COW : end;
        if (disk_rw(slot_fd(slot), t, slice(v, n, at - off, to - at, t), slot_off(slot, c) + at % COW, false)) return -1;
        at = to;
    }
    return 0;
}
/* Up to BATCH clusters. The map changes only after all data has been written, so an error leaves the old content. */
#define BATCH 256
/* Blocks written since the first savepoint, by content. An entry may be out of date, so the block itself is always compared. */
#define SAME 16384u
#define SHARE_MAX 1000u /* clusters of one map that one block may stand for: with all maps there are, a count stays below 65536 */
static struct same { uint64_t hash; uint32_t slot; } *same;
void cow_same(bool on)
{
    if (on == (same != NULL)) return;
    if (on) same = calloc(SAME, sizeof *same); /* without it nothing is shared, that is all */
    else { free(same); same = NULL; }
}
static uint64_t hash_of(const uint8_t *p)
{
    const uint64_t k = 0x9e3779b97f4a7c15ull;
    uint64_t h[4] = {k, k ^ 1, k ^ 2, k ^ 3}, w[4];
    for (size_t i = 0; i < COW; i += 32) { memcpy(w, p + i, 32); for (int j = 0; j < 4; j++) h[j] = (h[j] ^ w[j]) * k, h[j] ^= h[j] >> 29; }
    uint64_t r = 0;
    for (int j = 0; j < 4; j++) r = (r ^ h[j]) * k, r ^= r >> 32;
    return r;
}
/* The cluster at byte at of v, if it is in one piece. */
static const uint8_t *piece(const struct iovec *v, int n, uint64_t at)
{
    for (int i = 0; i < n; at -= v[i++].iov_len) if (at < v[i].iov_len) return v[i].iov_len - at >= COW ? (const uint8_t *)v[i].iov_base + at : NULL;
    return NULL;
}
static uint32_t find_same(const uint8_t *p, uint64_t h)
{
    uint32_t slot = same[h % SAME].slot;
    struct store *s = &st[slot >> IDX_BITS];
    uint8_t b[COW];
    struct iovec in = {b, COW};
    if (!slot || same[h % SAME].hash != h || !s->refs || (slot & IDX_MAX) >= s->high || !s->refs[slot & IDX_MAX] || s->refs[slot & IDX_MAX] > SHARE_MAX) return 0;
    return disk_rw(s->fd, &in, 1, slot_off(slot, 0), false) || memcmp(b, p, COW) ? 0 : slot;
}
static int cow_write(const struct iovec *v, int n, uint64_t skip, uint64_t off, uint64_t bytes)
{
    struct iovec t[QUEUE_SIZE];
    uint32_t to[BATCH];
    bool fresh[BATCH], shared[BATCH];
    uint64_t hash[BATCH];
    uint64_t first = off / COW, end = off + bytes, count = (end + COW - 1) / COW - first, got = 0;
    int r = -1;
    for (; got < count; got++) {
        uint64_t c = first + got;
        struct node *d = own_node(c / NODE);
        if (!d) goto out;
        uint32_t old = d->slot[c % NODE];
        const uint8_t *all = same && c * COW >= off && (c + 1) * COW <= end ? piece(v, n, skip + c * COW - off) : NULL;
        hash[got] = all ? hash_of(all) : 0;
        shared[got] = false;
        if (all && (to[got] = find_same(all, hash[got]))) {
            bool here = false; /* not one that this very request is about to write */
            for (uint64_t i = 0; i < got && !here; i++) here = !shared[i] && to[i] == to[got];
            if (!here) { block_ref(to[got]); shared[got] = fresh[got] = true; continue; }
        }
        fresh[got] = !old || old >> IDX_BITS != cur || st[cur].refs[old & IDX_MAX] != 1;
        if (!(to[got] = fresh[got] ? block_new() : old)) goto out;
        if (fresh[got] && (c * COW < off || (c + 1) * COW > end)) { /* covers a part only: bring the rest along */
            uint8_t b[COW];
            struct iovec in = {b, COW}, o = {b, COW};
            if (disk_rw(slot_fd(old), &in, 1, slot_off(old, c), false) || disk_rw(st[cur].fd, &o, 1, slot_off(to[got], c), true)) { got++; goto out; }
        }
    }
    for (uint64_t i = 0, k; i < count; i += k) {
        for (k = 1; i + k < count && to[i + k] == to[i] + k && !shared[i] && !shared[i + k]; k++) {}
        if (shared[i]) continue;
        uint64_t a = i ? (first + i) * COW : off, z = i + k < count ? (first + i + k) * COW : end;
        if (disk_rw(st[cur].fd, t, slice(v, n, skip + a - off, z - a, t), slot_off(to[i], 0) + a % COW, true)) goto out;
    }
    r = 0;
    for (uint64_t i = 0; i < count; i++) if (hash[i] && !shared[i]) same[hash[i] % SAME] = (struct same){hash[i], to[i]};
out:
    for (uint64_t i = 0; i < got; i++) {
        if (!fresh[i]) continue;
        uint32_t *s = &live->node[(first + i) / NODE]->slot[(first + i) % NODE], old = *s;
        if (r) { block_drop(to[i]); continue; }
        *s = to[i];
        block_drop(old);
    }
    return r;
}
int cow_rw(const struct iovec *v, int n, uint64_t off, uint64_t bytes, bool wr)
{
    if (!wr) return bytes ? cow_read(v, n, off, bytes) : 0;
    for (uint64_t done = 0, k; done < bytes; done += k) {
        k = (uint64_t)BATCH * COW - (off + done) % COW;
        if (k > bytes - done) k = bytes - done;
        if (cow_write(v, n, done, off + done, k)) return -1;
    }
    return 0;
}

/* ---- snapshots ---- */
/* Which blocks of store s the live map leads to. Returns 1 plus the number of the last one. */
static uint32_t used_by_live(uint32_t s, uint8_t *mark)
{
    uint32_t end = 0;
    for (uint64_t i = 0; i < live->n; i++) for (uint32_t k = 0; live->node[i] && k < NODE; k++) {
        uint32_t slot = live->node[i]->slot[k], b = slot & IDX_MAX;
        if (slot >> IDX_BITS != s || !slot) continue;
        mark[b] = 1;
        if (b >= end) end = b + 1;
    }
    return end;
}
/* Decide how to save the live map: clone[0..*n) are files to clone, or *n is 0 and cow_export() copies. Returns whether
 * the running VM should go on with that copy, to be rid of files that are mostly out of date or hard to clean. */
bool cow_plan(int clone[COW_FILES], int *n)
{
    uint64_t blocks = 0, held = 0, runs = 0, holes = 0;
    bool used[STORES] = {false}, room = false;
    *n = 0;
    for (uint64_t i = 0; i < live->n; i++) for (uint32_t k = 0, last = 0; live->node[i] && k < NODE; k++) {
        uint32_t s = live->node[i]->slot[k];
        if (s) { blocks++; used[s >> IDX_BITS] = true; runs += !last || s != last + 1; }
        last = s;
    }
    int files = 0;
    for (uint32_t i = 1; i < STORES; i++) { if (used[i]) { files++; held += st[i].high; } if (!st[i].refs) room = true; }
    bool copy = blocks <= COPY_MAX || files > COW_FILES || !room || held > 2 * blocks + 4 * COPY_MAX;
    for (uint32_t i = 1; i < STORES && !copy; i++) if (used[i]) {
        uint8_t *mark = calloc(st[i].high + 1, 1);
        if (!mark) { copy = true; break; }
        for (uint32_t b = 0, end = used_by_live(i, mark); b < end; b++) holes += !mark[b] && mark[b + 1];
        free(mark);
    }
    /* Measured: 8 us for a hole; for a copy 1.5 us per run and 0.5 us per block. Copying also gets rid of what only the past needed. */
    if (copy || 8 * holes > (3 * runs + blocks) / 2) return blocks > COPY_MAX || files > COW_FILES;
    for (uint32_t i = 1; i < STORES; i++) if (used[i]) clone[(*n)++] = st[i].fd;
    return false;
}
/* Which parts of the clones, in the order of cow_plan(), have to go: found at once, and cut out by cow_cut() while the VM goes on. */
struct cow_holes { size_t n, cap; int files, e; struct { uint32_t file, at, len; } h[]; };
struct cow_holes *cow_holes(int n, const int *fd)
{
    struct cow_holes *o = calloc(1, sizeof *o + 64 * sizeof o->h[0]);
    int f = 0;
    if (!o) return NULL;
    o->cap = 64;
    for (uint32_t i = 1; i < STORES && f < n; i++) {
        uint8_t *mark = st[i].refs ? calloc(st[i].high + 1, 1) : NULL;
        uint32_t end = mark ? used_by_live(i, mark) : 0;
        if (st[i].refs && !mark) o->e = ENOMEM;
        for (uint32_t b = 0, k; b < end && !o->e; b += k) {
            for (k = 1; b + k < end && mark[b + k] == mark[b]; k++) {}
            if (mark[b]) continue;
            if (o->n == o->cap) {
                struct cow_holes *p = realloc(o, sizeof *o + 2 * o->cap * sizeof o->h[0]);
                if (!p) { o->e = ENOMEM; break; }
                o = p; o->cap *= 2;
            }
            o->h[o->n].file = (uint32_t)f; o->h[o->n].at = b; o->h[o->n++].len = k;
        }
        free(mark);
        if (!end) continue;
        if (!o->e && ftruncate(fd[f], (off_t)(end + LEAD) * COW)) o->e = errno;
        f++;
    }
    o->files = f;
    return o;
}
int cow_cut(struct cow_holes *o, const int *fd)
{
    int e = o ? o->e : ENOMEM;
    for (int f = 0; o && f < o->files && !e; f++) { /* nothing of ours is there, but the file may come from elsewhere */
        struct fpunchhole p = {.fp_offset = COW, .fp_length = (off_t)(LEAD - 1) * COW};
        if (fcntl(fd[f], F_PUNCHHOLE, &p)) e = errno;
    }
    for (size_t i = 0; o && i < o->n && !e; i++) {
        struct fpunchhole p = {.fp_offset = (off_t)(o->h[i].at + LEAD) * COW, .fp_length = (off_t)o->h[i].len * COW};
        if (fcntl(fd[o->h[i].file], F_PUNCHHOLE, &p)) e = errno;
    }
    free(o);
    return e;
}
static bool flush(int fd, char *buf, uint32_t *full, uint32_t at)
{
    struct iovec o = {buf, *full * (size_t)COW};
    uint64_t to = ((uint64_t)at - *full + LEAD) * COW;
    *full = 0;
    return disk_rw(fd, &o, 1, to, true);
}
/* Serialize the live map in terms of the n files just cloned, or copy all blocks to fd first. */
int cow_export(int n, int fd, uint8_t **out, size_t *len)
{
    uint32_t nodes = 0, number[STORES] = {0}, at = 0, full = 0; /* blocks that buf holds, the last before at */
    for (uint64_t i = 0; i < live->n; i++) nodes += live->node[i] != NULL;
    *len = sizeof(struct blob) + nodes * sizeof(struct blob_node);
    enum { CHUNK = 256 };
    if (!n) lead_in(fd);
    char *buf = n ? NULL : malloc(CHUNK * COW);
    uint32_t *moved[STORES] = {NULL}; /* where a block has gone, plus 1: one that stands for several clusters is copied once */
    int bad = !(*out = calloc(1, *len)) || (!n && !buf) ? ENOMEM : 0;
    for (uint32_t i = 1; i < STORES && !n && !bad; i++) if (st[i].refs && !(moved[i] = calloc(st[i].high + 1, sizeof **moved))) bad = ENOMEM;
    if (bad) goto fail;
    struct blob *b = (struct blob *)*out;
    struct blob_node *w = (struct blob_node *)(b + 1);
    *b = (struct blob){live->bytes, nodes, n ? (uint32_t)n : 1};
    for (uint64_t i = 0; i < live->n; i++) {
        const struct node *d = live->node[i];
        if (!d) continue;
        w->at = (uint32_t)i;
        for (uint32_t k = 0; k < NODE; k++) if (d->slot[k]) number[d->slot[k] >> IDX_BITS] = 1;
        for (uint32_t k = 0, run; k < NODE && !n; k += run) {
            uint32_t s = d->slot[k];
            uint32_t *m = moved[s >> IDX_BITS] + (s & IDX_MAX);
            run = 1;
            if (!s) continue;
            if (*m) { w->slot[k] = 1u << IDX_BITS | (*m - 1); continue; }
            for (; run < CHUNK - full && k + run < NODE && d->slot[k + run] == s + run && !m[run]; run++) {}
            struct iovec r = {buf + full * COW, run * COW};
            if (disk_rw(slot_fd(s), &r, 1, slot_off(s, 0), false)) { bad = errno ? errno : EIO; goto fail; }
            for (uint32_t j = 0; j < run; j++) { w->slot[k + j] = 1u << IDX_BITS | at++; m[j] = at; }
            if ((full += run) == CHUNK) { if (flush(fd, buf, &full, at)) { bad = errno ? errno : EIO; goto fail; } }
        }
        w++;
    }
    if (!n && full && flush(fd, buf, &full, at)) { bad = errno ? errno : EIO; goto fail; }
    free(buf);
    for (uint32_t i = 1; i < STORES; i++) free(moved[i]);
    if (!n) return 0;
    for (uint32_t i = 1, k = 0; i < STORES; i++) if (number[i]) number[i] = ++k; /* same order as cow_plan */
    w = (struct blob_node *)(b + 1);
    for (uint64_t i = 0; i < live->n; i++) {
        if (!live->node[i]) continue;
        for (uint32_t k = 0; k < NODE; k++) { uint32_t s = live->node[i]->slot[k]; if (s) w->slot[k] = number[s >> IDX_BITS] << IDX_BITS | (s & IDX_MAX); }
        w++;
    }
    return 0;
fail:
    for (uint32_t i = 1; i < STORES; i++) free(moved[i]);
    free(buf); free(*out); *out = NULL;
    return bad;
}
/* The current store was cloned: write to fd, an empty file, from now on. */
void cow_switch(int fd)
{
    uint32_t i = add_store(fd, 0), old = cur;
    lead_in(fd);
    if (!i) { close(fd); return; } /* staying with the old one is correct, writes may only stall */
    cur = i;
    if (!st[old].used) close_store(old);
}
/* Whether a checkpoint with n files can be added while the marks keep theirs. */
bool cow_room(int n) { for (uint32_t i = 1; i < STORES; i++) n -= !st[i].refs; return n <= 0; }
/* Replace the live map by a serialized one whose blocks are in fd[0..n). The descriptors are duplicated. */
int cow_import(const uint8_t *p, size_t len, const int *fd, int n)
{
    const struct blob *b = (const struct blob *)p;
    const struct blob_node *w = (const struct blob_node *)(b + 1);
    uint32_t id[COW_FILES + 1] = {0};
    int e = 0;
    if (len < sizeof *b || b->bytes != live->bytes || len != sizeof *b + b->nodes * sizeof *w || b->stores != (uint32_t)n || n > COW_FILES) return EINVAL;
    struct cow_map *m = map_new(b->bytes), *old = live;
    if (!m) return ENOMEM;
    for (int i = 0; i < n && !e; i++) {
        struct stat s;
        if (fstat(fd[i], &s)) { e = errno; break; }
        for (uint32_t k = 1; k < STORES; k++) if (st[k].refs && k != cur && st[k].dev == s.st_dev && st[k].ino == s.st_ino) id[i + 1] = k;
        if (id[i + 1]) continue; /* still open for a mark or the running VM */
        uint64_t blocks = (uint64_t)s.st_size / COW;
        blocks = blocks > LEAD ? blocks - LEAD : 0;
        int d = fcntl(fd[i], F_DUPFD_CLOEXEC, 3);
        if (d < 0) e = errno;
        else if (blocks > IDX_MAX || !(id[i + 1] = add_store(d, (uint32_t)blocks))) { close(d); e = EMFILE; }
        else st[id[i + 1]].high = (uint32_t)blocks;
    }
    for (uint32_t i = 0; i < b->nodes && !e; i++) {
        struct node *d;
        if (w[i].at >= m->n || m->node[w[i].at]) { e = EINVAL; break; }
        if (!(d = calloc(1, sizeof *d))) { e = ENOMEM; break; }
        d->refs = 1;
        m->node[w[i].at] = d;
        for (uint32_t k = 0; k < NODE; k++) {
            uint32_t s = w[i].slot[k], f = s >> IDX_BITS, x = s & IDX_MAX;
            if (!s) continue;
            if (!f || f > (uint32_t)n || x >= st[id[f]].high) { e = EINVAL; break; }
            if (st[id[f]].refs[x] == UINT16_MAX) { e = EINVAL; break; }
            if (!st[id[f]].refs[x]++) st[id[f]].used++;
            d->slot[k] = id[f] << IDX_BITS | x;
        }
    }
    live = e ? old : m;
    map_drop(e ? m : old);
    for (int i = 1; i <= n; i++) if (id[i] && st[id[i]].refs && !st[id[i]].used && id[i] != cur) close_store(id[i]);
    give_back();
    return e;
}
void cow_stats(uint64_t *file, uint64_t *used, int *stores)
{
    *file = *used = 0; *stores = 0;
    for (uint32_t i = 1; i < STORES; i++) if (st[i].refs) { *file += (uint64_t)(i == cur ? st[i].peak : st[i].high) * COW; *used += (uint64_t)st[i].used * COW; ++*stores; }
}
/* Bytes in blocks that the present state does not need: they are there for marks and savepoints. */
uint64_t cow_past(void)
{
    uint64_t n = 0;
    for (uint32_t i = 1; i < STORES; i++) {
        uint8_t *mark = st[i].refs ? calloc(st[i].high + 1, 1) : NULL;
        if (!mark) continue;
        used_by_live(i, mark);
        for (uint32_t b = 0; b < st[i].high; b++) n += st[i].refs[b] && !mark[b];
        free(mark);
    }
    return n * COW;
}
