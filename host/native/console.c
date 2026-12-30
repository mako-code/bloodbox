// COM1 for whole-system guests. Transmit at host speed. Take at most one
// bounded batch per exit, with backpressure when nobody reads the console.
#define _GNU_SOURCE
#include "machine.h"
#include <linux/serial_reg.h>
#include <pthread.h>
#include <string.h>

static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;

static uint8_t interrupt(const struct bb_uart *u) {
    if (u->overrun && (u->ier & UART_IER_RLSI)) return UART_IIR_RLSI;
    if (u->count && (u->ier & UART_IER_RDI)) return UART_IIR_RDI;
    if (u->transmit == BB_TX_EMPTY && (u->ier & UART_IER_THRI)) return UART_IIR_THRI;
    return UART_IIR_NO_INT;
}

static int update(struct machine *m) {
    struct bb_uart *u = &m->uart;
    int high = interrupt(u) != UART_IIR_NO_INT && (u->mcr & UART_MCR_OUT2);
    // Edge-triggered ISA IRQ 4, once per transition. The controller's pending
    // IRR bit and this latch both participate in checkpoint and rollback.
    if (!high || u->asserted) { u->asserted = high; return 0; }
    u->asserted = 1;
    return bb_pulse(m->vm, 4);
}

// Called with every vCPU stopped. The returned count is the accepted prefix.
int bb_uart_input(struct machine *m, const uint8_t *input, size_t length) {
    struct bb_uart *u = &m->uart;
    // Let COM1 deassert its edge-triggered IRQ between bursts. Topping up
    // a nonempty FIFO on every short poll can keep DR high until the Linux
    // 8250 interrupt handler reaches its pass limit and misses the next edge.
    if (!m->hvc && (u->count || u->gap)) return 0;
    size_t n = BB_UART_IN - u->count;
    if (n > length) n = length;
    for (size_t i = 0; i < n; i++)
        u->rx[(u->first + u->count + i) % BB_UART_IN] = input[i];
    u->count += n;
    return !m->hvc && update(m) ? -1 : (int)n;
}

// Called with all vCPUs stopped after allowing the guest to leave the ISR.
int bb_uart_drained(struct machine *m) {
    if (m->uart.transmit != BB_TX_DRAINING) return 0;
    m->uart.transmit = BB_TX_EMPTY;
    return update(m);
}

static uint8_t read_port(struct machine *m, unsigned reg) {
    struct bb_uart *u = &m->uart;
    if ((u->lcr & UART_LCR_DLAB) && reg < 2) return u->divisor[reg];
    switch (reg) {
    case UART_RX: {
        if (!u->count) return 0;
        uint8_t data = u->rx[u->first];
        u->first = (u->first + 1) % BB_UART_IN;
        u->count--;
        return data;
    }
    case UART_IER: return u->ier;
    case UART_IIR: {
        uint8_t reason = interrupt(u);
        if (reason == UART_IIR_THRI) {
            // An infinitely fast transmitter traps the Linux 8250 driver
            // in a hard IRQ on large writes. After a burst, let it see
            // an empty IIR and drain the last FIFO on the next slice.
            if (++m->tx_irqs > 64) {
                m->tx_irqs = 0;
                u->transmit = BB_TX_DRAINING;
                reason = UART_IIR_NO_INT;
            } else u->transmit = BB_TX_ACKED;
        } else if (reason == UART_IIR_NO_INT) m->tx_irqs = 0;
        return reason | ((u->fcr & UART_FCR_ENABLE_FIFO) ? UART_IIR_FIFO_ENABLED : 0);
    }
    case UART_LCR: return u->lcr;
    case UART_MCR: return u->mcr;
    case UART_LSR: {
        uint8_t status = u->transmit == BB_TX_DRAINING ? 0 : UART_LSR_THRE | UART_LSR_TEMT;
        if (u->count) status |= UART_LSR_DR;
        if (u->overrun) status |= UART_LSR_OE;
        u->overrun = 0;
        return status;
    }
    case UART_MSR:
        if (u->mcr & UART_MCR_LOOP)
            return ((u->mcr & UART_MCR_RTS) ? UART_MSR_CTS : 0) |
                   ((u->mcr & UART_MCR_DTR) ? UART_MSR_DSR : 0) |
                   ((u->mcr & UART_MCR_OUT1) ? UART_MSR_RI : 0) |
                   ((u->mcr & UART_MCR_OUT2) ? UART_MSR_DCD : 0);
        return UART_MSR_CTS | UART_MSR_DSR | UART_MSR_DCD;
    default: return u->scratch;
    }
}

