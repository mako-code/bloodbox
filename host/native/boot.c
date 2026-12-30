// Direct x86-64 Linux ELF boot. See Documentation/arch/x86/boot.rst.
#define _GNU_SOURCE
#include "machine.h"
#include <asm/bootparam.h>
#include <elf.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

static int load_kernel(struct machine *m, int fd, uint64_t *entry, size_t top) {
    Elf64_Ehdr h;
    if (pread(fd, &h, sizeof h, 0) != sizeof h ||
        memcmp(h.e_ident, ELFMAG, SELFMAG) || h.e_ident[EI_CLASS] != ELFCLASS64 ||
        h.e_machine != EM_X86_64 || h.e_phentsize != sizeof(Elf64_Phdr) ||
        h.e_phnum > 64 || h.e_phoff > MIB) return -1;
    int found = 0;
    for (unsigned i = 0; i < h.e_phnum; i++) {
        Elf64_Phdr p;
        if (pread(fd, &p, sizeof p, h.e_phoff + i * sizeof p) != sizeof p) return -1;
        if (p.p_type != PT_LOAD) continue;
        if (p.p_paddr < MIB || p.p_paddr >= top || p.p_memsz > top - p.p_paddr ||
            p.p_filesz > p.p_memsz || pread(fd, m->ram + p.p_paddr,
            p.p_filesz, p.p_offset) != (ssize_t)p.p_filesz) return -1;
        if (h.e_entry >= p.p_paddr && h.e_entry < p.p_paddr + p.p_filesz)
            found = 1;
    }
    *entry = h.e_entry;
    return found ? 0 : -1;
}

// Linux boot protocol 2.12+, 64-bit entry. Only the protected-mode
// payload goes in guest memory. Firmware and real-mode setup are skipped.
static int load_bzimage(struct machine *m, int fd, uint64_t *entry, size_t top,
                        struct setup_header *hdr) {
    if (pread(fd, hdr, sizeof *hdr, offsetof(struct boot_params, hdr)) != sizeof *hdr ||
        hdr->boot_flag != 0xaa55 || hdr->header != 0x53726448 || hdr->version < 0x20c ||
        !(hdr->xloadflags & XLF_KERNEL_64) || !(hdr->loadflags & LOADED_HIGH) ||
        hdr->setup_sects > 64 || hdr->hardware_subarch || hdr->setup_data) return -1;
    size_t off = ((hdr->setup_sects ? hdr->setup_sects : 4) + 1) * 512;
    size_t start = hdr->pref_address;
    size_t payload = (size_t)hdr->syssize * 16;
    if (start < MIB || start >= top || hdr->init_size > top - start ||
        payload <= 0x200 || payload > hdr->init_size ||
        off + payload > m->files.kernel.size || hdr->cmdline_size < 1024 ||
        pread(fd, m->ram + start, payload, off) != (ssize_t)payload) return -1;
    hdr->code32_start = start;
    *entry = start + 0x200;
    return 0;
}

static int device_args(struct machine *m, char *args, size_t capacity) {
    size_t n = strlen(args);
    for (unsigned i = 0; i < BB_VIRT_DEVICES; i++) {
        if ((i == 1 && !m->project) || (i == 2 && !m->drive_count)) continue;
        int len = snprintf(args + n, capacity - n, " virtio_mmio.device=4K@0x%llx:%u",
                           BB_MMIO_BASE + 4096 * i, bb_irq(i));
        if (len <= 0 || (size_t)len >= capacity - n) return -1;
        n += len;
    }
    int len = snprintf(args + n, capacity - n, " virtio_mmio.device=4K@0x%llx:%u",
                       BB_BALLOON_BASE, BB_BALLOON_IRQ);
    return len <= 0 || (size_t)len >= capacity - n ? -1 : 0;
}

