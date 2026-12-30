/* Levels of guest memory: savepoints, and what trials and atomic groups go back to.
 *
 * While there is a level, the hypervisor maps all of RAM without write access. The first write to a page after the newest level ends in
 * undo_fault(), which keeps the content that the page had and only then permits the write. So a level is the list of the pages that have changed
 * since, with what was in them, and going back to it writes these and nothing else.
 *
 * When a further level is taken, the pages of the one below it can no longer change. Each is then compared with its successor, the page as it is
 * at the new level: an equal one is dropped, and of the others only the blocks that differ are kept. undo_idle() does this between requests, and
 * undo_push() what is left of it. A page in this form is made whole again when its successor is about to go, or before it is written.
 *
 * Levels are pushed, popped and compared by the main thread; vCPUs and devices add pages. The lock covers the newest level and the permissions. */
#include "vmm.h"
#include "proto.h"
#include <Hypervisor/Hypervisor.h>
#include <errno.h>
#include <mach/mach.h>
#include <mach/mach_vm.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>

#define PAGE HOST_PAGE
#define BLOCK 256u
#define ALL ~0ull
#define WORTH 48 /* with more blocks than this a page is kept whole */
#define USUAL 128
#define NEAR 16u /* pages to take at once from a program that writes one after another */
#define HV(x) do { hv_return_t r_ = (x); if (r_ != HV_SUCCESS) fatal("%s failed: 0x%x", #x, (unsigned)r_); } while (0)
#define RX (HV_MEMORY_READ | HV_MEMORY_EXEC)

/* What page no had. blocks ALL with data: the whole page. ALL without: zeros. Otherwise: these blocks, back to back, and the rest is as in the successor. */
struct page { uint64_t no, blocks; uint8_t *data; };
static struct level { struct page *p; size_t n, cap, done; } lv[UNDO_LEVELS];
static int top; /* number of levels */
static uint32_t *where; /* for each page of RAM its place in the newest level, plus 1 */
static uint64_t *open_; /* pages that may be written: a bit each */
static uint8_t *back; /* for each chunk: whether it has gone back to macOS since the first level */
static uint64_t pages, held, next_no, run;
/* Trials and atomic groups run a command at once, and a command mostly writes to the same pages of the kernel and the agent as the one before.
 * These are taken in advance, which is cheaper than stopping the guest at each. Every 16th time shows anew which they are. */
static uint64_t usual[USUAL];
static int nusual, uses;
static bool learning;
static pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;

static bool may_write(uint64_t no) { return open_[no / 64] >> (no % 64) & 1; }
static uint8_t *ram(uint64_t no) { return vm.ram + no * PAGE; }

/* ---- memory for whole pages, in aligned slabs of 1 MiB whose first page describes them. An empty one goes back to macOS at once. ---- */
#define SLAB (1ull << 20)
struct slab { struct slab *next, *prev; uint64_t unused; }; /* a bit per page, and never bit 0 */
static struct slab *space; /* those with an unused page */
static void slab_link(struct slab *s) { s->prev = NULL; s->next = space; if (space) space->prev = s; space = s; }
static void slab_unlink(struct slab *s) { if (s->prev) s->prev->next = s->next; else space = s->next; if (s->next) s->next->prev = s->prev; }
static uint8_t *whole_new(void)
{
    struct slab *s = space;
    if (!s) {
        mach_vm_address_t a = 0;
        if (mach_vm_map(mach_task_self(), &a, SLAB, SLAB - 1, VM_FLAGS_ANYWHERE, MEMORY_OBJECT_NULL, 0, FALSE, VM_PROT_READ | VM_PROT_WRITE, VM_PROT_READ | VM_PROT_WRITE, VM_INHERIT_NONE)) return NULL;
        s = (struct slab *)(uintptr_t)a;
        s->unused = ~1ull;
        slab_link(s);
    }
    int b = __builtin_ctzll(s->unused);
    s->unused &= s->unused - 1;
    if (!s->unused) slab_unlink(s);
    held += PAGE;
    return (uint8_t *)s + (size_t)b * PAGE;
}
static void whole_free(uint8_t *p)
{
    struct slab *s = (struct slab *)((uintptr_t)p & ~(uintptr_t)(SLAB - 1));
    if (!s->unused) slab_link(s);
    s->unused |= 1ull << (size_t)(p - (uint8_t *)s) / PAGE;
    held -= PAGE;
    if (s->unused == ~1ull) { slab_unlink(s); munmap(s, SLAB); }
}
static void data_free(struct page *e)
{
    if (!e->data) return;
    if (e->blocks == ALL) whole_free(e->data);
    else { size_t n = (size_t)__builtin_popcountll(e->blocks) * BLOCK; free(e->data); held -= n; }
    e->data = NULL;
}

