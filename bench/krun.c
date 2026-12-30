/* Private launcher for the unmodified libkrun 2.0 C library in the benchmark.
 * Arguments are trusted benchmark fixtures. No network or host mounts. */
#include <libkrun.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

static void check(KrunError e, const char *what)
{
    if (!e) return;
    fprintf(stderr, "libkrun: %s failed (%u)\n", what, krun_error_code(e));
    krun_error_destroy(e);
    exit(1);
}

int main(int argc, char **argv)
{
    if (argc == 2 && !strcmp(argv[1], "--version")) {
        puts("libkrun 2.0.0");
        return 0;
    }
    if (argc != 6) return 2;
    const struct sockaddr_un channel = {.sun_family=AF_UNIX, .sun_path="v.sock_5000"};
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0 || connect(fd, (const struct sockaddr *)&channel, sizeof channel)) {
        perror("benchmark channel");
        return 1;
    }
    KrunError e = NULL;
    krun_init_log(-1, KRUN_LOG_LEVEL_ERROR, KRUN_LOG_STYLE_NEVER, KRUN_LOG_OPTIONS_NO_ENV, &e);
    check(e, "log");
    KrunMmioDeviceManager dev = krun_mmio_device_manager_new();
    KrunConsoleBuilder ports = krun_console_device_builder();
    krun_console_builder_add_inout_port(ports, KRUN_STR("org.bloodbox.bench"), fd, fd, NULL, &e);
    check(e, "port");
    KrunConsoleDevice serial = krun_console_builder_build(ports, &e);
    check(e, "console");
    krun_mmio_device_manager_add(dev, serial);
    KrunBlockDevice disk = krun_block_device_new(KRUN_STR("root"), KRUN_PATH(argv[3]),
                                                KRUN_DISK_FORMAT_RAW, &e);
    check(e, "disk");
    krun_block_device_set_read_only(disk, true);
    krun_mmio_device_manager_add(dev, disk);

    KrunPayload linux_image = krun_payload_load_external(KRUN_PATH(argv[1]),
        KRUN_KERNEL_FORMAT_ELF, KRUN_PATH(argv[2]), KRUN_STR(argv[5]), &e);
    check(e, "payload");
    KrunVmmBuilder config = krun_vmm_builder_new();
    krun_vmm_builder_vcpus(config, 1, &e);
    check(e, "cpus");
    krun_vmm_builder_ram_mib(config, (uint32_t)strtoul(argv[4], NULL, 10), &e);
    check(e, "memory");
    krun_vmm_builder_payload(config, linux_image);
    krun_vmm_builder_devices(config, dev);
    krun_vmm_builder_nested_virt(config, false);
    if (strstr(argv[5], "console=ttyS0")) {
        krun_vmm_builder_add_serial_console(config, 0, 1, &e);
        check(e, "debug console");
    }
    KrunVmm vm = krun_vmm_builder_build(config, &e);
    check(e, "build");
    krun_vmm_run_and_exit(vm, &e);
    check(e, "run");
    return 0;
}
