#pragma once
// Bounded workspace traversal for agents. The directory stream owns its
// descriptor. All children are opened relative to their containing directory.
#include <dirent.h>
#include <fnmatch.h>

enum { SCAN_MORE = 1, SCAN_FILES, SCAN_BYTES, SCAN_TIME, SCAN_SMALL };
enum { ENTRY_FILE = 1, ENTRY_DIRECTORY, ENTRY_SYMLINK, ENTRY_OTHER };
#define WALK_MAX_FILES 100000u
#define WALK_MAX_BYTES (64u << 20)
#define WALK_MAX_FILE (1u << 20)
#define WALK_PREVIEW 512u

struct scan_summary {
    uint32_t count, inspected, skipped, bytes, reason;
};
struct scan_record {
    uint64_t size;
    uint32_t path_len, kind, line, column, text_len, text_offset;
};
_Static_assert(sizeof(struct scan_summary) == 20 && sizeof(struct scan_record) == 32,
               "workspace records require the wire layout");

struct walk {
    struct scan_summary summary;
    struct { uint32_t depth, maximum, capacity, flags; } options;
    uint32_t skip;
    int64_t deadline;
    char *glob, *exclude, *query, *data;
    char path[4096];
};

static int open_tree(int dir, const char *name, int flags) {
    struct open_how how = {
        .flags = flags | O_CLOEXEC | O_NOFOLLOW | ((flags & O_PATH) ? 0 : O_NONBLOCK),
        .resolve = RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_XDEV,
    };
    return syscall(SYS_openat2, dir, name, &how, sizeof how);
}

static void emit_entry(struct walk *w, struct scan_record record, const char *text) {
    if (w->skip) { w->skip--; return; }
    if (w->summary.count == w->options.maximum) {
        w->summary.reason = SCAN_MORE;
        return;
    }
    record.path_len = strlen(w->path);
    size_t n = sizeof record + record.path_len + record.text_len;
    if (n > w->options.capacity - b->result.out_len) {
        w->summary.reason = w->summary.count ? SCAN_MORE : SCAN_SMALL;
        return;
    }
    uint8_t *p = b->out + b->result.out_len;
    memcpy(p, &record, sizeof record);
    memcpy(p + sizeof record, w->path, record.path_len);
    if (record.text_len)
        memcpy(p + sizeof record + record.path_len, text, record.text_len);
    b->result.out_len += n;
    w->summary.count++;
}

// Report the first match per line. Count byte columns from one. Long lines
// retain the match, a little preceding context, and a clipping indication.
static void match_lines(struct walk *w, size_t n) {
    const char *at = w->data, *end = at + n;
    uint32_t line = 1;
    const size_t query_len = strlen(w->query);
    while (at < end && !w->summary.reason) {
        const char *hit = w->options.flags & 2 ? strcasestr(at, w->query) :
                          memmem(at, end - at, w->query, query_len);
        if (!hit) break;
        const char *newline;
        while ((newline = memchr(at, '\n', hit - at))) {
            at = newline + 1;
            line++;
        }
        newline = memchr(hit, '\n', end - hit);
        const char *last = newline ? newline : end;
        if (last > hit + query_len && last[-1] == '\r') last--;
        const char *start = last - at > WALK_PREVIEW && hit - at > 120 ? hit - 120 : at;
        while (start < hit && ((unsigned char)*start & 0xc0) == 0x80) start++;
        const char *past = last - start > WALK_PREVIEW ? start + WALK_PREVIEW : last;
        while (past < last && past > hit + query_len && ((unsigned char)*past & 0xc0) == 0x80) past--;
        uint32_t offset = (uint32_t)(start - at);
        if (past < last || start > at) offset |= 0x80000000u;
        emit_entry(w, (struct scan_record){.size = n, .kind = ENTRY_FILE,
            .line = line, .column = (uint32_t)(hit - at) + 1, .text_len = past - start,
            .text_offset = offset}, start);
        if (!newline) break;
        at = newline + 1;
        line++;
        if (!w->summary.reason && now_ms() >= w->deadline) w->summary.reason = SCAN_TIME;
    }
}

static void search_file(struct walk *w, int dir, const char *name, uint64_t size) {
    if (!size) return;
    if (size > WALK_MAX_FILE) { w->summary.skipped++; return; }
    if (size > WALK_MAX_BYTES - w->summary.bytes) { w->summary.reason = SCAN_BYTES; return; }
    int fd = open_tree(dir, name, O_RDONLY);
    if (fd < 0) { w->summary.skipped++; return; }
    struct stat s;
    ssize_t n = -1;
    if (!fstat(fd, &s) && S_ISREG(s.st_mode) && (uint64_t)s.st_size == size)
        n = pread(fd, w->data, size, 0);
    close(fd);
    if (n > 0) w->summary.bytes += n;
    if (n != (ssize_t)size || memchr(w->data, 0, size)) { w->summary.skipped++; return; }
    w->data[n] = 0;
    match_lines(w, n);
}

