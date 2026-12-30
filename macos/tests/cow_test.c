/* Random operations on the block map, compared with plain copies in memory. Small limits make rare paths common.
 * Usage: cow_test [SECONDS] [SEED] */
#define COW_TEST
#define STORES 7u
#define TRUNCATE_MIN 8u
#define COPY_MAX 40u
#include "../src/cow.c"
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <sys/clonefile.h>
#include <sys/resource.h>
#include <time.h>

struct vm vm;
void fatal(const char *f, ...) { va_list a; va_start(a, f); vfprintf(stderr, f, a); fputc('\n', stderr); abort(); }
#define OK(x) do { if (!(x)) fatal("seed %u step %ld: %s line %d", seed, step, #x, __LINE__); } while (0)
#define BYTES (9ull * 1024 * 1024 + 1536) /* three nodes, the last cluster is partial */
#define MARKS 5
static unsigned seed;
static long step, most;
static uint32_t rnd(uint32_t n) { static uint64_t x; if (!x) x = seed * 0x9e3779b97f4a7c15ull + 1; x ^= x << 13; x ^= x >> 7; x ^= x << 17; return (uint32_t)(x >> 20) % n; }
static int temp(void) { char p[] = "/tmp/cow_test.XXXXXX"; int fd = mkstemp(p); OK(fd >= 0); unlink(p); return fd; }
static uint8_t *base, *now, *got;
static struct { struct cow_map *m; uint8_t *want; } mark[MARKS];
static struct { uint8_t *map, *want; size_t len; int fd[COW_FILES], n; } snap[2];

/* Every block has exactly the references that the maps account for, and stores hold what they claim. */
static void audit(void)
{
    static uint32_t refs[STORES][1 << 16];
    static struct node *seen[4096];
    int n = 0;
    memset(refs, 0, sizeof refs);
    for (int k = -1; k < MARKS; k++) {
        struct cow_map *m = k < 0 ? live : mark[k].m;
        for (uint64_t i = 0; m && i < m->n; i++) {
            struct node *d = m->node[i];
            int j = 0;
            uint32_t users = 0;
            if (!d) continue;
            while (j < n && seen[j] != d) j++;
            if (j < n) continue;
            seen[n++] = d;
            for (int q = -1; q < MARKS; q++) { struct cow_map *o = q < 0 ? live : mark[q].m; users += o && o->node[i] == d; }
            OK(users == d->refs);
            for (uint32_t c = 0; c < NODE; c++) if (d->slot[c]) refs[d->slot[c] >> IDX_BITS][d->slot[c] & IDX_MAX]++;
        }
    }
    for (uint32_t i = 1; i < STORES; i++) {
        uint32_t used = 0;
        if (!st[i].refs) continue;
        for (uint32_t b = 0; b < st[i].high; b++) { OK(st[i].refs[b] == refs[i][b]); used += refs[i][b] != 0; if (refs[i][b] > most) most = refs[i][b]; }
        for (uint32_t b = st[i].high; b < st[i].cap; b++) OK(!st[i].refs[b]);
        OK(used == st[i].used && (used || i == cur));
    }
}
static int vec(uint8_t *p, uint64_t n, struct iovec *v) { int k = 0; while (n) { uint64_t m = k == 9 ? n : 1 + rnd((uint32_t)n); v[k++] = (struct iovec){p, m}; p += m; n -= m; } return k; }
static void check(const uint8_t *want) { struct iovec v[10]; OK(!cow_rw(v, vec(got, BYTES, v), 0, BYTES, false)); OK(!memcmp(got, want, BYTES)); }
/* The files of a snapshot hold nothing but blocks that its map leads to: anything else reads as zeros, and nothing follows the last one. */
static void physical(int i)
{
    static uint8_t live_at[COW_FILES + 1][1 << 16], b[COW];
    const struct blob *h = (const struct blob *)snap[i].map;
    const struct blob_node *w = (const struct blob_node *)(h + 1);
    uint32_t past[COW_FILES + 1] = {0};
    memset(live_at, 0, sizeof live_at);
    for (uint32_t k = 0; k < h->nodes; k++) for (uint32_t c = 0; c < NODE; c++) if (w[k].slot[c]) { uint32_t f = w[k].slot[c] >> IDX_BITS, x = w[k].slot[c] & IDX_MAX; live_at[f][x] = 1; if (x >= past[f]) past[f] = x + 1; }
    for (int f = 1; f <= snap[i].n; f++) {
        off_t size = lseek(snap[i].fd[f - 1], 0, SEEK_END);
        OK(size <= (off_t)(past[f] + LEAD) * COW);
        for (off_t at = 0; at < size; at += COW) {
            if (at / COW >= LEAD && live_at[f][at / COW - LEAD]) continue;
            OK(pread(snap[i].fd[f - 1], b, COW, at) == COW);
            for (uint32_t k = 0; k < COW; k++) OK(!b[k]);
        }
    }
}
static void snap_free(int i) { for (int k = 0; k < snap[i].n; k++) close(snap[i].fd[k]); free(snap[i].map); free(snap[i].want); memset(&snap[i], 0, sizeof snap[i]); }

