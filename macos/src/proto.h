/* Wire protocol between the host VMM and the guest agent (virtio-console port).
 * Little endian on both sides. Every request gets exactly one response.
 * The host treats every byte coming from the guest as untrusted. */
#pragma once
#include <stdint.h>

#define BB_MAGIC 0x34584242u /* "BBX4"; also ties snapshots to the agent they contain */
#define BB_MAX_PAYLOAD (16u << 20)

enum {
    BB_PING = 1,
    BB_EXEC,  /* payload: struct bb_exec, strings, stdin. a=timeout ms, b=limit per stream, c=0 or BB_CAPTURE | capture << 1 */
    BB_READ,  /* payload: path. a=offset, b=limit */
    BB_WRITE, /* payload: path, data. a=path length, b=1 to append */
    BB_EDIT,  /* payload: path, old, new. a=path length, b=old length, c=1 replace all */
    BB_INFO,  /* reply payload: text */
    BB_SEED,  /* payload: entropy. a=unix seconds, b=nanoseconds. After boot or restore. Reply value: BB_CAN_... */
    BB_TRIM,  /* drop the page cache if it exceeds a KiB, so that free memory can be returned. b=1 only notes what is cached now. Later calls with a>0 do not count that much */
    BB_READ_MANY, /* payload: a paths, NUL terminated. b=limit per file. Reply: a struct bb_file and its data per path */
    BB_EXEC_MANY, /* payload: per step a struct bb_exec, strings, stdin. a=timeout ms for all, b=limit per stream, c=BB_STOP | capture << 1 | steps << 8 */
    BB_SYNC,  /* flush the root filesystem; c=1 also remounts read-only */
    BB_PROC_START,  /* payload: struct bb_exec, strings. a=id, b=slot or 0 */
    BB_PROC_IO,     /* payload: struct bb_proc_io, input */
    BB_PROC_SIGNAL, /* a=id, b=BB_PAUSE..., c=timeout ms */
    BB_PROC_CLOSE,  /* a=id. An unknown id is no error */
    BB_PROC_LIST,   /* reply payload: a struct bb_proc per slot in use */
    BB_RUN_STEPS,   /* like BB_EXEC_MANY, but a step may also be a file operation or a cell */
    BB_CELL,        /* payload: source. a=timeout ms, b=limit per stream, c=BB_CAPTURE | capture << 1 | language << 4 | forked << 8. Reply like BB_EXEC */
    BB_CELL_CLOSE,  /* no interpreter is no error */
    BB_TERM_OPEN,   /* payload: struct bb_term, struct bb_exec, strings, input */
    BB_TERM_IO,     /* payload: struct bb_term, input */
    BB_TERM_CLOSE,  /* no terminal is no error */
    BB_TCP,         /* payload: input. a=timeout ms, b=limit, c=port | BB_ONLY_CONNECT */
    BB_CONNECT,     /* a=timeout ms, b=port, c=id */
    BB_STREAM,      /* payload: input. a=wait ms, b=limit, c=id | BB_SEND_EOF | BB_NO_READ */
    BB_DISCONNECT,  /* c=id. An unknown id is no error */
    BB_CONNECTIONS, /* reply payload: a struct bb_conn per connection */
    BB_JOB_START,   /* payload: struct bb_exec, strings, stdin. a=slot */
    BB_JOB_POLL,    /* a=slot, b=wait ms, c=limit per stream */
    BB_JOB_STOP,    /* a=slot, c=limit per stream. Frees the slot */
    BB_JOB_PAUSE,   /* a=slot, b=timeout ms */
    BB_JOB_RESUME,  /* a=slot */
    BB_JOB_LIST,    /* reply payload: a struct bb_job per job */
    BB_ADVANCE,     /* a=ms: let everything that lives go on for so long, and only then reply */
};

struct bb_req {
    uint32_t magic, op, seq, len;
    uint64_t a, b, c;
};

/* The strings are cwd, argv[0..argc-1], then "NAME=value" times envc, each NUL terminated and
 * strs_len bytes in total. Everything after them is stdin. There is no shell unless argv names one. */
struct bb_exec { uint32_t argc, envc, strs_len, in_len; }; /* in_len: only used by BB_EXEC_MANY */
#define BB_MAX_ARGS 4096
#define BB_MAX_ENV 1024

