// One read per KVM object, only on explicit request. Statistics descriptors
// pin the corresponding VM, so never cache one across a stop or a restore.
#include "machine.h"
#include <errno.h>
#include <string.h>
#include <unistd.h>

#ifdef KVM_GET_STATS_FD
static int counters(int object, uint64_t *totals, const char *const *names, size_t count) {
    int fd = ioctl(object, KVM_GET_STATS_FD, 0);
    if (fd < 0) return 0;
    unsigned char data[16384];
    ssize_t n;
    do { n = read(fd, data, sizeof data); } while (n < 0 && errno == EINTR);
    close(fd);
    struct kvm_stats_header header;
    if (n < (ssize_t)sizeof header) return 0;
    memcpy(&header, data, sizeof header);
    size_t size = (size_t)n, stride = sizeof(struct kvm_stats_desc) + header.name_size;
    if (header.flags || !header.name_size || header.desc_offset > size ||
        header.num_desc > (size - header.desc_offset) / stride || header.data_offset > size)
        return 0;
    unsigned found = 0;
    for (unsigned i = 0; i < header.num_desc; i++) {
        struct kvm_stats_desc entry;
        const unsigned char *p = data + header.desc_offset + i * stride;
        memcpy(&entry, p, sizeof entry);
        const char *name = (const char *)p + sizeof entry;
        size_t at = (size_t)header.data_offset + entry.offset;
        if (entry.size != 1 || entry.exponent || at > size - sizeof(uint64_t) ||
            (entry.flags & KVM_STATS_UNIT_MASK) != KVM_STATS_UNIT_NONE ||
            (entry.flags & KVM_STATS_TYPE_MASK) > KVM_STATS_TYPE_INSTANT ||
            !memchr(name, 0, header.name_size)) continue;
        for (size_t j = 0; j < count; j++) {
            if (strcmp(name, names[j])) continue;
            if (found & (1u << j)) return 0;
            uint64_t value;
            memcpy(&value, data + at, sizeof value);
            if (UINT64_MAX - totals[j] < value) return 0;
            totals[j] += value;
            found |= 1u << j;
            break;
        }
    }
    return found == (1u << count) - 1;
}
#endif

// Each group is optional as a whole. Never return partial sums or fabricate
// zeroes when a host lacks a statistic or the binary statistics API.
int bb_counters(const struct machine *m, struct bb_metrics *out) {
#ifdef KVM_GET_STATS_FD
    static const char *const cpu[] = {
        "exits", "io_exits", "mmio_exits", "halt_exits", "irq_exits",
        "irq_injections", "pf_fixed", "tlb_flush", "hypercalls", "insn_emulation"
    };
    static const char *const mmu[] = {
        "pages_4k", "pages_2m", "pages_1g", "remote_tlb_flush"
    };
    _Static_assert(sizeof cpu / sizeof *cpu == sizeof out->cpu / sizeof *out->cpu, "vcpu fields");
    _Static_assert(sizeof mmu / sizeof *mmu == sizeof out->mmu / sizeof *out->mmu, "vm fields");
    int available = 1;
    for (unsigned id = 0; id < m->count; id++)
        if (!counters(m->cpu[id].fd, out->cpu, cpu, sizeof cpu / sizeof *cpu)) {
            available = 0;
            break;
        }
    if (counters(m->vm, out->mmu, mmu, sizeof mmu / sizeof *mmu)) available |= 2;
    return available;
#else
    (void)m; (void)out;
    return 0;
#endif
}
