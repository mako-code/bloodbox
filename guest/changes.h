#pragma once
// A normal edit copies only its path and parent directories into the
// writable layer. Inspect that layer first. A directory can be deleted
// or replaced wholesale, so include hidden descendants of its old version.
// All reads stay within one guest workspace tree and never follow a link.
enum tree_pass { COPIED, MISSING, REMOVED };
enum change_kind { ADDED = 1, MODIFIED, DELETED, REPLACED };

static unsigned entry_kind(mode_t mode) {
    return !mode ? 0 : S_ISREG(mode) ? ENTRY_FILE : S_ISDIR(mode) ? ENTRY_DIRECTORY :
           S_ISLNK(mode) ? ENTRY_SYMLINK : ENTRY_OTHER;
}

// Zeroed mode denotes an absent entry, including a removed ancestor.
static int tree_stat(int dir, const char *path, struct stat *s) {
    s->st_mode = 0;
    if (dir < 0) return 0;
    int fd = open_tree(dir, path, O_PATH);
    if (fd < 0) return errno == ENOENT || errno == ENOTDIR || errno == ELOOP ? 0 : -1;
    int rc = fstat(fd, s);
    close(fd);
    return rc;
}

// The metadata test handles size and mode changes. Suppress unchanged
// copy-ups by comparing only equal-size candidates, including binary data.
static int same_contents(struct walk *w, unsigned kind, off_t size) {
    if (kind == ENTRY_DIRECTORY) return 1;
    if (kind != ENTRY_FILE && kind != ENTRY_SYMLINK) return 0;
    if (!size) return 1;
    int flags = kind == ENTRY_SYMLINK ? O_PATH : O_RDONLY;
    int a = open_tree(original, w->path, flags);
    int c = open_tree(workspace, w->path, flags);
    int result = -1;
    if (a < 0 || c < 0) goto out;
    uint8_t before[8192], after[8192];
    if (kind == ENTRY_SYMLINK) {
        ssize_t p = readlinkat(a, "", (char *)before, sizeof before);
        ssize_t q = readlinkat(c, "", (char *)after, sizeof after);
        if (p == size && q == size) result = !memcmp(before, after, size);
        goto out;
    }
    struct stat s;
    if (fstat(a, &s) || !S_ISREG(s.st_mode) || s.st_size != size ||
        fstat(c, &s) || !S_ISREG(s.st_mode) || s.st_size != size) goto out;
    for (off_t pos = 0; pos < size;) {
        if (now_ms() >= w->deadline) { w->summary.reason = SCAN_TIME; goto out; }
        size_t n = size - pos > (off_t)sizeof before ? sizeof before : (size_t)(size-pos);
        if (2*n > WALK_MAX_BYTES-w->summary.bytes) { w->summary.reason = SCAN_BYTES; goto out; }
        if (pread(a, before, n, pos) != (ssize_t)n || pread(c, after, n, pos) != (ssize_t)n)
            goto out;
        w->summary.bytes += 2*n;
        if (memcmp(before, after, n)) { result = 0; goto out; }
        pos += n;
    }
    result = 1;
out:
    if (a >= 0) close(a);
    if (c >= 0) close(c);
    return result;
}

static void scan_changes(struct walk *w, DIR *dir, size_t prefix, unsigned depth, enum tree_pass pass);

static void descend(struct walk *w, unsigned depth, enum tree_pass pass) {
    if (w->summary.reason) return;
    if (depth >= w->options.depth) { w->summary.skipped++; return; }
    int fd = open_tree(pass == COPIED ? overlay : original, w->path, O_RDONLY | O_DIRECTORY);
    DIR *dir = fd < 0 ? NULL : fdopendir(fd);
    if (!dir) {
        if (fd >= 0) close(fd);
        w->summary.skipped++;
        return;
    }
    size_t n = strlen(w->path);
    scan_changes(w, dir, n, depth+1, pass);
    w->path[n] = 0;
    closedir(dir);
}

static void scan_changes(struct walk *w, DIR *dir, size_t prefix, unsigned depth, enum tree_pass pass) {
    while (!w->summary.reason) {
        if (now_ms() >= w->deadline) { w->summary.reason = SCAN_TIME; return; }
        errno = 0;
        struct dirent *entry = readdir(dir);
        if (!entry) {
            if (errno) w->summary.skipped++;
            return;
        }
        const char *name = entry->d_name;
        if (!strcmp(name, ".") || !strcmp(name, "..")) continue;
        if (w->summary.inspected == WALK_MAX_FILES) { w->summary.reason = SCAN_FILES; return; }
        w->summary.inspected++;
        if (*w->exclude && !fnmatch(w->exclude, name, 0)) continue;
        size_t n = strlen(name), start = prefix + !!prefix;
        if (start + n >= sizeof w->path) { w->summary.skipped++; continue; }
        if (prefix) w->path[prefix] = '/';
        memcpy(w->path + start, name, n+1);

        struct stat a = {0}, c = {0};
        if (pass != REMOVED && tree_stat(workspace, w->path, &c)) {
            w->summary.skipped++;
            continue;
        }
        if (pass == MISSING) {
            // Visible names and explicit whiteouts were handled by COPIED.
            // Check for extra names hidden by a newly opaque directory.
            if (c.st_mode) continue;
            struct stat copy;
            if (tree_stat(overlay, w->path, &copy)) { w->summary.skipped++; continue; }
            if (copy.st_mode) continue;
        }
        if (tree_stat(original, w->path, &a)) { w->summary.skipped++; continue; }
        unsigned old = entry_kind(a.st_mode), now = entry_kind(c.st_mode);
        if (!old && !now) continue;
        if (!fnmatch(w->glob, name, 0)) {
            unsigned before = a.st_mode & 0777, mode = c.st_mode & 0777;
            unsigned change = !old ? ADDED : !now ? DELETED : old == now ? MODIFIED : REPLACED;
            int same = 0;
            if (change == MODIFIED && mode == before &&
                (now == ENTRY_DIRECTORY || a.st_size == c.st_size))
                same = same_contents(w, now, c.st_size);
            if (w->summary.reason) return;
            if (same < 0) w->summary.skipped++;
            if (!same) emit_entry(w, (struct scan_record){
                .kind = now ? now : old, .size = now ? c.st_size : a.st_size, .line = old,
                .column = (before << 16) | mode, .text_offset = change
            }, NULL);
        }
        if (now == ENTRY_DIRECTORY) descend(w, depth, COPIED);
        if (old == ENTRY_DIRECTORY)
            descend(w, depth, now == ENTRY_DIRECTORY ? MISSING : REMOVED);
    }
}
