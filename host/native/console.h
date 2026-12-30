#pragma once
#include <stdint.h>
#include <stddef.h>

#define BB_UART_IN 4096
#define BB_UART_OUT 16384
// The two original values remain valid in old checkpoints.
enum bb_uart_tx { BB_TX_ACKED, BB_TX_EMPTY, BB_TX_DRAINING };
#define BB_HVC_BASE (BB_MMIO_BASE + 7 * 4096ull)
#define BB_HVC_IRQ 15
// Value 1 also covers older checkpoints, which stored a boolean.
enum bb_halt_reason {
    BB_HALT_UNKNOWN = 1, BB_HALT_RESET, BB_HALT_POWEROFF, BB_HALT_CRASH
};
// ACPI hardware-reduced sleep control and status, both one byte.
#define BB_SLEEP_CONTROL 0x604
#define BB_SLEEP_STATUS  0x605
#define BB_SLEEP_S5 5
// Only fixed-width device state is serialized. Indices are checked on load.
struct bb_uart {
    uint8_t divisor[2], ier, fcr, lcr, mcr, scratch;
    uint8_t transmit, asserted, overrun, halted, gap;
    uint32_t first, count, pending;
    uint8_t rx[BB_UART_IN], tx[BB_UART_OUT];
};
_Static_assert(offsetof(struct bb_uart, first) == 12, "retain the original UART checkpoint layout");

struct machine;
struct kvm_run;
int bb_hvc_mmio(struct machine *m, struct kvm_run *r);
int bb_hvc_resume(struct machine *m);
int bb_console_ready(const struct machine *m, uint32_t before);
int bb_uart_input(struct machine *m, const uint8_t *input, size_t length);
int bb_uart_io(struct machine *m, const struct kvm_run *r, uint8_t *bytes);
int bb_uart_drained(struct machine *m);
void bb_halt(struct machine *m, enum bb_halt_reason reason);
