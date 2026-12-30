// SPDX-License-Identifier: GPL-2.0-only OR PolyForm-Noncommercial-1.0.0
/* Shared by the VMM, guest PID 1 and Linux block driver. */
#ifndef BLOODBOX_LAYOUT_H
#define BLOODBOX_LAYOUT_H
#define BB_PORT 0x505
#define BB_ROOT_HINT 0x508
#define BB_PROJECT_HINT 0x50c
#define BB_VOLUME_HINT 0x510
#define BB_WRITE_HINT 0x80000000u
#define BB_VOLUME_SHIFT 17
#define BB_WINDOW_SHIFT 16
#define BB_LOW_MIB 3072u
#define BB_MAX_MIB 65536u
#define BB_BOX 0xc0000000ull
#define BB_HIGH_RAM 0x100000000ull
// Small guests fit with their system image and workspace on 36-bit hosts.
// Wide guests leave the whole RAM aperture (including the MMIO gap) free.
#define BB_DISK(wide) (((wide) ? 66ull : 18ull) << 30)
#define BB_MAX_DISK (16ull << 30)
#define BB_PROJECT(wide) (BB_DISK(wide) + BB_MAX_DISK)
#define BB_VOLUME(wide) (BB_PROJECT(wide) + BB_MAX_DISK)
#define BB_MAX_VOLUME (128ull << 30)
#define BB_MAIL_SIZE (4u * 1024u * 1024u)
// PFNs include the conventional MMIO hole between 3 and 4 GiB.
#define BB_REPORT_SIZE ((BB_MAX_MIB + 1024u) * 32u)
#define BB_YIELD 0xb001
#define BB_YIELD_REPORT 0xb002
#define BB_GATE_OFFSET (1024u * 1024u)
#define BB_GATE_MAX_US 128
enum { BB_PARKED, BB_POSTED, BB_REPLY };
// The guest sets volume_hints when its record of prepared disk ranges is
// current. The host clears it when it replaces or write-protects the disk
// mapping. A new or rewound VM starts with a zeroed page, so it needs no
// other signal, unless its mappings survived. The host never reads this.
struct bb_gate { unsigned int state, us, volume_hints; };
#endif