/* BB_EXEC_MANY replies with value = number of steps started. stdout holds a struct bb_row and the captured stdout of each,
 * stderr their captured stderr back to back. code is the first nonzero one, or 124 with BB_TIMED_OUT. */
struct bb_row { uint32_t code, flags, out_len, err_len; uint64_t out_total, err_total, elapsed_us; };
/* A file operation as a step of BB_RUN_STEPS: argc = 0, envc = BB_READ or BB_WRITE, the path as the only string, then as stdin the offset
 * (8 bytes) or the data. What is read becomes stdout, always from the offset on, with all that remains of the file as out_total. When it
 * fails, code is 1 and stderr says why.
 * A cell: argc = 0, envc = BB_CELL | language << 8 | forked << 16 or BB_CELL_CLOSE, one empty string, then as stdin the source. */
#define BB_MAX_STEPS 128
#define BB_GROUP_MAX (256u << 10) /* a request, and each half of a reply */
#define BB_STOP 1u
enum { BB_HEAD, BB_TAIL, BB_HEAD_TAIL }; /* which part of longer output to keep */

/* BB_EXEC with BB_CAPTURE replies like a group of one step: stdout is preceded by its struct bb_row. An agent from before this existed,
 * which a checkpoint may still contain, would ignore the bit. It does not claim BB_CAN_CAPTURE, and the host must not ask it. */
#define BB_CAPTURE 1u
#define BB_CAN_CAPTURE 1u
#define BB_CAN_PROCESS 2u /* the BB_PROC_ requests, which also need cgroups in the guest kernel */
#define BB_CAN_STEPS 4u   /* BB_RUN_STEPS */
#define BB_CAN_CELLS 8u   /* BB_CELL, BB_CELL_CLOSE, and both as steps; needs cgroups too */
#define BB_CAN_PTY 16u    /* the BB_TERM_ requests; need cgroups too */
#define BB_CAN_LOOPBACK 64u /* BB_TCP, and the requests for connections */
#define BB_IS_DOCKER 128u /* a VM of the Docker profile, also when it comes from a checkpoint: its user can become root in it */
#define BB_CAN_JOBS 256u  /* the BB_JOB_ requests and BB_ADVANCE; need cgroups too */
#define BB_HAS_TTY 32u    /* no ability, but a state: a terminal is open in the VM that has just been started or restored */

/* At most one resident interpreter. When another language is asked for, BB_CELL replies -EBUSY with value = the language that is running. */
enum { BB_SHELL = 1, BB_PYTHON, BB_JAVASCRIPT };
#define BB_MAX_SOURCE (1u << 20)
static inline const char *bb_language(uint64_t l) { return l == BB_SHELL ? "shell" : l == BB_PYTHON ? "python" : "javascript"; }

struct bb_file { int32_t code; uint32_t len; uint64_t size; };
#define BB_MAX_FILES 128

/* Live processes: a command that goes on between requests, with pipes that stay in the guest. The host names it with a random id, so that
 * a handle from another branch of a checkpoint cannot reach a different process. START, IO and SIGNAL reply with a struct bb_proc in front
 * of stdout and value = input bytes accepted. code > 0: the program could not be started, and stderr says why. */
struct bb_proc { uint64_t id; uint32_t slot, pid, flags, code; uint64_t in, out, err; }; /* in, out, err: bytes moved since the start */
#define BB_SLOTS 8
#define BB_MAX_ID ((1ull << 48) - 1)
#define BB_PIPE_MAX (256u << 10) /* per pipe and request */
#define BB_LINE_MAX 4096u
enum { BB_RUNNING = 1, BB_PAUSED = 2, BB_IN_CLOSED = 4, BB_OUT_EOF = 8, BB_ERR_EOF = 16 }; /* flags of a bb_proc */
/* Waits until there is output or a change of state. max bounds stdout and stderr together; with 0 nothing is read and BB_PENDING tells
 * whether there is anything. BB_SHUT closes stdin after the last byte of input. BB_LINE ends stdout after the first newline. */
