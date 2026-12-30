/* How fast macOS takes 256 MiB of writes to a private file, depending only on what the start of the file looks like.
 * Explains the lead-in of the block files in src/cow.c. Build and run: cc -O2 bench/hostfile.c -o /tmp/hostfile && /tmp/hostfile */
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#define N 25
static double ms(void) { return (double)clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1e6; }
static int cmp(const void *a, const void *b) { double x = *(const double *)a - *(const double *)b; return (x > 0) - (x < 0); }
int main(void)
{
    static const struct { const char *name; int lead; off_t base; } mode[] = {{"dense from 0", 0, 0}, {"dense after one block", 1, 4096}, {"hole of 1 MiB at the start", 0, 1 << 20}, {"one block, hole up to 1 MiB", 1, 1 << 20}, {"one block, hole up to 2 GiB", 1, 2ll << 30}};
    enum { CHUNK = 896 << 10 };
    char *buf = malloc(CHUNK);
    memset(buf, 7, CHUNK);
    for (size_t m = 0; m < sizeof mode / sizeof *mode; m++) {
        double t[2][N];
        for (int i = 0; i < N; i++) {
            char p[] = "hostfile.XXXXXX"; /* in the current directory: use the volume of the images */
            int fd = mkstemp(p);
            unlink(p);
            if (fd < 0 || (mode[m].lead && pwrite(fd, buf, 4096, 0) != 4096)) return 1;
            for (int k = 0; k < 2; k++) {
                double t0 = ms();
                for (off_t o = 0; o < 256 << 20; o += CHUNK) if (pwrite(fd, buf, CHUNK, mode[m].base + o) != CHUNK) return 1;
                t[k][i] = ms() - t0;
                usleep(20000);
            }
            close(fd);
        }
        for (int k = 0; k < 2; k++) qsort(t[k], N, sizeof(double), cmp);
        printf("%-30s first %6.0f MiB/s, overwrite %6.0f MiB/s\n", mode[m].name, 256e3 / t[0][N / 2], 256e3 / t[1][N / 2]);
    }
    return 0;
}
