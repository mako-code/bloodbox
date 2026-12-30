// Distribution-kernel PID 1 support. One private Virtio block queue
// carries tool calls. No custom kernel driver or raw I/O permissions.
#ifdef BB_COMPAT
static void compat_setup(void) {
    b = mmap(NULL, BB_MAIL_SIZE, PROT_READ | PROT_WRITE,
             MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (b == MAP_FAILED) CHECK(-1);
    CHECK(madvise(b, BB_MAIL_SIZE, MADV_DONTFORK));
    // Machine operator supplied modules, loaded in dependency order.
    for (unsigned i = 0; i < 32; i++) {
        char file[32];
        snprintf(file, sizeof file, "/module%02u.ko", i);
        int fd = open(file, O_RDONLY | O_CLOEXEC);
        if (fd < 0 && errno == ENOENT) break;
        CHECK(fd);
        CHECK(syscall(SYS_finit_module, fd, "", 0));
        close(fd);
        CHECK(unlink(file));
    }
    // Probe by serial number. Linux may enumerate disks in any order.
    mkdirs("/devices", 0755);
    CHECK(mount("sysfs", "/devices", "sysfs", MS_RDONLY | MS_NODEV | MS_NOSUID | MS_NOEXEC, NULL));
    for (char letter = 'a'; letter <= 'd'; letter++) {
        char path[64], id[32] = {0};
        snprintf(path, sizeof path, "/devices/block/vd%c/serial", letter);
        int fd = open(path, O_RDONLY | O_CLOEXEC);
        if (fd < 0 && errno == ENOENT) continue;
        CHECK(fd);
        CHECK(read(fd, id, sizeof id - 1));
        close(fd);
        id[strcspn(id, "\n")] = 0;
        if (strcmp(id, "bbroot") && strcmp(id, "bbproject") && strcmp(id, "bbdata") &&
            strcmp(id, "bbchannel")) {
            errno = ENODEV;
            CHECK(-1);
        }
        snprintf(path, sizeof path, "/dev/%s", id);
        char disk[] = "vda";
        disk[2] = letter;
        CHECK(symlink(disk, path));
    }
    CHECK(umount("/devices"));
    channel = open("/dev/bbchannel", O_RDWR | O_CLOEXEC | O_DIRECT);
    CHECK(channel);
}

static void sectors(int write, size_t offset, size_t len) {
    if (!len) return;
    size_t size = (len + 511) & ~(size_t)511;
    uint8_t *p = (uint8_t *)b + offset;
    ssize_t n = write ? pwrite(channel, p, size, offset) : pread(channel, p, size, offset);
    if (n != (ssize_t)size) CHECK(-1);
}

static void compat_exchange(int initial) {
    if (!initial) {
        size_t bytes = sizeof b->result + b->result.out_len;
        if (bytes > 512) sectors(1, BB_REPLY_OFFSET + 512, bytes - 512);
        sectors(1, offsetof(struct mailbox, err), b->result.err_len);
    }
    // The host releases this final 512-byte request only on resume.
    sectors(1, BB_REPLY_OFFSET, 512);
    sectors(0, 0, 512);
    if (b->arg_bytes >= sizeof b->arg || b->length > BB_DATA || b->limit > BB_DATA)
        _exit(1);
    size_t bytes = offsetof(struct mailbox, arg) + b->arg_bytes;
    if (bytes > 512) sectors(0, 512, bytes - 512);
    b->arg[b->arg_bytes] = 0;
    sectors(0, offsetof(struct mailbox, data), b->length);
}
#endif
