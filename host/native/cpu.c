// x86 CPU topology. One socket, one thread per core, APIC IDs 0..n-1.
#include "machine.h"
#include <string.h>

int bb_cpuid(struct machine *m, unsigned id, int kvm) {
    struct {
        uint32_t nent, padding;
        struct kvm_cpuid_entry2 entries[256];
    } cpuid = {.nent = 256};
    if (ioctl(kvm, KVM_GET_SUPPORTED_CPUID, &cpuid)) return -1;
    unsigned width = 0;
    while ((1u << width) < m->count) width++;
    int topology = 0;
    for (unsigned i = 0; i < cpuid.nent; i++) {
        struct kvm_cpuid_entry2 *e = &cpuid.entries[i];
        if (e->function == 1) {
            e->ecx |= 1u << 31;
            e->ecx &= ~(1u << 5); // No nested VMX.
            e->ebx = (e->ebx & 0xffff) | (m->count << 16) | (id << 24);
            if (m->count > 1) e->edx |= 1u << 28;
            else e->edx &= ~(1u << 28);
        }
        if (e->function == 7 && !e->index && !(e->edx & (1u << 26)))
            e->edx &= ~(1u << 31); // SPEC_CTRL_SSBD requires SPEC_CTRL.
        if (e->function == 0x80000001) e->ecx &= ~(1u << 2); // No SVM.
        if (e->function == 0x40000001) e->eax &= 0x01000009; // kvmclock only
        if (e->function == 0x80000008) {
            // Validate every enabled slot against the guest physical width.
            // Virtio disks need no GPA aperture in a distribution guest.
            unsigned bits = e->eax & 255;
            uint64_t end = m->size > LOW_RAM ? BB_HIGH_RAM + m->size - LOW_RAM : m->size;
            if (!m->compat) {
                if (m->drive_count) end = BB_VOLUME(BB_WIDE(m)) + m->files.volume.size;
                else if (m->project) end = BB_PROJECT(BB_WIDE(m)) + m->files.project.size;
                else end = BB_DISK(BB_WIDE(m)) + m->files.image.size;
            }
            if (bits < 32 || (bits < 64 && end > (1ull << bits))) return -1;
            e->ecx = (e->ecx & ~0xf0ffu) | (width << 12) | (m->count - 1);
        }
        if (e->function == 0x8000001e) {
            e->eax = id;
            e->ebx = id;
            e->ecx = 0;
        }
        if ((e->function == 4 || e->function == 0x8000001d) && (e->eax & 31)) {
            int shared = ((e->eax >> 5) & 7) >= 3;
            e->eax = (e->eax & 0x3fff) | ((shared ? m->count - 1 : 0) << 14);
            if (e->function == 4) e->eax |= (m->count - 1) << 26;
        }
        if (e->function == 0xb || e->function == 0x1f) {
            if (e->function == 0xb && e->index <= 2) topology |= 1 << e->index;
            e->edx = id;
            e->eax = e->index == 1 ? width : 0;
            e->ebx = e->index == 0 ? 1 : e->index == 1 ? m->count : 0;
            e->ecx = (e->index < 2 ? (e->index + 1) << 8 : 0) | e->index;
        }
    }
    // KVM often supplies only subleaf 0 of CPUID.0BH.
    for (unsigned i = 1; topology && i <= 2; i++) {
        if (topology & (1 << i)) continue;
        if (cpuid.nent >= 256) return -1;
        cpuid.entries[cpuid.nent++] = (struct kvm_cpuid_entry2){
            .function = 0xb, .index = i, .flags = KVM_CPUID_FLAG_SIGNIFCANT_INDEX,
            .eax = i == 1 ? width : 0, .ebx = i == 1 ? m->count : 0,
            .ecx = i == 1 ? 0x201 : 2, .edx = id
        };
    }
    return ioctl(m->cpu[id].fd, KVM_SET_CPUID2, &cpuid);
}

static uint8_t checksum(const uint8_t *p, size_t n) {
    uint8_t sum = 0;
    while (n--) sum -= *p++;
    return sum;
}

// Intel MP specification 1.4. Linux searches the legacy firmware region
// even on direct ELF boot. The two tables occupy less than a single page.
void bb_mp_table(struct machine *m) {
    uint8_t *fp = m->ram + 0xf0000, *cfg = fp + 16, *p = cfg + 44;
    memcpy(fp, "_MP_", 4);
    memcpy(fp + 4, &(uint32_t){0xf0010}, 4);
    fp[8] = 1;
    fp[9] = 4;
    fp[10] = checksum(fp, 16);

    memcpy(cfg, "PCMP", 4);
    cfg[6] = 4;
    memcpy(cfg + 8, "BLOODBOXMICROVM     ", 20);
    memcpy(cfg + 36, &(uint32_t){0xfee00000}, 4);
    for (unsigned id = 0; id < m->count; id++, p += 20) {
        p[1] = id;
        p[2] = 0x14;
        p[3] = id ? 1 : 3;
        memcpy(p + 4, &(uint32_t){0x600}, 4);
        memcpy(p + 8, &(uint32_t){1 << 9}, 4);
    }
    p[0] = 1;
    memcpy(p + 2, "ISA   ", 6);
    p += 8;
    const uint8_t ioapic = BB_IOAPIC(m);
    memcpy(p, (uint8_t[]){2, ioapic, 0x11, 1, 0, 0, 0xc0, 0xfe}, 8);
    p += 8;
    for (uint8_t irq = 0; irq < 16; irq++) {
        if (irq == 2) continue;
        memcpy(p, (uint8_t[]){3, 0, 0, 0, 0, irq, ioapic, irq ? irq : 2}, 8);
        p += 8;
    }
    memcpy(p, (uint8_t[]){4, 3, 0, 0, 0, 0, 0xff, 0}, 8);
    memcpy(p + 8, (uint8_t[]){4, 1, 0, 0, 0, 0, 0xff, 1}, 8);
    p += 16;
    memcpy(cfg + 4, &(uint16_t){p - cfg}, 2);
    memcpy(cfg + 34, &(uint16_t){m->count + 2 + 15 + 2}, 2);
    cfg[7] = checksum(cfg, p - cfg);
}