/* ---- pages ---- */
static bool zeros(const uint8_t *p, size_t n)
{
    const uint64_t *q = (const uint64_t *)(const void *)p;
    for (size_t i = 0; i < n / 8; i += 8) if (q[i] | q[i + 1] | q[i + 2] | q[i + 3] | q[i + 4] | q[i + 5] | q[i + 6] | q[i + 7]) return false;
    return true;
}
static void lay_over(uint8_t *to, const struct page *e) /* the blocks that e has, onto its successor */
{
    if (e->blocks == ALL) { if (e->data) memcpy(to, e->data, PAGE); else memset(to, 0, PAGE); return; }
    const uint8_t *from = e->data;
    for (uint64_t m = e->blocks; m; m &= m - 1, from += BLOCK) memcpy(to + (size_t)__builtin_ctzll(m) * BLOCK, from, BLOCK);
}
static bool make_whole(struct page *e, const uint8_t *successor) /* NULL: zeros */
{
    if (e->blocks == ALL) return true;
    uint8_t *q = whole_new();
    if (!q) return false;
    if (successor) memcpy(q, successor, PAGE); else memset(q, 0, PAGE);
    lay_over(q, e);
    data_free(e);
    e->blocks = ALL; e->data = q;
    return true;
}
/* Keep page no as it is now, if the newest level does not have it yet. absent: it has never been touched. */
static bool take(uint64_t no, bool absent)
{
    struct level *l = &lv[top - 1];
    if (where[no]) return make_whole(&l->p[where[no] - 1], ram(no));
    if (l->n == l->cap) {
        size_t cap = l->cap ? l->cap * 2 : 128;
        struct page *p = realloc(l->p, cap * sizeof *p);
        if (!p) return false;
        l->p = p; l->cap = cap;
    }
    struct page e = {no, ALL, NULL};
    if (!absent && !zeros(ram(no), PAGE)) {
        if (!(e.data = whole_new())) return false;
        memcpy(e.data, ram(no), PAGE);
    }
    l->p[l->n++] = e;
    where[no] = (uint32_t)l->n;
    return true;
}
static void permit(uint64_t no, uint64_t n)
{
    HV(hv_vm_protect(RAM_BASE + no * PAGE, n * PAGE, RX | HV_MEMORY_WRITE));
    for (; n; n--, no++) open_[no / 64] |= 1ull << no % 64;
}

/* A vCPU could not write to addr. It tries again after this. False: this has nothing to do with levels. */
bool undo_fault(uint64_t addr)
{
    if (addr < RAM_BASE || addr - RAM_BASE >= vm.cfg.mem) return false;
    uint64_t no = (addr - RAM_BASE) / PAGE, n = 1;
    bool ok = true;
    pthread_mutex_lock(&mu);
    if (top && !may_write(no)) { /* else another vCPU was faster, or the last level has just gone */
        if (learning && nusual < USUAL) usual[nusual++] = no;
        run = no == next_no ? run * 2 > NEAR ? NEAR : run * 2 : 1;
        uint64_t end = (no | (ram_chunk() / PAGE - 1)) + 1;
        if (end > pages) end = pages;
        for (; ok && n < run && no + n < end && !may_write(no + n); n++) ok = take(no + n, false);
        ok = ok && take(no, false);
        if (ok) permit(no, n);
        next_no = no + n;
        if (!ok) { pthread_mutex_unlock(&mu); vm_die("out of memory for a level"); return true; }
    }
    pthread_mutex_unlock(&mu);
    return ok;
}
/* This process is about to write there itself. */
void undo_host(const void *p, uint64_t len)
{
    if (!top || !len) return;
    uint64_t a = (uint64_t)((const uint8_t *)p - vm.ram);
    pthread_mutex_lock(&mu);
    for (uint64_t no = a / PAGE; top && no <= (a + len - 1) / PAGE; no++) {
        if (may_write(no)) continue;
        if (!take(no, false)) fatal("out of memory for a level");
        permit(no, 1);
    }
    pthread_mutex_unlock(&mu);
}
static bool absent_at(const uint8_t *p, uint64_t n, int *disp) /* false when macOS does not say */
{
    mach_vm_size_t k = n;
    return mach_vm_page_range_query(mach_task_self(), (mach_vm_address_t)(uintptr_t)p, n * PAGE, (mach_vm_address_t)(uintptr_t)disp, &k) == KERN_SUCCESS && k == n;
}
#define ABSENT(d) (!((d) & (VM_PAGE_QUERY_PAGE_PRESENT | VM_PAGE_QUERY_PAGE_PAGED_OUT)))
/* The chunk at off is about to be replaced by untouched memory, which may be written from then on. */
void undo_release(uint64_t off, uint64_t len, bool file)
{
    if (!top) return;
    int disp[4u << 20 >> 14];
    bool know = !file && absent_at(vm.ram + off, len / PAGE, disp);
    pthread_mutex_lock(&mu);
    for (uint64_t i = 0, no = off / PAGE; top && i < len / PAGE; i++, no++) {
        if (!may_write(no) && !take(no, know && ABSENT(disp[i]))) fatal("out of memory for a level");
        open_[no / 64] |= 1ull << no % 64;
    }
    if (top) back[off / ram_chunk()] = 1;
    pthread_mutex_unlock(&mu);
}
uint64_t undo_access(void) { return top ? RX : RX | HV_MEMORY_WRITE; }