int main(int argc, char **argv)
{
    long count[12] = {0}, failed = 0, clones = 0, moves = 0, holed = 0;
    double seconds = argc > 1 ? atof(argv[1]) : 3;
    seed = argc > 2 ? (unsigned)atoi(argv[2]) : arc4random_uniform(1000000);
    signal(SIGXFSZ, SIG_IGN);
    base = malloc(BYTES); now = malloc(BYTES); got = malloc(BYTES);
    arc4random_buf(base, BYTES); memcpy(now, base, BYTES);
    vm.cfg.disk_fd[0] = temp(); OK(write(vm.cfg.disk_fd[0], base, BYTES) == (ssize_t)BYTES);
    cow_open(temp()); cow_reset(BYTES);
    uint8_t *data = malloc(3 << 20);
    for (uint64_t end = clock_gettime_nsec_np(CLOCK_UPTIME_RAW) + (uint64_t)(seconds * 1e9); clock_gettime_nsec_np(CLOCK_UPTIME_RAW) < end; step++) {
        struct iovec v[10];
        uint32_t op = rnd(100), i = rnd(MARKS), s = rnd(2);
        uint64_t len = 1 + rnd(rnd(4) ? 9000 : rnd(8) ? 200000 : 3 << 20);
        if (rnd(2)) len = len < 4096 ? 4096 : len & ~4095ull;
        uint64_t off = rnd((uint32_t)(BYTES - len) + 1); /* never past the end, which the caller of cow_rw has to ensure */
        if (!rnd(3)) off &= ~4095ull;
        if (op < 60) {
            if (!rnd(30)) cow_same(rnd(3)); /* as when the first savepoint is taken or the last one goes */
            if (rnd(3)) for (uint64_t k = 0; k < len; k++) data[k] = (uint8_t)((k >> 12) % 3 * 7 + 1); /* few different blocks */
            else memset(data, (int)rnd(256), len);
            if (rnd(3)) for (int k = 0; k < 50; k++) data[rnd((uint32_t)len)] = (uint8_t)rnd(256);
            bool tight = !rnd(12);
            struct rlimit l, small;
            if (tight) { getrlimit(RLIMIT_FSIZE, &l); small = l; small.rlim_cur = (rlim_t)rnd(st[cur].high + 20) * 4096 + LEAD * 4096; setrlimit(RLIMIT_FSIZE, &small); }
            int r = cow_rw(v, vec(data, len, v), off, len, true);
            if (tight) setrlimit(RLIMIT_FSIZE, &l);
            OK(tight || !r);
            if (!r) memcpy(now + off, data, len);
            else { /* some of the batches may have been written; a cluster is old or new. In place, a run may be cut short. */
                failed++;
                OK(!cow_rw(&(struct iovec){got, BYTES}, 1, 0, BYTES, false));
                for (uint64_t k = 0; k < BYTES; k++) OK(got[k] == now[k] || (k >= off && k < off + len && got[k] == data[k - off]));
                memcpy(now, got, BYTES);
            }
            count[0]++;
        } else if (op < 75) { OK(!cow_rw(v, vec(got, len, v), off, len, false)); OK(!memcmp(got, now + off, len)); count[1]++; }
        else if (op < 81) { if (!mark[i].m) { OK((mark[i].m = cow_keep())); mark[i].want = malloc(BYTES); memcpy(mark[i].want, now, BYTES); count[2]++; } }
        else if (op < 87) { if (mark[i].m) { OK(cow_use(mark[i].m)); memcpy(now, mark[i].want, BYTES); count[3]++; } }
        else if (op < 93) { cow_drop(mark[i].m); mark[i].m = NULL; free(mark[i].want); mark[i].want = NULL; count[4]++; }
        else if (op < 96) { /* snapshot: what snapshot() in main.c does, with a clone standing in for the helper process */
            int in[COW_FILES], n;
            snap_free((int)s);
            bool move = cow_plan(in, &n);
            for (int k = 0; k < n; k++) { char p[64]; snprintf(p, sizeof p, "/tmp/cow_test.%d.%ld", getpid(), step); OK(!fclonefileat(in[k], AT_FDCWD, p, 0)); snap[s].fd[k] = open(p, O_RDWR); unlink(p); }
            struct cow_holes *holes = n ? cow_holes(n, snap[s].fd) : NULL;
            if (!n) snap[s].fd[0] = temp();
            OK(!cow_export(n, n ? -1 : snap[s].fd[0], &snap[s].map, &snap[s].len));
            if (n) { holed += holes && holes->n; OK(!cow_cut(holes, snap[s].fd)); }
            snap[s].n = n ? n : 1; physical((int)s); snap[s].want = malloc(BYTES); memcpy(snap[s].want, now, BYTES);
            if (move && !cow_import(snap[s].map, snap[s].len, snap[s].fd, 1)) moves++;
            if (n) { clones++; if (rnd(5)) cow_switch(temp()); }
            count[5]++;
        } else if (op < 99) {
            if (snap[s].n && cow_room(snap[s].n)) { int e = cow_import(snap[s].map, snap[s].len, snap[s].fd, snap[s].n); OK(!e); memcpy(now, snap[s].want, BYTES); count[6]++; }
        } else if (snap[s].n) { /* a damaged map is refused and changes nothing */
            uint8_t *bad = malloc(snap[s].len); memcpy(bad, snap[s].map, snap[s].len);
            if (snap[s].len > sizeof(struct blob)) { ((uint32_t *)bad)[sizeof(struct blob) / 4 + rnd((uint32_t)(snap[s].len - sizeof(struct blob)) / 4)] = 0xf0000000u | rnd(1 << 28); int e = cow_import(bad, snap[s].len, snap[s].fd, snap[s].n); OK(e == EINVAL || e == EMFILE); }
            OK(cow_import(bad, snap[s].len - 1, snap[s].fd, snap[s].n)); free(bad); count[7]++;
        }
        if (!rnd(20)) { check(now); audit(); }
    }
    check(now); audit();
    for (int i = 0; i < MARKS; i++) if (mark[i].m) { OK(cow_use(mark[i].m)); check(mark[i].want); cow_drop(mark[i].m); mark[i].m = NULL; }
    cow_same(false); cow_reset(BYTES); check(base); audit();
    OK(!st[cur].used && !st[cur].high && lseek(st[cur].fd, 0, SEEK_END) < (off_t)(TRUNCATE_MIN + LEAD) * 4096);
    for (uint32_t i = 1; i < STORES; i++) OK(i == cur || !st[i].refs);
    printf("ok   block map, seed %u: %ld writes (%ld failing), %ld reads, %ld marks, %ld rewinds, %ld drops, %ld snapshots (%ld cloned, %ld of these cut, %ld moved), %ld restores, %ld damaged; one block in up to %ld places\n", seed, count[0], failed, count[1], count[2], count[3], count[4], count[5], clones, holed, moves, count[6], count[7], most);
    return 0;
}
