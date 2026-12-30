// Optional, explicitly installed guest service for ordinary Linux systems.
// The operating system owns PID 1, timekeeping, VMGenID, devices and mounts.
#include <dirent.h>
#include <pwd.h>
#include <sys/statfs.h>
#include <linux/magic.h>
#include "../host/native/agent.h"

#define SERVICE_ID 55000

// hvc0 can have its own unnamed vport. Never guess a minor or open a
// terminal. Require the exact negotiated port name and a character device.
static int service_port(void) {
    DIR *ports = opendir("/sys/class/virtio-ports");
    if (!ports) return -1;
    struct dirent *entry;
    int device = -1;
    while ((entry = readdir(ports))) {
        char path[128], value[64];
        if (strncmp(entry->d_name, "vport", 5) || strlen(entry->d_name) > 48) continue;
        snprintf(path, sizeof path, "%.48s/name", entry->d_name);
        int fd = openat(dirfd(ports), path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
        if (fd < 0) continue;
        ssize_t n = read(fd, value, sizeof value);
        close(fd);
        if (n != sizeof BB_AGENT_NAME || memcmp(value, BB_AGENT_NAME "\n", n)) continue;
        snprintf(path, sizeof path, "/dev/%.48s", entry->d_name);
        device = open(path, O_CLOEXEC | O_NOFOLLOW | O_RDWR);
        if (device >= 0) break;
    }
    closedir(ports);
    return device;
}

static void setup(void) {
    if (getpid() == 1 || getuid() || geteuid()) _exit(1);
    CHECK(syscall(SYS_close_range, 3u, ~0u, 0u));
    for (int i = 0; i <= 2; i++) {
        if (fcntl(i, F_GETFD) < 0) CHECK(open("/dev/null", O_RDWR));
    }
    CHECK(prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0));
    CHECK(prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0));
    // A distribution kernel may load vmgenid as a module after the port
    // driver. Wait for the driver to bind before advertising a cloneable
    // service. The binding moved from the ACPI bus to the platform bus.
    for (int i = 0; i <= 300; i++) {
        if ((!access("/sys/bus/acpi/drivers/vmgenid/BBX0001:00", F_OK) ||
             !access("/sys/bus/platform/drivers/vmgenid/BBX0001:00", F_OK)) &&
            (channel = service_port()) >= 0) break;
        if (i == 300) { errno = ENODEV; CHECK(-1); }
        usleep(50000);
    }
    CHECK(channel);
    struct stat s;
    CHECK(fstat(channel, &s));
    if (!S_ISCHR(s.st_mode)) _exit(1);
    struct statfs fs;
    CHECK(statfs("/sys/fs/cgroup", &fs));
    if (fs.f_type != CGROUP2_SUPER_MAGIC) { errno = ENODEV; CHECK(-1); }
    // A numeric uid alone breaks NSS lookups used by programs such as
    // dbus-daemon. Refuse an absent account or a collision with a real user.
    struct passwd *user = getpwuid(SERVICE_ID);
    struct group *group = getgrgid(SERVICE_ID);
    if (!user || !group || strcmp(user->pw_name, "bb-agent") ||
        strcmp(group->gr_name, "bb-agent") || user->pw_gid != SERVICE_ID ||
        strcmp(user->pw_dir, "/workspace") || strcmp(user->pw_shell, "/bin/false")) {
        errno = EACCES;
        CHECK(-1);
    }
    umask(0077);
    scopes_setup();
    int fresh = mkdir("/workspace", 0700) == 0;
    if (!fresh && errno != EEXIST) CHECK(-1);
    workspace = open("/workspace", O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    CHECK(workspace);
    if (fresh) CHECK(fchown(workspace, SERVICE_ID, SERVICE_ID));
    CHECK(fstat(workspace, &s));
    if (s.st_uid != SERVICE_ID || s.st_gid != SERVICE_ID || (s.st_mode & 07777) != 0700) {
        errno = EACCES;
        CHECK(-1);
    }
    CHECK(fchdir(workspace));
    b = mmap(NULL, BB_MAIL_SIZE, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (b == MAP_FAILED) CHECK(-1);
    CHECK(madvise(b, BB_MAIL_SIZE, MADV_DONTFORK));
    CHECK(setgroups(0, NULL));
    for (int cap = 0; cap <= CAP_LAST_CAP; cap++)
        CHECK(prctl(PR_CAPBSET_DROP, cap, 0, 0, 0));
    CHECK(setgid(SERVICE_ID));
    CHECK(setuid(SERVICE_ID));
    capabilities(0, 0);
    CHECK(prctl(PR_SET_DUMPABLE, 0, 0, 0, 0));
    umask(0022);
}

static void exchange_bytes(int send, void *bytes, size_t length) {
    uint8_t *p = bytes;
    while (length) {
        ssize_t n = send ? write(channel, p, length) : read(channel, p, length);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) _exit(1);
        p += n;
        length -= n;
    }
}

static void service_exchange(int initial) {
    if (initial) exchange_bytes(1, BB_AGENT_HELLO, sizeof BB_AGENT_HELLO - 1);
    else {
        if (b->result.out_len > BB_DATA || b->result.err_len > BB_DATA) _exit(1);
        exchange_bytes(1, &b->result, sizeof b->result);
        exchange_bytes(1, b->out, b->result.out_len);
        exchange_bytes(1, b->err, b->result.err_len);
    }
    exchange_bytes(0, b, offsetof(struct mailbox, arg));
    if (b->arg_bytes >= sizeof b->arg || b->length > BB_DATA || b->limit > BB_DATA ||
        b->timeout_ms > 120000 || b->realtime_ns) _exit(1);
    exchange_bytes(0, b->arg, b->arg_bytes);
    b->arg[b->arg_bytes] = 0;
    exchange_bytes(0, b->data, b->length);
}
