// Minimal hardware-reduced ACPI for full-system Linux, with VMGenID.
// The tables are boot inputs in the legacy BIOS window. The generation
// page lives outside guest RAM and all captured CPU and device state.
#include "machine.h"
#include "generation.h"
#include <errno.h>
#include <string.h>
#include <sys/random.h>

enum {
    RSDP = 0xe0000, XSDT = 0xe0100, FADT = 0xe0200,
    MADT = 0xe0400, DSDT = 0xe1000, NIC = 0xe2000, DISKS = 0xe3000, HEADER = 36,
    HVC = 0xe6000, PORT = 0xe7000, GENERATION_IRQ = 9
};
_Static_assert(MAX_CPUS < 255 && MADT + HEADER + 8 + 8 * MAX_CPUS + 22 <= DSDT &&
               sizeof aml + HEADER <= 4096 &&
               sizeof nic_aml + HEADER <= 4096, "ACPI table bounds");
_Static_assert(BB_GENID_GPA == 0xd0005000, "generation.asl must match the memory map");
_Static_assert(BB_BALLOON_BASE == 0xd0006000 && BB_BALLOON_IRQ == 12,
               "generation.asl must match the balloon device");
_Static_assert(BB_NET_BASE == 0xd0004000 && BB_NET_IRQ == 10, "nic.asl must match the NIC");
_Static_assert(BB_HVC_BASE == 0xd0007000 && BB_HVC_IRQ == 15 &&
               HVC == DISKS + 3*4096 && HEADER + sizeof hvc_aml <= 4096,
               "hvc.asl must match the console device");
_Static_assert(BB_VPORT_BASE == 0xd0008000 && BB_VPORT_IRQ == 14 &&
               PORT == HVC + 4096 && HEADER + sizeof port_aml <= 4096,
               "port.asl must match the serial port");
_Static_assert(BB_MMIO_BASE == 0xd0000000 && BB_IRQ_BASE == 5, "generation.asl must match the disk");
_Static_assert(BB_VIRT_DEVICES == 4 && sizeof drive1_aml + HEADER <= 4096 &&
               sizeof drive2_aml + HEADER <= 4096 && sizeof drive3_aml + HEADER <= 4096,
               "drive table bounds");

static void set32(uint8_t *p, uint32_t v) { memcpy(p, &v, sizeof v); }
static void set64(uint8_t *p, uint64_t v) { memcpy(p, &v, sizeof v); }
static uint8_t checksum(const uint8_t *p, size_t n) {
    uint8_t sum = 0;
    while (n--) sum -= *p++;
    return sum;
}

static void finish(uint8_t *table, const char *sig, uint8_t revision, size_t length, const char *id) {
    memcpy(table, sig, 4);
    set32(table + 4, length);
    table[8] = revision;
    memcpy(table + 10, "BBX   ", 6);
    memcpy(table + 16, id, 8);
    set32(table + 24, 1);
    memcpy(table + 28, "BBX ", 4);
    set32(table + 32, 1);
    table[9] = checksum(table, length);
}