int bb_boot(struct machine *m, const char *cmdline) {
    struct stat st;
    // Keep early boot artifacts inside the initial 1 GiB identity map.
    size_t low = m->size < 1024u * MIB ? m->size : 1024u * MIB;
    uint32_t top = low;
    if (bb_initrd(m)) {
        int init = bb_open_file(bb_initrd(m));
        if (init < 0) return -1;
        if (fstat(init, &st) || !S_ISREG(st.st_mode) || st.st_size <= 0 ||
            st.st_size > (m->system ? 256 : 8) * MIB || (uint64_t)st.st_size > low / 2) {
            close(init);
            return -1;
        }
        m->files.initrd = bb_id(&st);
        top = (low - st.st_size) & ~4095u;
        ssize_t n = read(init, m->ram + top, st.st_size);
        close(init);
        if (n != st.st_size) return -1;
    }
    int kernel = bb_open_file(bb_kernel(m));
    if (kernel < 0) return -1;
    if (fstat(kernel, &st) || !S_ISREG(st.st_mode)) { close(kernel); return -1; }
    m->files.kernel = bb_id(&st);
    uint64_t entry;
    struct boot_params *p = (void *)(m->ram + 0x7000);
    int rc = *m->bzimage ? load_bzimage(m, kernel, &entry, top, &p->hdr) :
                         load_kernel(m, kernel, &entry, top);
    close(kernel);
    if (rc) return -1;

    if (!*m->bzimage) p->hdr = (struct setup_header){
        .boot_flag = 0xaa55, .header = 0x53726448, .version = 0x20c,
        .loadflags = 1, .cmdline_size = 2048, .kernel_alignment = 2 * MIB
    };
    p->hdr.type_of_loader = 0xff;
    p->hdr.ramdisk_image = m->files.initrd.size ? top : 0;
    p->hdr.ramdisk_size = m->files.initrd.size;
    p->hdr.cmd_line_ptr = 0x20000;
    size_t capacity = p->hdr.cmdline_size < 2048 ? p->hdr.cmdline_size : 2048;
    char *args = (char *)m->ram + p->hdr.cmd_line_ptr;
    const char hint[] = " bloodbox.read_ahead=1";
    const char *wide = !m->compat && BB_WIDE(m) ? " bloodbox.wide=1" : "";
    char volume[80] = {0};
    if (!m->system && m->compat && m->drive_count) strcpy(volume, " bb_volume=1");
    else if (!m->system && m->files.volume.size)
        snprintf(volume, sizeof volume, " bloodbox.volume=%llu bb_volume=1",
                 (unsigned long long)m->files.volume.size);
    if (strlen(cmdline) + sizeof hint + strlen(volume) + strlen(wide) > capacity) return -1;
    strcpy(args, cmdline);
    if (m->prefetch && !m->compat) strcat(args, hint);
    strcat(args, volume);
    strcat(args, wide);
    if (!m->system && m->compat && device_args(m, args, capacity)) return -1;
    if (!m->system && m->side) {
        size_t n = strlen(args);
        int len = snprintf(args + n, capacity - n, " virtio_mmio.device=4K@0x%llx:%u",
                           BB_NET_BASE, BB_NET_IRQ);
        if (len <= 0 || (size_t)len >= capacity - n) return -1;
    }
    p->e820_table[0] = (struct boot_e820_entry){0, 0x9f000, 1};
    p->e820_table[1] = (struct boot_e820_entry){MIB, (m->size < LOW_RAM ? m->size : LOW_RAM) - MIB, 1};
    p->e820_entries = 2;
    if (!m->compat)
        p->e820_table[p->e820_entries++] = (struct boot_e820_entry){BB_BOX, BB_MAIL_SIZE, 2};
    if (m->system) {
        p->e820_table[p->e820_entries++] = (struct boot_e820_entry){BB_GENID_GPA, 4096, 2};
        p->acpi_rsdp_addr = bb_acpi(m);
    }
    if (m->size > LOW_RAM)
        p->e820_table[p->e820_entries++] = (struct boot_e820_entry){BB_HIGH_RAM, m->size - LOW_RAM, 1};
    if (!m->compat)
        p->e820_table[p->e820_entries++] = (struct boot_e820_entry){BB_DISK(BB_WIDE(m)), m->files.image.size, 2};
    if (!m->compat && m->project) {
        p->e820_table[p->e820_entries++] = (struct boot_e820_entry){BB_PROJECT(BB_WIDE(m)), m->files.project.size, 2};
    }
    if (!m->compat && m->drive_count)
        p->e820_table[p->e820_entries++] = (struct boot_e820_entry){BB_VOLUME(BB_WIDE(m)), m->files.volume.size, 2};
    // Expose an I/O APIC for the single-vCPU Virtio profiles too. The full
    // system already has ACPI. Compact, unlinked guests have no Virtio IRQs.
    if (m->count > 1 || (!m->system && (m->compat || m->side))) bb_mp_table(m);

    // Identity-map the first GiB with 2 MiB pages for startup_64.
    uint64_t *pt = (void *)(m->ram + 0x1000);
    pt[0] = 0x2003;
    pt[512] = 0x3003;
    for (int i = 0; i < 512; i++) pt[1024 + i] = (i << 21) | 0x83;
    uint64_t *gdt = (void *)(m->ram + 0x5000);
    gdt[2] = 0x00af9b000000ffff;
    gdt[3] = 0x00cf93000000ffff;
    // With no firmware, set the default MTRR type explicitly. Otherwise
    // Linux may map the reserved root image as uncached device memory.
    struct { uint32_t count, pad; struct kvm_msr_entry entry; } mtrr = {
        .count = 1, .entry = {.index = 0x2ff, .data = 0x806}
    };
    int bsp = m->cpu[0].fd;
    for (unsigned id = 0; id < m->count; id++)
        if (ioctl(m->cpu[id].fd, KVM_SET_MSRS, &mtrr) != 1) return -1;
    struct kvm_sregs s;
    if (ioctl(bsp, KVM_GET_SREGS, &s)) return -1;
    s.gdt.base = 0x5000;
    s.gdt.limit = 31;
    s.cs = (struct kvm_segment){.limit = ~0u, .selector = 16, .type = 11,
        .present = 1, .s = 1, .l = 1, .g = 1};
    s.ds = s.es = s.ss = s.fs = s.gs = (struct kvm_segment){
        .limit = ~0u, .selector = 24, .type = 3, .present = 1, .s = 1, .db = 1, .g = 1};
    s.cr0 = 0x80000031;
    s.cr3 = 0x1000;
    s.cr4 = 0x20;
    s.efer = 0x500;
    struct kvm_regs regs = {.rip = entry, .rflags = 2, .rsi = 0x7000, .rsp = 0x9f000};
    if (ioctl(bsp, KVM_SET_SREGS, &s)) return -1;
    return ioctl(bsp, KVM_SET_REGS, &regs);
}
