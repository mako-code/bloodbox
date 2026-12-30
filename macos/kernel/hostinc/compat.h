/* Force-included into kernel host tools: Linux-only bits missing on macOS. */
#pragma once
#ifndef __ASSEMBLER__
#include <errno.h>
#include <sys/types.h>
#define O_LARGEFILE 0
static inline ssize_t bb_copy_file_range(int a, off_t *b, int c, off_t *d, size_t e, unsigned f)
{ (void)a; (void)b; (void)c; (void)d; (void)e; (void)f; errno = ENOSYS; return -1; }
#define copy_file_range bb_copy_file_range
#endif
