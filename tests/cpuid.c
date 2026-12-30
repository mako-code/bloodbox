/* Runs in the guest for test_cpuid.py. Prints one line per check. */
#define _GNU_SOURCE
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/ptrace.h>
#include <sys/user.h>
#include <sys/wait.h>
#include <unistd.h>

typedef struct { uint64_t a, b, c, d; } regs;

__attribute__((noinline)) static regs ask(uint64_t leaf, uint64_t sub) {
    regs r;
    __asm__ volatile("site: cpuid" : "=a"(r.a), "=b"(r.b), "=c"(r.c), "=d"(r.d) : "a"(leaf), "c"(sub));
    return r;
}
extern unsigned char site[];

static regs run(void *code, uint64_t leaf, uint64_t sub) {
    regs r;
    __asm__ volatile("call *%4" : "=a"(r.a), "=b"(r.b), "=c"(r.c), "=d"(r.d)
                     : "r"(code), "a"(leaf), "c"(sub) : "memory");
    return r;
}
static int same(regs x, regs y) { return !memcmp(&x, &y, sizeof x); }
static void say(const char *name, int ok) { printf("%s %s\n", name, ok ? "ok" : "BAD"); fflush(stdout); }
static void *thread(void *p) { *(regs *)p = ask(7, 0); return NULL; }

static int dies(const char *code, size_t n) {
    pid_t pid = fork();
    int status;
    if (!pid) {
        char *p = mmap(NULL, 4096, 7, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        memcpy(p, code, n);
        p[n] = (char)0xc3;
        run(p, 0, 0);
        _exit(0);
    }
    waitpid(pid, &status, 0);
    return WIFSIGNALED(status) ? WTERMSIG(status) : 0;
}

/* Single-step over the instruction. The next stop must be right behind it. */
static int steps(void) {
    int status, good = 0;
    pid_t pid = fork();
    if (!pid) {
        ptrace(PTRACE_TRACEME, 0, 0, 0);
        raise(SIGSTOP);
        ask(1, 0);
        _exit(0);
    }
    waitpid(pid, &status, 0);
    for (int i = 0; i < 100000 && WIFSTOPPED(status); i++) {
        struct user_regs_struct u;
        ptrace(PTRACE_GETREGS, pid, 0, &u);
        int here = u.rip == (uintptr_t)site;
        if (ptrace(PTRACE_SINGLESTEP, pid, 0, 0)) break;
        waitpid(pid, &status, 0);
        if (here) {
            ptrace(PTRACE_GETREGS, pid, 0, &u);
            good = WIFSTOPPED(status) && WSTOPSIG(status) == SIGTRAP && u.rip == (uintptr_t)site + 2;
            ptrace(PTRACE_CONT, pid, 0, 0);
            waitpid(pid, &status, 0);
            break;
        }
    }
    return good && WIFEXITED(status) && !WEXITSTATUS(status);
}

int main(int argc, char **argv) {
    if (argc > 1 && !strcmp(argv[1], "site")) {
        ask(0, 0);
        printf("%02x%02x\n", site[0], site[1]);
        return 0;
    }
    /* Run the middle of an instruction in a file, from inside a sandbox. */
    if (argc > 3 && !strcmp(argv[1], "poison")) {
        int fd = open(argv[2], O_RDONLY);
        char *p = mmap(NULL, 4096, PROT_READ | PROT_EXEC, MAP_PRIVATE, fd, 0);
        struct { uint16_t code; uint8_t jt, jf; uint32_t k; } allow = {6, 0, 0, 0x7fff0000};
        struct { unsigned short len; void *filter; } all = {1, &allow};
        if (p == MAP_FAILED || prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) ||
            prctl(PR_SET_SECCOMP, 2 /* filter */, &all)) return 1;
        run(p + atoi(argv[3]), 0, 0);
        printf("%02x\n", (unsigned char)p[atoi(argv[3])]);
        return 0;
    }
    /* Print every answer, so that runs can be compared. */
    static const uint32_t leaves[] = {0, 1, 2, 4, 6, 7, 0xb, 0xd, 0x14, 0x40000000, 0x40000001,
                                      0x80000000, 0x80000001, 0x80000008, 0x8000001d, 0x8000001e, 0x12345678};
    if (argc > 1 && !strcmp(argv[1], "dump")) {
        cpu_set_t set;
        CPU_ZERO(&set);
        CPU_SET(0, &set);
        sched_setaffinity(0, sizeof set, &set);
        for (unsigned i = 0; i < sizeof leaves / 4; i++)
            for (unsigned sub = 0; sub < 4; sub++) {
                regs r = ask(leaves[i], sub);
                printf("%x %x: %lx %lx %lx %lx\n", leaves[i], sub, r.a, r.b, r.c, r.d);
            }
        return 0;
    }
    regs one = ask(1, 0), seven = ask(7, 0), other;
    say("vendor", ask(0, 0).a >= 7);
    say("upper halves", same(ask(0xdeadbeef00000007, 0xdeadbeef00000000), seven));
    say("ignored ecx", same(ask(1, 0x1234567), one));
    say("subleaves differ", !same(ask(0xd, 0), ask(0xd, 1)));
    int many = 1;
    for (int round = 0; round < 3; round++)
        for (unsigned sub = 0; sub < 200; sub++) many &= same(ask(7, 0), seven) && ask(0xd, sub).a < ~0u;
    say("full cache", many);

    pthread_t t;
    pthread_create(&t, NULL, thread, &other);
    pthread_join(t, NULL);
    say("thread", same(other, seven));

    unsigned char *p = mmap(NULL, 8192, 7, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    munmap(p + 4096, 4096);
    memcpy(p, "\x0f\xa2\xc3", 3);
    say("generated code", same(run(p, 7, 0), seven) && p[0] == 0x0f);
    memcpy(p, "\x66\x48\x0f\xa2\xc3", 5);
    say("prefixes", same(run(p, 7, 0), seven));
    memcpy(p + 4093, "\x0f\xa2\xc3", 3);
    say("end of memory", same(run(p + 4093, 7, 0), seven));
    memcpy(p, "\xcd\xa2\xc3", 3);
    say("direct", same(run(p, 7, 0), seven));

    say("other vector", dies("\xcd\xa1", 2) == SIGSEGV);
    say("privileged", dies("\xf4", 1) == SIGSEGV);
    say("lock prefix", dies("\xf0\x0f\xa2", 3) != 0);
    say("single step", steps());

    int cores = sysconf(_SC_NPROCESSORS_ONLN), each = 1;
    for (int round = 0; round < 3; round++)
        for (int cpu = 0; cpu < cores; cpu++) {
            cpu_set_t set;
            CPU_ZERO(&set);
            CPU_SET(cpu, &set);
            sched_setaffinity(0, sizeof set, &set);
            each &= ask(1, 0).b >> 24 == (unsigned)cpu;
        }
    say("own answers per cpu", each);
    return 0;
}
