#pragma once
// The ordinary image has none of the engine setup code. In the opt-in
// appliance, the guest Docker socket gives the operator guest-root powers.
// The socket, cgroups, daemon and container processes all stay inside KVM.
#ifdef BB_ENGINE
#include <sys/un.h>

static void engine_storage(void) {
    mkdirs("/cow/docker", 0700);
    mkdirs("/root/var", 0755);
    mkdirs("/root/var/lib", 0755);
    mkdirs("/root/var/lib/docker", 0700);
    CHECK(mount("/cow/docker", "/root/var/lib/docker", NULL, MS_BIND, NULL));
}

static int engine_ready(void) {
    struct sockaddr_un addr = {.sun_family = AF_UNIX, .sun_path = "/run/docker.sock"};
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return 0;
    const char request[] = "GET /_ping HTTP/1.0\r\nHost: docker\r\n\r\n";
    char response[16];
    int ok = !connect(fd, (struct sockaddr *)&addr, sizeof addr) &&
        send(fd, request, sizeof request - 1, MSG_NOSIGNAL) == sizeof request - 1 &&
        recv(fd, response, sizeof response, MSG_WAITALL) == sizeof response &&
        !memcmp(response, "HTTP/1.", 7) && !memcmp(response + 8, " 200", 4);
    close(fd);
    return ok;
}

static void engine_setup(void) {
    int control = open("/sys/fs/cgroup/cgroup.subtree_control", O_WRONLY | O_CLOEXEC);
    CHECK(control);
    const char controllers[] = "+cpu +memory +pids +cpuset +io";
    CHECK(write(control, controllers, sizeof controllers - 1));
    close(control);
    mkdirs("/run", 0755);
    CHECK(mount("tmpfs", "/run", "tmpfs", MS_NOSUID | MS_NODEV, "size=32m"));
    mkdirs("/var/log", 0755);
    const char *path = "/var/log/bloodbox-dockerd.log";
    int log = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
    CHECK(log);
    pid_t pid = fork();
    CHECK(pid);
    if (!pid) {
        CHECK(chdir("/"));
        umask(0022);
        CHECK(setsid());
        CHECK(dup2(log, 1));
        CHECK(dup2(log, 2));
        char *const env[] = {"HOME=/root", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", NULL};
        execle("/usr/local/bin/dockerd", "dockerd", "--host=unix:///run/docker.sock",
               "--group=docker", "--log-level=warn", (char *)NULL, env);
        _exit(127);
    }
    close(log);
    for (int attempt = 0; attempt < 1200; attempt++) {
        if (engine_ready()) return;
        if (waitpid(pid, NULL, WNOHANG) == pid) break;
        usleep(10000);
    }
    // Send launch diagnostics only to the guest kernel log.
    log = open(path, O_RDONLY | O_CLOEXEC);
    if (log >= 0) {
        char text[512];
        ssize_t got;
        for (int i = 0; i < 16 && (got = read(log, text, sizeof text)) > 0; i++)
            (void)write(2, text, got);
    }
    errno = EIO;
    CHECK(-1);
}
#endif