static int write_port(struct bb_uart *u, unsigned reg, uint8_t value) {
    if ((u->lcr & UART_LCR_DLAB) && reg < 2) {
        u->divisor[reg] = value;
        return 0;
    }
    switch (reg) {
    case UART_TX:
        if (u->mcr & UART_MCR_LOOP) {
            if (u->count == BB_UART_IN) u->overrun = 1;
            else u->rx[(u->first + u->count++) % BB_UART_IN] = value;
        } else {
            if (u->pending == BB_UART_OUT) return -1;
            u->tx[u->pending++] = value;
        }
        if (u->transmit != BB_TX_DRAINING) u->transmit = BB_TX_EMPTY;
        break;
    case UART_IER:
        if ((value & UART_IER_THRI) && !(u->ier & UART_IER_THRI)) u->transmit = BB_TX_EMPTY;
        u->ier = value & 15;
        break;
    case UART_FCR:
        if (value & UART_FCR_CLEAR_RCVR) u->first = u->count = u->overrun = 0;
        if (value & UART_FCR_CLEAR_XMIT) u->transmit = BB_TX_EMPTY;
        u->fcr = value & (UART_FCR_ENABLE_FIFO | UART_FCR_TRIGGER_MASK);
        break;
    case UART_LCR: u->lcr = value; break;
    case UART_MCR: u->mcr = value & 31; break;
    case UART_SCR: u->scratch = value; break;
    }
    return 0;
}

int bb_uart_io(struct machine *m, const struct kvm_run *r, uint8_t *bytes) {
    if (r->io.size != 1 || r->io.count > 4096) return -1;
    unsigned reg = r->io.port - 0x3f8;
    struct bb_uart *u = &m->uart;
    int rc = 0;
    pthread_mutex_lock(&lock);
    uint32_t before = u->pending;
    int draining = u->transmit == BB_TX_DRAINING;
    for (unsigned i = 0; i < r->io.count; i++) {
        if (r->io.direction == KVM_EXIT_IO_IN) bytes[i] = read_port(m, reg);
        else if (write_port(u, reg, bytes[i])) { rc = -1; break; }
    }
    if (update(m)) rc = -1;
    if (!rc) rc = bb_console_ready(m, before);
    if (!rc && !draining && u->transmit == BB_TX_DRAINING) rc = 1;
    // Let the driver observe an idle interrupt before accepting another burst.
    if (!rc && m->console_feed && !u->count && reg == UART_IIR &&
        r->io.direction == KVM_EXIT_IO_IN && r->io.count &&
        (bytes[r->io.count - 1] & UART_IIR_NO_INT)) rc = 1;
    pthread_mutex_unlock(&lock);
    return rc;
}

int bb_console_ready(const struct machine *m, uint32_t before) {
    const struct bb_uart *u = &m->uart;
    if (u->pending >= m->console_limit) return 1;
    int rc = 0;
    size_t n = m->console_marker_len;
    if (n && u->pending >= n && u->pending > before) {
        // Most 16550 writes are single-byte out instructions. A string
        // instruction can cross the marker and leave a suffix to deliver.
        if (u->pending == before + 1) {
            if (u->tx[before] == m->console_marker[n-1] &&
                !memcmp(u->tx + u->pending - n, m->console_marker, n)) rc = 1;
        } else {
            size_t start = before >= n ? before + 1 - n : 0;
            if (memmem(u->tx + start, u->pending - start, m->console_marker, n)) rc = 1;
        }
    }
    return rc;
}

void bb_halt(struct machine *m, enum bb_halt_reason reason) {
    pthread_mutex_lock(&lock);
    if (!m->uart.halted) m->uart.halted = reason;
    pthread_mutex_unlock(&lock);
}
