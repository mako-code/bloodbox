#pragma once
// One guest entry for a set of small file operations. A private VM mark
// handles optional atomicity. Individual writes always use a staged rename.
enum { CHANGE_WRITE = 1, CHANGE_MKDIR, CHANGE_PARENTS, CHANGE_REMOVE, CHANGE_MOVE };

static int change_path(char *path) {
    if (!path || !*path || strlen(path) > 4095) return -1;
    unsigned depth = 0;
    for (char *at = path; ; ) {
        size_t n = strcspn(at, "/");
        if (!n || n > 255 || ++depth > 64 ||
            (n == 1 && *at == '.') || (n == 2 && !memcmp(at, "..", 2)) ||
            (n == sizeof staging - 1 && !memcmp(at, staging, n))) return -1;
        if (!at[n]) return 0;
        at += n + 1;
    }
}

static int parent_dir(char *path, char **leaf) {
    char *slash = strrchr(path, '/');
    if (slash) *slash = 0;
    *leaf = slash ? slash + 1 : path;
    return open_tree(workspace, slash ? path : ".", O_DIRECTORY | O_PATH);
}

static int ensure_dirs(char *path) {
    int dir = workspace;
    for (char *name = path; ; ) {
        char *next = strchr(name, '/');
        if (next) *next = 0;
        if (mkdirat(dir, name, 0755) && errno != EEXIST) break;
        int child = open_tree(dir, name, O_DIRECTORY | O_PATH);
        if (child < 0) break;
        if (dir != workspace) close(dir);
        dir = child;
        if (!next) { close(dir); return 0; }
        name = next + 1;
    }
    int saved = errno;
    if (dir != workspace) close(dir);
    errno = saved;
    return -1;
}

static int change_entry(unsigned op, char *path, char *to) {
    if (op == CHANGE_PARENTS) return ensure_dirs(path);
    char *from, *target;
    int dir = parent_dir(path, &from), out = -1;
    if (dir < 0) return -1;
    int rc = -1;
    if (op == CHANGE_MKDIR) rc = mkdirat(dir, from, 0755);
    else if (op == CHANGE_MOVE) {
        out = parent_dir(to, &target);
        if (out >= 0)
            rc = syscall(SYS_renameat2, dir, from, out, target, RENAME_NOREPLACE);
    } else if (op == CHANGE_REMOVE) {
        struct stat st;
        if (!fstatat(dir, from, &st, AT_SYMLINK_NOFOLLOW))
            rc = unlinkat(dir, from, S_ISDIR(st.st_mode) ? AT_REMOVEDIR : 0);
    } else errno = EINVAL;
    int saved = errno;
    if (out >= 0) close(out);
    close(dir);
    errno = saved;
    return rc;
}

static void mutate(void) {
    int64_t deadline = now_ms() + b->timeout_ms;
    uint32_t done = 0;
    char *at = (char *)b->data, *end = at + b->length;
    if (!b->offset || b->offset > 128 || b->limit < 4) goto invalid;
    while (done < b->offset) {
        if (now_ms() >= deadline) {
            b->result.flags = 4;
            errno = ETIMEDOUT;
            goto failed;
        }
        uint32_t item[3];
        if ((size_t)(end - at) < sizeof item) goto invalid;
        memcpy(item, at, sizeof item);
        at += sizeof item;
        uint32_t op = item[0], mode = item[1], bytes = item[2];
        char *path = field(&at, end);
        if (change_path(path)) goto invalid;
        if (op == CHANGE_WRITE) {
            if (mode > 01000 || bytes > (size_t)(end - at)) goto invalid;
            if (upload_part(WRITE, path, (uint8_t *)at, bytes, mode, 1)) goto failed;
            at += bytes;
        } else {
            if (op < CHANGE_MKDIR || op > CHANGE_MOVE || bytes || mode != 01000) goto invalid;
            char *to = op == CHANGE_MOVE ? field(&at, end) : NULL;
            if (op == CHANGE_MOVE && change_path(to)) goto invalid;
            if (change_entry(op, path, to)) goto failed;
        }
        done++;
    }
    if (at != end) goto invalid;
    goto reply;
invalid:
    errno = EINVAL;
failed:
    error_reply();
reply:
    memcpy(b->out, &done, sizeof done);
    b->result.out_len = sizeof done;
}