static void scan_dir(struct walk *w, DIR *directory, size_t prefix, unsigned depth) {
    while (!w->summary.reason) {
        if (now_ms() >= w->deadline) { w->summary.reason = SCAN_TIME; break; }
        errno = 0;
        struct dirent *entry = readdir(directory);
        if (!entry) {
            if (errno) w->summary.skipped++;
            break;
        }
        const char *name = entry->d_name;
        if (!strcmp(name, ".") || !strcmp(name, "..")) continue;
        if (w->summary.inspected == WALK_MAX_FILES) { w->summary.reason = SCAN_FILES; break; }
        w->summary.inspected++;
        if ((name[0] == '.' && !(w->options.flags & 1)) ||
            (*w->exclude && !fnmatch(w->exclude, name, 0))) continue;
        size_t len = strlen(name), start = prefix + !!prefix;
        if (start + len >= sizeof w->path) { w->summary.skipped++; continue; }
        if (prefix) w->path[prefix] = '/';
        memcpy(w->path + start, name, len + 1);
        int parent = dirfd(directory);
        struct stat s;
        if (fstatat(parent, name, &s, AT_SYMLINK_NOFOLLOW)) { w->summary.skipped++; continue; }
        unsigned kind = S_ISREG(s.st_mode) ? ENTRY_FILE : S_ISDIR(s.st_mode) ? ENTRY_DIRECTORY :
                        S_ISLNK(s.st_mode) ? ENTRY_SYMLINK : ENTRY_OTHER;
        if (!fnmatch(w->glob, name, 0)) {
            if (!w->data) emit_entry(w, (struct scan_record){.size = s.st_size, .kind = kind}, NULL);
            else if (kind == ENTRY_FILE) search_file(w, parent, name, s.st_size);
        }
        if (!w->summary.reason && kind == ENTRY_DIRECTORY && depth < w->options.depth) {
            int fd = open_tree(parent, name, O_RDONLY | O_DIRECTORY);
            DIR *sub = fd < 0 ? NULL : fdopendir(fd);
            if (!sub) {
                if (fd >= 0) close(fd);
                w->summary.skipped++;
                continue;
            }
            scan_dir(w, sub, start + len, depth + 1);
            closedir(sub);
        }
    }
}

#include "changes.h"

static void walk_workspace(void) {
    struct walk w = {.deadline = now_ms() + b->timeout_ms};
    if (b->length < sizeof w.options || b->offset > 1000000 ||
        b->arg_bytes >= sizeof w.path) goto invalid;
    memcpy(&w.options, b->data, sizeof w.options);
    if (!w.options.maximum || w.options.maximum > 512 || !w.options.depth || w.options.depth > 64 ||
        w.options.capacity > b->limit || w.options.capacity < sizeof w.summary ||
        w.options.flags > 3) goto invalid;
    w.skip = b->offset;
    char *at = (char *)b->data + sizeof w.options, *end = (char *)b->data + b->length;
    w.glob = field(&at, end);
    w.exclude = field(&at, end);
    w.query = field(&at, end);
    if (!w.glob || !w.exclude || !w.query || at != end || !*w.glob ||
        strlen(w.glob) > 255 || strlen(w.exclude) > 255 || strlen(w.query) > 256 ||
        (b->op == SEARCH && !*w.query)) goto invalid;
    memcpy(w.path, b->arg, b->arg_bytes + 1);
    int changes = b->op == CHANGES;
    if (changes && *w.path) goto invalid;
    if (changes && overlay < 0) { errno = ENOTSUP; return error_reply(); }
    int fd = open_tree(changes ? overlay : workspace, *w.path ? w.path : ".", O_RDONLY | O_DIRECTORY);
    if (fd < 0) return error_reply();
    DIR *root = fdopendir(fd);
    if (!root) { int err = errno; close(fd); errno = err; return error_reply(); }
    if (b->op == SEARCH && !(w.data = malloc(WALK_MAX_FILE + 1))) {
        closedir(root);
        errno = ENOMEM;
        return error_reply();
    }
    b->result.out_len = sizeof w.summary;
    if (changes) scan_changes(&w, root, 0, 1, COPIED);
    else scan_dir(&w, root, b->arg_bytes, 1);
    closedir(root);
    free(w.data);
    memcpy(b->out, &w.summary, sizeof w.summary);
    return;
invalid:
    errno = EINVAL;
    error_reply();
}