uint64_t bb_acpi(struct machine *m) {
    uint8_t *ram = m->ram;
    memset(ram + RSDP, 0, HVC + 4096 - RSDP);
    uint8_t *rsdp = ram + RSDP, *xsdt = ram + XSDT, *fadt = ram + FADT;
    memcpy(rsdp, "RSD PTR ", 8);
    memcpy(rsdp + 9, "BBX   ", 6);
    rsdp[15] = 2;
    rsdp[8] = checksum(rsdp, 20);
    set32(rsdp + 20, 36);
    set64(rsdp + 24, XSDT);
    rsdp[32] = checksum(rsdp, 36);
    set64(xsdt + HEADER, FADT);
    set64(xsdt + HEADER + 8, MADT);
    size_t entries = 2;
    for (unsigned i = 1; i < m->drive_count; i++) {
        static const uint8_t *body[] = {drive1_aml, drive2_aml, drive3_aml};
        static const size_t size[] = {sizeof drive1_aml, sizeof drive2_aml, sizeof drive3_aml};
        uint32_t address = DISKS + 4096 * (i-1);
        set64(xsdt + HEADER + 8*entries++, address);
        memcpy(ram + address + HEADER, body[i-1], size[i-1]);
        char id[] = "BBXDISK0";
        id[7] += i;
        finish(ram + address, "SSDT", 2, HEADER + size[i-1], id);
    }
    if (m->side) {
        set64(xsdt + HEADER + 8*entries++, NIC);
        memcpy(ram + NIC + HEADER, nic_aml, sizeof nic_aml);
        finish(ram + NIC, "SSDT", 2, HEADER + sizeof nic_aml, "BBXNET  ");
    }
    if (m->hvc) {
        set64(xsdt + HEADER + 8*entries++, HVC);
        memcpy(ram + HVC + HEADER, hvc_aml, sizeof hvc_aml);
        finish(ram + HVC, "SSDT", 2, HEADER + sizeof hvc_aml, "BBXCON  ");
    }
    if (m->port.mode) {
        set64(xsdt + HEADER + 8*entries++, PORT);
        memcpy(ram + PORT + HEADER, port_aml, sizeof port_aml);
        finish(ram + PORT, "SSDT", 2, HEADER + sizeof port_aml, "BBXPORT ");
    }
    finish(xsdt, "XSDT", 1, HEADER + 8*entries, "BLOODBOX");

    set32(fadt + 40, DSDT);
    set32(fadt + 112, 1u << 20);  // HW_REDUCED_ACPI, no legacy PM registers
    set64(fadt + 140, DSDT);
    // Generic Address Structures for ACPI 5+ Sleep Control and Sleep Status.
    // System I/O, eight bits at offset zero, byte accesses.
    _Static_assert(BB_SLEEP_S5 == 5, "generation.asl must match the S5 value");
    memcpy(fadt + 244, (uint8_t[]){1, 8, 0, 1}, 4);
    set64(fadt + 248, BB_SLEEP_CONTROL);
    memcpy(fadt + 256, (uint8_t[]){1, 8, 0, 1}, 4);
    set64(fadt + 260, BB_SLEEP_STATUS);
    finish(fadt, "FACP", 6, 276, "BLOODBOX");

    uint8_t *madt = ram + MADT, *p = madt + HEADER + 8;
    set32(madt + HEADER, 0xfee00000);
    set32(madt + HEADER + 4, 1);  // dual 8259 PIC present
    for (unsigned id = 0; id < m->count; id++, p += 8)
        memcpy(p, (uint8_t[]){0, 8, id, id, 1, 0, 0, 0}, 8);
    memcpy(p, (uint8_t[]){1, 12, BB_IOAPIC(m), 0, 0, 0, 0xc0, 0xfe, 0, 0, 0, 0}, 12);
    p += 12;
    // The timer is wired to IOAPIC pin 2. Other ISA GSIs are identity-mapped.
    memcpy(p, (uint8_t[]){2, 10, 0, 0, 2, 0, 0, 0, 0, 0}, 10);
    p += 10;
    finish(madt, "APIC", 5, p - madt, "BLOODBOX");

    memcpy(ram + DSDT + HEADER, aml, sizeof aml);
    finish(ram + DSDT, "DSDT", 2, HEADER + sizeof aml, "BLOODBOX");
    return RSDP;
}

// The system guest has no agent mailbox. Its first page is instead a
// read-only generation ID, never passed to a guest DMA backend. Generate
// a new value with all vCPUs stopped and signal only after IRQ chip restore.
int bb_new_generation(struct machine *m, int notify) {
    ssize_t n;
    do { n = getrandom(m->box, 16, 0); } while (n < 0 && errno == EINTR);
    if (n != 16) return -1;
    return notify ? bb_pulse(m->vm, GENERATION_IRQ) : 0;
}