/* ---- comparing a level that can no longer change ---- */
static bool compare_some(struct level *l, size_t max) /* true: there is more to do */
{
    size_t end = l->n - l->done > max ? l->done + max : l->n;
    for (; l->done < end; l->done++) {
        struct page *e = &l->p[l->done];
        /* Compared before, and still true, because the page has not been written since. Or zeros, which take no memory: looking whether the
         * page is so again could make macOS allocate one that the guest has given back. */
        if (e->blocks != ALL || !e->data) continue;
        pthread_mutex_lock(&mu);
        /* The successor is what the newest level kept or, if nobody has written to it since, still in RAM and protected. */
        const struct page *s = where[e->no] ? &lv[top - 1].p[where[e->no] - 1] : NULL;
        const uint8_t *now = s ? s->data : ram(e->no);
        int disp;
        if (s && s->blocks != ALL) { pthread_mutex_unlock(&mu); continue; } /* cannot be: it would have been written */
        if (!s && back[e->no * PAGE / ram_chunk()] && absent_at(now, 1, &disp) && ABSENT(disp)) now = NULL; /* reading it would allocate it */
        uint64_t diff = 0;
        for (unsigned i = 0; i < 64; i++) if (now ? memcmp(e->data + i * BLOCK, now + i * BLOCK, BLOCK) : !zeros(e->data + i * BLOCK, BLOCK)) diff |= 1ull << i;
        if (!diff) data_free(e);
        else if (__builtin_popcountll(diff) <= WORTH) {
            size_t n = (size_t)__builtin_popcountll(diff) * BLOCK, k = 0;
            uint8_t *q = malloc(n);
            if (q) {
                for (uint64_t m = diff; m; m &= m - 1, k += BLOCK) memcpy(q + k, e->data + (size_t)__builtin_ctzll(m) * BLOCK, BLOCK);
                data_free(e);
                e->data = q; e->blocks = diff; held += n;
            }
        }
        if (!diff) e->blocks = 0; /* removed below */
        pthread_mutex_unlock(&mu);
    }
    if (l->done < l->n) return true;
    size_t n = 0;
    for (size_t i = 0; i < l->n; i++) if (l->p[i].blocks) l->p[n++] = l->p[i];
    l->n = l->done = n;
    if (l->cap > 2 * n + 128) { struct page *p = realloc(l->p, (n + 1) * sizeof *p); if (p) { l->p = p; l->cap = n + 1; } }
    return false;
}
bool undo_idle(void) { return top > 1 && lv[top - 2].done < lv[top - 2].n && compare_some(&lv[top - 2], 32); }

/* ---- the stack ---- */
static void index_top(bool on) { struct level *l = &lv[top - 1]; for (size_t i = 0; i < l->n; i++) where[l->p[i].no] = on ? (uint32_t)i + 1 : 0; }
static void protect_all(hv_memory_flags_t f)
{
    for (uint64_t o = 0, c = ram_chunk(); o < vm.cfg.mem; o += c) HV(hv_vm_protect(RAM_BASE + o, vm.cfg.mem - o < c ? vm.cfg.mem - o : c, f));
}
static void drop_top(void) { free(lv[--top].p); lv[top] = (struct level){0}; }
static void forget(void) { free(where); free(open_); free(back); where = NULL; open_ = NULL; back = NULL; }

