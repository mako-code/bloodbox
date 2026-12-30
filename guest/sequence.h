#pragma once
// One mailbox exchange. Mixed steps use the same file, cell and command
// implementations as standalone requests, including process-tree cleanup.
// The request stays intact even when tail capture reuses the stdin buffer.
struct step_result {
    uint32_t code, flags, out_len, err_len;
    uint64_t out_total, err_total, us;
};
_Static_assert(sizeof(struct step_result) == 40, "command result size");

static uint64_t command_time(void) {
    struct timespec t;
    CHECK(clock_gettime(CLOCK_MONOTONIC, &t));
    return (uint64_t)t.tv_sec * 1000000 + t.tv_nsec / 1000;
}

static void execute_many(void) {
    struct mailbox *group = b;
    const uint64_t end = command_time() + (uint64_t)group->timeout_ms * 1000;
    const uint64_t count = group->offset;
    uint32_t limit, flags;
    if (group->length < 8 || !count || count > 128) goto invalid;
    memcpy(&limit, group->data, 4);
    memcpy(&flags, group->data + 4, 4);
    // Older agents reject this bit before executing any commands. The
    // original command-only format is unchanged.
    int mixed = flags & 8;
    flags &= ~8u;
    if (!limit || limit > BB_DATA / count - sizeof(struct step_result) ||
        flags > 6 || (flags & 3) == 3) goto invalid;

    // Scratch lives in PID 1, outside the group mailbox. Only fault in the
    // command, stdin and stream pages we need. Release them at the end.
    struct mailbox *step = mmap(NULL, sizeof *step, PROT_READ | PROT_WRITE,
                               MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (step == MAP_FAILED) return error_reply();
    uint32_t pos = 8;
    struct result *total = &group->result;
    for (unsigned i = 0; i < count; i++) {
        uint32_t args, input, op = SPAWN;
        uint64_t offset = flags & 3;
        if (mixed) {
            if (group->length - pos < 12) goto fail;
            memcpy(&op, group->data + pos, 4);
            memcpy(&offset, group->data + pos + 4, 8);
            pos += 12;
        }
        if (group->length - pos < 8) goto fail;
        memcpy(&args, group->data + pos, 4);
        memcpy(&input, group->data + pos + 4, 4);
        pos += 8;
        if (args >= sizeof step->arg || args > group->length - pos ||
            input > group->length - pos - args) goto fail;
        switch (op) {
        case SPAWN:
            if (args < 5 || offset > 2) goto fail;
            break;
        case PYTHON: case JAVASCRIPT: case SHELL:
            if (args < 5 || !input || offset > 6 || (offset & 3) == 3) goto fail;
            break;
        case CELL_CLOSE:
            if (args || input || offset) goto fail;
            break;
        case READ: case WRITE:
            if (!args || args >= 4096 || memchr(group->data + pos, 0, args) ||
                (op == READ ? input || offset > INT64_MAX : offset != 0)) goto fail;
            break;
        default: goto fail;
        }
        step->op = op;
        step->offset = offset;
        step->limit = limit;
        step->arg_bytes = args;
        step->length = input;
        memcpy(step->arg, group->data + pos, args);
        step->arg[args] = 0;
        if (input) memcpy(step->data, group->data + pos + args, input);
        pos += args + input;
        uint64_t start = command_time();
        if (start >= end) {
            total->flags = 4;
            total->code = 124;
            break;
        }
        step->timeout_ms = (end - start + 999) / 1000;
        step->result = (struct result){0};
        b = step;
        if (op == SPAWN) execute();
        else if (op == READ) read_file();
        else if (op == WRITE) write_file();
        else if (quiescent && op != CELL_CLOSE) { errno = EBUSY; error_reply(); }
        else run_cell();
        b = group;
        struct result *r = &step->result;
        struct step_result record = {r->code, r->flags, r->out_len, r->err_len,
                                     r->out_total, r->err_total, command_time() - start};
        if (r->out_len > limit || r->err_len > limit) goto fail;
        memcpy(group->out + total->out_len, &record, sizeof record);
        total->out_len += sizeof record;
        if (r->out_len) memcpy(group->out + total->out_len, step->out, r->out_len);
        if (r->err_len) memcpy(group->err + total->err_len, step->err, r->err_len);
        total->out_len += r->out_len;
        total->err_len += r->err_len;
        total->out_total++;
        if (!total->code) total->code = r->code;
        if (r->flags & 4) {
            total->flags = 4;
            total->code = 124;
            break;
        }
        if (r->code && (flags & 4)) break;
    }
    if (total->out_total == count && pos != group->length) goto fail;
    CHECK(munmap(step, sizeof *step));
    return;
fail:
    CHECK(munmap(step, sizeof *step));
    group->result = (struct result){0};
invalid:
    errno = EINVAL;
    error_reply();
}
