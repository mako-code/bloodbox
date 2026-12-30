// Make KVM_RUN report refused VM entries, as some nested Intel hosts do.
//   ENTRY_EVERY=n   refuse one entry in n, ENTRY_TIMES times in a row
//   ENTRY_BROKEN=f  refuse every entry of a vCPU created while file f exists
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/kvm.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>

#define FILES 4096
static struct { struct kvm_run *run; int broken; unsigned calls, left; } vcpu[FILES];
static size_t run_size;
static unsigned every, times;
static const char *marker;
static int (*real)(int, unsigned long, ...);

__attribute__((constructor)) static void start(void) {
    real = (int (*)(int, unsigned long, ...))dlsym(RTLD_NEXT, "ioctl");
    every = getenv("ENTRY_EVERY") ? atoi(getenv("ENTRY_EVERY")) : 0;
    times = getenv("ENTRY_TIMES") ? atoi(getenv("ENTRY_TIMES")) : 0;
    marker = getenv("ENTRY_BROKEN");
}

static int refuse(int fd) {
    if (vcpu[fd].broken) return 1;
    if (vcpu[fd].left) { vcpu[fd].left--; return 1; }
    if (every && !(++vcpu[fd].calls % every)) { vcpu[fd].left = times - 1; return 1; }
    return 0;
}

int ioctl(int fd, unsigned long request, ...) {
    va_list args;
    va_start(args, request);
    void *arg = va_arg(args, void *);
    va_end(args);
    if (request == KVM_RUN && fd < FILES && vcpu[fd].run && !vcpu[fd].run->immediate_exit && refuse(fd)) {
        // Finish the last I/O first. KVM also does so before it enters.
        struct kvm_run *run = vcpu[fd].run;
        run->immediate_exit = 1;
        int rc = real(fd, request, arg);
        if (rc != -1 || errno != EINTR) return rc;
        run->immediate_exit = 0;
        run->exit_reason = KVM_EXIT_FAIL_ENTRY;
        run->fail_entry.hardware_entry_failure_reason = 7;
        run->fail_entry.cpu = 0;
        return 0;
    }
    int rc = real(fd, request, arg);
    if (request == KVM_GET_VCPU_MMAP_SIZE && rc > 0) run_size = rc;
    if (request == KVM_CREATE_VCPU && rc >= 0 && rc < FILES) {
        if (vcpu[rc].run) munmap(vcpu[rc].run, run_size);
        memset(&vcpu[rc], 0, sizeof vcpu[rc]);
        void *run = mmap(NULL, run_size, PROT_READ | PROT_WRITE, MAP_SHARED, rc, 0);
        if (run != MAP_FAILED) vcpu[rc].run = run;
        // The controller's system call filter allows open, but not access.
        int found = marker ? open(marker, O_RDONLY | O_CLOEXEC) : -1;
        vcpu[rc].broken = found >= 0;
        if (found >= 0) close(found);
    }
    return rc;
}
