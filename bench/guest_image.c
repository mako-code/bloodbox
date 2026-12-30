/* Exercise private ELF mappings and their CoW pages across live VM forks. */
#define _GNU_SOURCE
#include <fcntl.h>
#include <stdio.h>
#include <stdint.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#ifndef STATX_ATTR_DAX
#define STATX_ATTR_DAX 0x00200000
#endif

int main(int argc, char **argv) {
    if (argc != 2) return 2;
    int fd = open(argv[1], O_RDONLY | O_CLOEXEC);
    struct statx info;
    if (fd < 0 || statx(fd, "", AT_EMPTY_PATH, STATX_BASIC_STATS, &info)) return 3;
    size_t size = info.stx_size;
    if (!size || size > (256u << 20)) return 4;
    uint8_t *base = mmap(NULL, size, PROT_READ, MAP_SHARED, fd, 0);
    uint8_t *view = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_PRIVATE, fd, 0);
    if (view == MAP_FAILED || base == MAP_FAILED || close(fd)) return 5;
    for (size_t i = 0; i < size; i += 4096) {
        if (view[i] != base[i]) return 6;
        if (!(i % 65536)) view[i] ^= 0xa5;
    }
    printf("%s %zu\n", (info.stx_attributes & STATX_ATTR_DAX) ? "direct" : "cached", size);
    fflush(stdout);
    int x = getchar();
    if (x == EOF) return 7;
    for (size_t i = 0; i < size; i += 4096) {
        if ((view[i] ^ base[i]) != (i % 65536 ? 0 : 0xa5)) return 8;
        if (!(i % 65536)) view[i] = base[i] ^ x;
    }
    if (madvise(view, size, MADV_DONTNEED)) return 9;
    for (size_t i = 0; i < size; i += 4096)
        if (view[i] != base[i]) return 10;
    printf("reloaded %d\n", x);
    return 0;
}
