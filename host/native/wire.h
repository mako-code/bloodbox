#pragma once
#include <stdint.h>

// The fast kernel maps the mailbox directly. The stock kernel transfers
// these same records via aligned, direct I/O to a private virtio device.
#include "layout.h"
#define BB_DATA (256 * 1024)
// A wall-clock refresh after an idle gap, with no entropy in the seed field.
#define BB_TIME_ONLY (UINT64_C(1) << 63)
enum { EXEC = 1, READ, WRITE, PING, TRIM, SPAWN, READ_MANY, TERM_OPEN, TERM_IO, TERM_CLOSE,
       PUT_START, PUT_MORE, PUT_END, PUT_ABORT, VOLUME_FREEZE, FIND, SEARCH,
       PYTHON, JAVASCRIPT, CELL_CLOSE, JOB_START, JOB_POLL, JOB_STOP, WAIT_PORT, TCP, ADVANCE,
       SHELL, CHANGES, ORIGINAL, READLINK, ORIGINAL_LINK, JOB_PAUSE, JOB_RESUME, JOB_LIST,
       QUIESCE, THAW, MUTATE, STREAM_OPEN, STREAM_IO, STREAM_CLOSE, STREAM_LIST,
       PROCESS_START, PROCESS_IO, PROCESS_SIGNAL, PROCESS_CLOSE, PROCESS_LIST,
       EXEC_MANY };
#define BB_PROC_ACTIVE 8
#define BB_PROC_PAUSED 16
#define BB_PROC_INPUT_CLOSED 32
#define BB_PROC_STDOUT_EOF 64
#define BB_PROC_STDERR_EOF 128
#define BB_PROC_VALID 256
#define BB_PROC_PENDING 512
#define BB_STREAM_OPEN 8
#define BB_READ_EOF 16
#define BB_WRITE_CLOSED 32
#define BB_TTY_ACTIVE 8
#define BB_CELL_ACTIVE 8
#define BB_JOB_ACTIVE 8
#define BB_JOB_PAUSED 16
struct result {
    int32_t code;
    uint32_t out_len, err_len, flags, accepted;
    uint64_t out_total, err_total;
};
struct mailbox {
    uint32_t op, timeout_ms, limit, length;
    uint64_t offset, realtime_ns;
    uint8_t seed[32];
    uint32_t arg_bytes;
    char arg[65536];
    _Alignas(512) uint8_t data[BB_DATA];
    struct result result;
    uint8_t out[BB_DATA];
    _Alignas(512) uint8_t err[BB_DATA];
};
_Static_assert(sizeof(struct mailbox) <= BB_MAIL_SIZE - BB_REPORT_SIZE, "mailbox too large");

// For directly mapped mailboxes only. Keep the handshake outside every
// guest request, response and free-page report.
#define BB_GATE(b) ((struct bb_gate *)((uint8_t *)(b) + BB_GATE_OFFSET))
_Static_assert(sizeof(struct mailbox) <= BB_GATE_OFFSET && BB_GATE_OFFSET + sizeof(struct bb_gate) <
               BB_MAIL_SIZE - BB_REPORT_SIZE, "mailbox gate overlap");

// Raised by the host while a call runs, on its own cache line. The guest
// only reads it, and its kernel has no part in it.
#define BB_CANCEL(b) ((uint32_t *)((uint8_t *)(b) + BB_GATE_OFFSET + 64))
_Static_assert(BB_GATE_OFFSET + 64 + sizeof(uint32_t) < BB_MAIL_SIZE - BB_REPORT_SIZE, "cancel flag overlap");

#define BB_REPLY_OFFSET __builtin_offsetof(struct mailbox, result)
_Static_assert(BB_REPLY_OFFSET % 512 == 0, "reply must be sector aligned");
