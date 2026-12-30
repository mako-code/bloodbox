/* PID 1 for the Zeroboot serial Python fixture. Offline, trusted trials only. */
#define _GNU_SOURCE
#include <fcntl.h>
#include <grp.h>
#include <stdio.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <termios.h>
#include <unistd.h>

int main(void)
{
    mount("dev", "/dev", "devtmpfs", MS_NOSUID, NULL);
    if (mount("proc", "/proc", "proc", MS_NOSUID | MS_NODEV | MS_NOEXEC, NULL))
        return 1;
    int fd = open("/dev/ttyS0", O_RDWR | O_NOCTTY | O_CLOEXEC);
    struct termios t;
    if (fd < 0 || tcgetattr(fd, &t)) return 2;
    cfmakeraw(&t);
    if (tcsetattr(fd, TCSANOW, &t)) return 3;
    for (int i = 0; i < 3; i++)
        if (dup2(fd, i) < 0 || fcntl(i, F_SETFD, 0)) return 4;
    if (setgroups(0, NULL) || setresgid(1000, 1000, 1000) ||
        setresuid(1000, 1000, 1000) || prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)) return 5;
    static char *args[] = {
        "python3", "-B", "-u", "-c",
        "scope={}\n"
        "exec('print(sum(range(1000)))',scope)\n"
        "print('READY')\n"
        "while True:\n"
        " exec(input(),scope)\n"
        " print('ZEROBOOT_DONE')\n", NULL
    };
    static char *env[] = {"PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp", "LC_ALL=C", NULL};
    execve("/usr/local/bin/python3", args, env);
    perror("python3");
    return 6;
}