static int by_no(const void *a, const void *b) { uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b; return x < y ? -1 : x > y; }
/* The VM is paused. at_once: a command follows, and then the end of this level. */
bool undo_push(bool at_once)
{
    if (top == UNDO_LEVELS) return false;
    if (!top) {
        pages = vm.cfg.mem / PAGE;
        if (!(where = calloc(pages, sizeof *where)) || !(open_ = calloc(pages / 64 + 1, sizeof *open_)) || !(back = calloc(vm.cfg.mem / ram_chunk() + 1, 1))) { forget(); return false; }
    } else {
        if (top > 1) while (compare_some(&lv[top - 2], ~(size_t)0 >> 1)) {}
        index_top(false);
        memset(open_, 0, (pages / 64 + 1) * sizeof *open_);
        lv[top - 1].done = 0;
    }
    top++;
    next_no = ALL; run = 1;
    protect_all(RX);
    if (learning) { qsort(usual, (size_t)nusual, sizeof *usual, by_no); learning = false; }
    if (at_once && uses++ % 16 == 0) { learning = true; nusual = 0; }
    for (int i = 0, k; at_once && i < nusual; i += k) {
        for (k = 1; i + k < nusual && usual[i + k] == usual[i] + (uint64_t)k; k++) {}
        for (int j = 0; j < k; j++) if (usual[i + j] >= pages || !take(usual[i + j], false)) { nusual = 0; return true; } /* only speed depends on it */
        permit(usual[i], (uint64_t)k);
    }
    return true;
}
/* Give up the newest level and keep what has changed since. The VM may run. */
void undo_commit(void)
{
    pthread_mutex_lock(&mu);
    struct level *t = &lv[top - 1], *l = top > 1 ? &lv[top - 2] : NULL;
    if (!l) {
        for (size_t i = 0; i < t->n; i++) data_free(&t->p[i]);
        drop_top(); forget(); protect_all(RX | HV_MEMORY_WRITE);
        pthread_mutex_unlock(&mu);
        return;
    }
    if (l->done < l->n) l->done = l->n; /* unequal pages, some whole and some not: all of them valid */
    for (size_t i = 0; i < l->n; i++) { /* pages in both: the older content counts */
        struct page *e = &l->p[i], *s = where[e->no] ? &t->p[where[e->no] - 1] : NULL;
        if (!s) continue;
        if (!make_whole(s, ram(s->no)) || !make_whole(e, s->data)) fatal("out of memory for a level");
        data_free(s);
        s->blocks = 0;
    }
    index_top(false);
    if (l->cap < l->n + t->n) {
        struct page *p = realloc(l->p, (l->n + t->n) * sizeof *p);
        if (!p) fatal("out of memory for a level");
        l->p = p; l->cap = l->n + t->n;
    }
    for (size_t i = 0; i < t->n; i++) if (t->p[i].blocks) l->p[l->n++] = t->p[i];
    drop_top();
    index_top(true);
    pthread_mutex_unlock(&mu);
}
/* Put RAM back to the newest level and give that up. There is no VM, so nobody else looks at this memory. */
void undo_rollback(void)
{
    struct level *t = &lv[top - 1];
    uint64_t per = ram_chunk() / PAGE;
    uint16_t *blank = calloc(pages / per + 1, sizeof *blank); /* zero pages per chunk */
    if (!blank) fatal("out of memory for a level");
    for (size_t i = 0; i < t->n; i++) if (t->p[i].blocks == ALL && !t->p[i].data) blank[t->p[i].no / per]++;
    for (size_t i = 0; i < t->n; i++) {
        struct page *e = &t->p[i];
        if (e->blocks == ALL && !e->data && blank[e->no / per] >= per / 2) continue;
        lay_over(ram(e->no), e);
    }
    /* Pages that were not in use then should not stay allocated. macOS takes back whole chunks only. */
    memset(open_, 0, (pages / 64 + 1) * sizeof *open_); /* here for once: the blank pages */
    for (size_t i = 0; i < t->n; i++) if (t->p[i].blocks == ALL && !t->p[i].data) open_[t->p[i].no / 64] |= 1ull << t->p[i].no % 64;
    for (uint64_t c = 0; c * per < pages; c++) {
        static uint8_t keep[4u << 20 >> 1];
        uint64_t at[(4u << 20 >> 14) / 2], n = pages - c * per < per ? pages - c * per : per;
        size_t k = 0;
        if (blank[c] < per / 2) continue;
        for (uint64_t no = c * per; no < c * per + n; no++) if (!may_write(no) && !zeros(ram(no), PAGE)) { memcpy(keep + k * PAGE, ram(no), PAGE); at[k++] = no; }
        ram_fresh(c * per * PAGE);
        while (k--) memcpy(ram(at[k]), keep + k * PAGE, PAGE);
    }
    free(blank);
    for (size_t i = 0; i < t->n; i++) data_free(&t->p[i]);
    index_top(false);
    drop_top();
    if (!top) { forget(); return; }
    if (lv[top - 1].done < lv[top - 1].n) lv[top - 1].done = lv[top - 1].n;
    memset(open_, 0, (pages / 64 + 1) * sizeof *open_);
    next_no = ALL; run = 1;
    index_top(true);
}
int undo_levels(void) { return top; }
/* What the levels take, without the few KiB of each for vCPUs and devices. */
uint64_t undo_bytes(void)
{
    uint64_t n = held + (top ? pages * sizeof *where + (pages / 64 + 1) * 8 : 0);
    for (int i = 0; i < top; i++) n += lv[i].cap * sizeof(struct page);
    return n;
}
