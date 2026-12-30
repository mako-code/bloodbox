#pragma once
// Only the supervisor holds the cgroup control files. Ordinary short commands
// use kill(-1) when they are the only processes in a minimal guest. Once an
// interpreter or service is present each subprocess tree gets separate cleanup.
#define JOB_LIMIT 8
#define TASK_LIMIT 128
struct scope {
    int procs, stop, freeze, events, paused;
    pid_t pid;
    int exited, status, piped;
};
static struct scope tools, cell_scope, jobs[JOB_LIMIT];
static int root_tasks, residents, quiescent;
static int64_t now_ms(void);

static void scope_init(struct scope *s, int parent, const char *name) {
    char path[128];
    snprintf(path, sizeof path, "bb-%s", name);
    if (mkdirat(parent, path, 0700) && errno != EEXIST) CHECK(-1);
    int dir = openat(parent, path, O_DIRECTORY | O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    CHECK(dir);
    s->procs = openat(dir, "cgroup.procs", (s == &tools ? O_RDWR : O_WRONLY) | O_CLOEXEC);
    s->stop = openat(dir, "cgroup.kill", O_WRONLY | O_CLOEXEC);
    s->events = openat(dir, "cgroup.events", O_RDONLY | O_CLOEXEC);
    CHECK(s->procs); CHECK(s->stop); CHECK(s->events);
    if (s != &tools) {
        s->freeze = openat(dir, "cgroup.freeze", O_WRONLY | O_CLOEXEC);
        CHECK(s->freeze);
    }
    close(dir);
}

static void scopes_setup(void) {
#ifdef BB_SERVICE
    // Operate under the cgroup delegated to this service. A pre-existing
    // group with unrelated members must never become a cleanup target.
    char path[4096] = "/sys/fs/cgroup";
    FILE *f = fopen("/proc/self/cgroup", "re");
    char line[4096];
    if (!f || !fgets(line, sizeof line, f) || strncmp(line, "0::/", 4) ||
        !strchr(line, '\n') || strlen(line) >= sizeof path - strlen(path)) _exit(1);
    fclose(f);
    line[strcspn(line, "\n")] = 0;
    strcat(path, line + 3);
    int dir = open(path, O_DIRECTORY | O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    CHECK(dir);
    CHECK(mkdirat(dir, "bloodbox", 0700));
    int root = openat(dir, "bloodbox", O_DIRECTORY | O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    close(dir);
#else
    CHECK(mount("cgroup2", "/sys/fs/cgroup", "cgroup2", MS_NOSUID | MS_NODEV | MS_NOEXEC, NULL));
    int root = open("/sys/fs/cgroup", O_DIRECTORY | O_RDONLY | O_CLOEXEC);
#endif
    CHECK(root);
    root_tasks = openat(root, "cgroup.procs", O_WRONLY | O_CLOEXEC);
    CHECK(root_tasks);
    scope_init(&tools, root, "tools");
    scope_init(&cell_scope, root, "cell");
    for (unsigned i = 0; i < JOB_LIMIT; i++) {
        char label[32];
        snprintf(label, sizeof label, "job%u", i);
        scope_init(&jobs[i], root, label);
    }
    close(root);
}

static int isolated_tools(void) {
#if defined(BB_ENGINE) || defined(BB_SERVICE)
    return 1;
#else
    return residents != 0;
#endif
}

static void scope_enter(struct scope *s, int enter) {
    if (s == &tools && !isolated_tools()) return;
    CHECK(pwrite(enter ? s->procs : root_tasks, "0", 1, 0));
}

static void scope_command(int enter) { scope_enter(&tools, enter); }

// Move just this process, leaving previously started children where they
// are. PID 1 holds the only control descriptors across its privilege drop.
static int scope_move(struct scope *to, pid_t pid) {
    char name[16];
    int n = snprintf(name, sizeof name, "%d", pid);
    return pwrite(to->procs, name, n, 0) == n ? 0 : -1;
}

static void kill_tools(void) {
    if (isolated_tools()) CHECK(pwrite(tools.stop, "1", 1, 0));
    else kill(-1, SIGKILL);
}

static void scope_record(struct scope *s, pid_t pid, int status) {
    if (s->pid == pid && !s->exited) {
        s->exited = 1;
        s->status = status;
    }
}

static void reap_zombies(void) {
    pid_t pid;
    int status;
    while ((pid = waitpid(-1, &status, WNOHANG)) > 0) {
        scope_record(&cell_scope, pid, status);
        for (int i = 0; i < JOB_LIMIT; i++) scope_record(&jobs[i], pid, status);
    }
}

static void reap_tools(pid_t pid) {
    if (isolated_tools()) {
        if (pid > 0) waitpid(pid, NULL, 0);
        reap_zombies();
    } else {
        while (waitpid(-1, NULL, 0) > 0) {}
    }
}

static void scope_started(struct scope *s, pid_t pid) {
    s->pid = pid;
    s->exited = 0;
    residents++;
}

// A freeze request is asynchronous. Wait for the kernel's acknowledgement
// before exposing the stopped tree. The log reader stays outside the group.
static void scope_resume(struct scope *s) {
    if (!s->paused) return;
    CHECK(pwrite(s->freeze, "0", 1, 0));
    s->paused = 0;
}

static int scope_wait(struct scope *s, const char *event, int64_t end) {
    for (;;) {
        char status[256];
        ssize_t n = pread(s->events, status, sizeof status - 1, 0);
        if (n <= 0) { if (!n) errno = EIO; break; }
        status[n] = 0;
        if (strstr(status, event)) return 0;
        int64_t left = end - now_ms();
        if (left <= 0) { errno = ETIMEDOUT; break; }
        struct pollfd fd = {s->events, POLLPRI, 0};
        if (poll(&fd, 1, (int)left) < 0 && errno != EINTR) break;
    }
    return -1;
}

// On SMP, cgroup_exit can publish "populated 0" before the parent sees a
// waitable child. Watch leftover writers by pidfd before killing the group,
// so the caller does not see their zombies after an acknowledged cell.
// Never block waiting for unrelated, intentionally resident processes.
static int finish_cell_children(int64_t end) {
    char names[TASK_LIMIT * 12 + 1];
    int watch[TASK_LIMIT], count = 0;
    ssize_t n = pread(tools.procs, names, sizeof names - 1, 0);
    int failed = n < 0;
    if (n > 0) {
        names[n] = 0;
        char *next = names;
        while (*next && count < TASK_LIMIT) {
            long pid = strtol(next, &next, 10);
            if (pid <= 0 || *next != '\n') { failed = 1; break; }
            next++;
            int fd = syscall(SYS_pidfd_open, (pid_t)pid, 0);
            if (fd >= 0) watch[count++] = fd;
            else if (errno != ESRCH) failed = 1;
        }
    }
    kill_tools();
    if (scope_wait(&tools, "populated 0\n", end)) failed = 1;
    for (int i = 0; i < count; i++) {
        struct pollfd fd = {watch[i], POLLIN, 0};
        while (!failed) {
            int64_t left = end - now_ms();
            int rc = poll(&fd, 1, left > 0 ? (int)left : 0);
            if (rc > 0) break;
            if (!rc || errno != EINTR) failed = 1;
        }
        close(watch[i]);
    }
    reap_zombies();
    return failed ? -1 : 0;
}

enum pause_owner { PAUSED_JOB = 1, PAUSED_EXPORT = 2 };
static int scope_pause(struct scope *s, enum pause_owner owner, int64_t end) {
    if (!s->pid || s->paused) return 0;
    if (pwrite(s->freeze, "1", 1, 0) != 1) return -1;
    s->paused = owner;
    if (!scope_wait(s, "frozen 1\n", end)) return 0;
    int err = errno;
    scope_resume(s);
    errno = err;
    return -1;
}

static void thaw_writers(void) {
    for (unsigned i = 0; i < JOB_LIMIT; i++)
        if (jobs[i].paused == PAUSED_EXPORT) scope_resume(&jobs[i]);
    if (cell_scope.paused == PAUSED_EXPORT) scope_resume(&cell_scope);
    quiescent = 0;
}

static int pause_writers(void) {
    if (quiescent) { errno = EBUSY; return -1; }
    int64_t end = now_ms() + b->timeout_ms;
    if (scope_pause(&cell_scope, PAUSED_EXPORT, end)) return -1;
    for (unsigned i = 0; i < JOB_LIMIT; i++) {
        if (scope_pause(&jobs[i], PAUSED_EXPORT, end)) {
            int err = errno;
            thaw_writers();
            errno = err;
            return -1;
        }
    }
    quiescent = 1;
    return 0;
}

static void scope_stop(struct scope *s) {
    if (!s->pid) return;
    CHECK(pwrite(s->stop, "1", 1, 0));
    scope_resume(s);
    if (!s->exited) waitpid(s->pid, &s->status, 0);
    s->pid = 0;
    residents--;
    reap_zombies();
}

static int exit_status(int status) {
    return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}