struct bb_proc_io { uint64_t id; uint32_t wait_ms, limit, max, how; };
enum { BB_SHUT = 1, BB_LINE = 2 };
enum { BB_PAUSE = 1, BB_RESUME, BB_KILL, BB_INTERRUPT, BB_TERMINATE };

/* Jobs: like live processes, but named by their slot, which they share with these, and without anybody having to read their output. It is always
 * taken from the pipes, and the last BB_LOG_MAX bytes of each stream are kept, also after the end, until the slot is freed. A job is over when its
 * program is; what that has left behind is killed with the next BB_JOB_POLL. All but BB_JOB_LIST and BB_ADVANCE reply with a struct bb_job,
 * BB_JOB_POLL and BB_JOB_STOP also with the tails: they follow it, first of stdout, then as stderr. */
struct bb_job { uint32_t slot, pid, flags, code; uint64_t out, err; }; /* flags: BB_RUNNING, BB_PAUSED. out, err: bytes written since the start */
#define BB_LOG_MAX (64u << 10)

/* At most one terminal: a command on a pseudoterminal that goes on between requests. BB_TERM_OPEN and BB_TERM_IO wait until there is output and all
 * input has been taken, for wait_ms at most, or until the limit is reached. What is not returned stays in the pseudoterminal. They reply with value = input bytes
 * taken and the output as stdout. As long as BB_TTY is set the terminal is open. Without it the command has ended, code is its exit status,
 * everything it had written has been delivered, and the terminal is gone. */
struct bb_term { uint32_t wait_ms, limit, rows, cols; }; /* rows and cols: both 0 for 24 and 80, or to leave them as they are */
#define BB_TTY_MAX (256u << 10) /* limit */
#define BB_TTY_INPUT (1u << 20)

/* TCP to 127.0.0.1 in the guest, and nowhere else: a request has a port and never an address.
 * BB_TCP sends its input, closes that direction and reads until the end or the first byte beyond the limit. BB_CONNECT makes a connection that the agent keeps
 * under an id of the client's, and BB_STREAM moves bytes in both directions: until all input has been taken and there is output, or until the wait is over. What is not
 * returned stays in the socket. All reply with value = input bytes taken and the output as stdout, BB_TCP also with an error. BB_STREAM reports an error only
 * when nothing has been moved, and then every time. */
struct bb_conn { uint64_t id, sent, received; uint32_t port, flags; }; /* flags: BB_EOF, BB_SENT_EOF */
#define BB_CONNS 16
#define BB_NET_MAX (256u << 10)  /* limit, and input of BB_STREAM */
#define BB_TCP_INPUT (1u << 20)
#define BB_ONLY_CONNECT (1u << 16) /* no exchange, only see whether somebody listens */
#define BB_SEND_EOF (1ull << 48)
#define BB_NO_READ (1ull << 49)

#define BB_TIMED_OUT 1u
#define BB_OUT_TRUNC 2u
#define BB_ERR_TRUNC 4u
#define BB_PENDING 8u
#define BB_RESIDENT 16u /* after a cell: the interpreter goes on */
#define BB_TTY 32u      /* the terminal is open */
#define BB_EOF 64u      /* the other side of a connection has sent everything, and it has been read */
#define BB_SENT_EOF 128u /* this side has */
#define BB_OPEN 256u    /* there is a connection with this id */

struct bb_rsp {
    uint32_t magic, seq;
    int32_t code; /* exec: exit status (128+signal). others: 0 or -errno */
    uint32_t flags;
    uint32_t out_len, err_len; /* payload is stdout then stderr */
    uint64_t value;            /* read: file size, edit: replacements */
};

/* What a Linux error number means for a file operation. */
static inline const char *bb_error(int e)
{
    switch (e) {
    case 1: return "operation not permitted";
    case 2: return "no such file or directory";
    case 12: return "out of memory";
    case 13: return "permission denied";
    case 17: return "file exists";
    case 18: return "path escapes the workspace";
    case 20: return "not a directory";
    case 21: return "is a directory";
    case 22: return "not a regular file or invalid argument";
    case 24: return "too many are open";
    case 27: return "file too large";
    case 32: return "closed for writing";
    case 104: return "connection reset";
    case 28: return "no space left on device";
    case 36: return "file name too long";
    case 40: return "too many symbolic links";
    default: return "guest error";
    }
}
