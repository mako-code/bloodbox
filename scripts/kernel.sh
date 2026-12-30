#!/usr/bin/env bash
# Build the minimal guest. The standard image is tuned for a single vCPU.
set -euo pipefail
cd "$(dirname "$0")/.."
root=$PWD
version=6.18.71
case ${1:-} in
    '') source_dir=linux-$version; target=vmlinux ;;
    --smp) source_dir=linux-$version-smp; target=vmlinux-smp ;;
    --link) source_dir=linux-$version-link; target=vmlinux-link ;;
    --system) source_dir=linux-$version-system; target=vmlinux-system ;;
    --storage) source_dir=linux-$version-storage; target=vmlinux-storage ;;
    --direct) source_dir=linux-$version-direct; target=vmlinux-direct ;;
    --direct-smp) source_dir=linux-$version-direct-smp; target=vmlinux-direct-smp ;;
    --containers) source_dir=linux-$version-containers; target=vmlinux-containers ;;
    --pci-benchmark) source_dir=linux-$version-pci; target=vmlinux-pci ;;
    *) exit 2 ;;
esac
mkdir -p .tools build
cd .tools
if [[ ! -d $source_dir ]]; then
    archive=linux-$version.tar.xz
    work=$(mktemp -d kernel-XXXXXXXX)
    trap 'rm -rf -- "$root/.tools/$work"' EXIT
    if [[ ! -s $archive ]]; then
        curl -fLSs --retry 3 "https://cdn.kernel.org/pub/linux/kernel/v6.x/$archive" -o "$work/$archive"
        mv "$work/$archive" "$archive"
    fi
    echo "d11c81147c62c5e79497a5b21c53e157cc76ffca768b677f52d8433664896536  $archive" | sha256sum -c
    tar -xf "$archive" -C "$work"
    mv "$work/linux-$version" "$source_dir"
fi
cd "$source_dir"
export KBUILD_BUILD_USER=bloodbox KBUILD_BUILD_HOST=local KBUILD_BUILD_VERSION=1
export ARCH=x86_64 KBUILD_BUILD_TIMESTAMP='2026-12-01 00:00:00 UTC'
# Keep the compiler's fast hot paths while reducing alignment padding and
# loop expansion. Retain the kernel's own mitigations and stack protection.
export KCFLAGS='-fno-align-functions -fno-align-jumps -fno-align-labels -fno-align-loops -fno-unroll-loops -fno-reorder-blocks-and-partition'
cp "$root/guest/device.c" drivers/block/bloodbox.c
cp "$root/guest/direct.h" drivers/block/bloodbox_direct.h
cp "$root/host/native/layout.h" drivers/block/bloodbox_layout.h
grep -q 'bloodbox.o' drivers/block/Makefile ||
    echo 'obj-y += bloodbox.o' >> drivers/block/Makefile
cp "$root/guest/cpuid.c" arch/x86/kernel/bloodbox_cpuid.c
grep -q 'bloodbox_cpuid.o' arch/x86/kernel/Makefile ||
    echo 'obj-y += bloodbox_cpuid.o' >> arch/x86/kernel/Makefile
grep -q 'bloodbox_cpuid' arch/x86/kernel/traps.c ||
    sed -i -e '/^DEFINE_IDTENTRY_ERRORCODE(exc_general_protection)/i bool bloodbox_cpuid(struct pt_regs *regs, long error_code);\n' \
        -e 's/^\t\tif (fixup_iopl_exception(regs))$/\t\tif (bloodbox_cpuid(regs, error_code))\n\t\t\tgoto exit;\n\n&/' arch/x86/kernel/traps.c
[[ $(grep -c 'bloodbox_cpuid(' arch/x86/kernel/traps.c) == 2 ]]
# On UP x86, GCC 15 uses the wrong GS canary for Zstd functions with
# target("bmi2"). Use the generic decompressor and keep stack protection.
grep -q 'DYNAMIC_BMI2=0' lib/zstd/Makefile ||
    printf '\nccflags-y += -DDYNAMIC_BMI2=0\n' >> lib/zstd/Makefile
make tinyconfig
features=(
    64BIT HYPERVISOR_GUEST PARAVIRT KVM_GUEST HIGH_RES_TIMERS NO_HZ_IDLE PVH
    DEVTMPFS BLK_DEV_INITRD BINFMT_ELF BINFMT_SCRIPT
    BLOCK MISC_FILESYSTEMS SQUASHFS SQUASHFS_ZLIB
    SQUASHFS_ZSTD SQUASHFS_LZ4 SQUASHFS_FILE_DIRECT SQUASHFS_4K_DEVBLK_SIZE
    OVERLAY_FS SHMEM TMPFS TMPFS_XATTR
    PROC_FS SYSFS SYSCTL FUTEX POSIX_TIMERS EPOLL EVENTFD SIGNALFD TIMERFD
    FILE_LOCKING ADVISE_SYSCALLS MULTIUSER PRINTK TTY SERIAL_8250 SERIAL_8250_CONSOLE
    UNIX98_PTYS INOTIFY_USER AIO MEMFD_CREATE SYSVIPC POSIX_MQUEUE
    NAMESPACES PID_NS CGROUPS
    NET UNIX INET NET_NS NETDEVICES NET_CORE VIRTIO_MENU VIRTIO_MMIO
    VIRTIO_MMIO_CMDLINE_DEVICES VIRTIO_BLK VSOCKETS VIRTIO_VSOCKETS VIRTIO_CONSOLE
    X86_MCE MTRR X86_PAT RANDOMIZE_BASE RELOCATABLE SECCOMP SECCOMP_FILTER
    CPU_MITIGATIONS STACKPROTECTOR STACKPROTECTOR_STRONG FORTIFY_SOURCE
    HARDENED_USERCOPY LIST_HARDENED SECURITY_DMESG_RESTRICT RANDOMIZE_KSTACK_OFFSET
    STRICT_KERNEL_RWX STRICT_MODULE_RWX KERNEL_GZIP RANDOMIZE_KSTACK_OFFSET_DEFAULT
    VMAP_STACK COMPACTION VM_EVENT_COUNTERS
)
for opt in "${features[@]}"; do scripts/config --enable "$opt"; done
scripts/config --disable DEVMEM --disable X86_IOPL_IOPERM --disable SMP --disable PCI --disable MODULES \
    --disable CC_OPTIMIZE_FOR_SIZE --enable CC_OPTIMIZE_FOR_PERFORMANCE \
    --disable SLUB_TINY --disable SLUB_DEBUG --enable SLAB_FREELIST_RANDOM --enable SLAB_FREELIST_HARDENED \
    --disable HZ_250 --enable HZ_100 \
    --disable IPV6_SIT --disable IO_URING --disable COREDUMP --disable KERNEL_XZ --disable SYSTEM_TRUSTED_KEYRING --disable DEBUG_INFO \
    --disable USB_SUPPORT --disable WLAN --disable WIRELESS --disable INPUT \
    --disable NET_VENDOR_INTEL --disable ETHERNET --disable VT --disable ACPI \
    --disable RD_LZ4 --disable RD_GZIP --disable RD_BZIP2 --disable RD_LZMA \
    --disable RD_LZO --disable RD_XZ --disable RD_ZSTD --disable USER_NS \
    --disable LEGACY_PTYS --disable LEGACY_TIOCSTI --disable SWAP --disable HPET_TIMER \
    --set-val LOG_BUF_SHIFT 14 --set-val DEFAULT_MMAP_MIN_ADDR 65536 \
    --disable MQ_IOSCHED_KYBER --disable MQ_IOSCHED_DEADLINE \
    --set-val PHYSICAL_START 0x200000 --set-val PHYSICAL_ALIGN 0x200000
if [[ $target == vmlinux-pci ]]; then
    # Cloud Hypervisor presents its block and socket devices on PCI.
    scripts/config --enable PCI --enable PCI_MSI --enable PCI_MMCONFIG \
        --enable ACPI --enable VIRTIO_PCI --enable VIRTIO_PCI_LEGACY
fi
if [[ $target == vmlinux-system ]]; then
    # Full-system boots have their own init and no tool agent. Notify
    # Linux about clones via ACPI GED and a read-only VM Generation ID.
    # ACPICA registers its default PCI configuration handler even on a
    # hardware-reduced machine. There is no guest PCI bus (pci=off).
    scripts/config --enable PCI --enable ACPI --enable VIRT_DRIVERS --enable VMGENID \
        --enable VIRTIO_BALLOON
fi
if [[ $target == vmlinux-direct* ]]; then
    # A separate build keeps the device page maps out of ordinary guests.
    scripts/config --enable MEMORY_HOTPLUG --enable MEMORY_HOTREMOVE --enable MIGRATION \
        --enable ZONE_DEVICE --enable DAX --enable FS_DAX --enable EROFS_FS \
        --disable EROFS_FS_ZIP --disable EROFS_FS_BACKED_BY_FILE
fi
if [[ $target == vmlinux-link || $target == vmlinux-system || $target == vmlinux-direct-smp ]]; then
    scripts/config --enable VIRTIO_NET
fi
if [[ $target == vmlinux-link || $target == vmlinux-system || $target == vmlinux-smp || $target == vmlinux-containers || $target == vmlinux-storage || $target == vmlinux-direct-smp ]]; then
    scripts/config --enable SMP --enable X86_MPPARSE --set-val NR_CPUS 32 \
        --disable HOTPLUG_CPU --enable SCHED_MC
fi
if [[ $target == vmlinux-link || $target == vmlinux-system || $target == vmlinux-storage || $target == vmlinux-containers || $target == vmlinux-direct-smp ]]; then
    scripts/config --enable EXT4_FS --enable EXT4_FS_POSIX_ACL --enable FHANDLE
fi
if [[ $target == vmlinux-containers ]]; then
    # Only the opt-in guest engine gets extra namespaces and controllers.
    extra=(
        CGROUP_SCHED FAIR_GROUP_SCHED CFS_BANDWIDTH CGROUP_PIDS
        CGROUP_CPUACCT CGROUP_FREEZER CGROUP_DEVICE MEMCG CPUSETS BLK_CGROUP
        BPF_SYSCALL CGROUP_BPF NET_CLS_CGROUP
        NAMESPACES UTS_NS IPC_NS PID_NS NET_NS TIME_NS USER_NS
        KEYS TMPFS_POSIX_ACL POSIX_MQUEUE FHANDLE FILE_LOCKING
        OVERLAY_FS_REDIRECT_DIR OVERLAY_FS_INDEX
        KALLSYMS IKCONFIG IKCONFIG_PROC
    )
    for opt in "${extra[@]}"; do scripts/config --enable "$opt"; done
    scripts/config --disable BPF_JIT
    scripts/config --enable BPF_UNPRIV_DEFAULT_OFF
fi
make olddefconfig
if [[ $target == vmlinux-direct* ]]; then
    for opt in ZONE_DEVICE FS_DAX EROFS_FS; do grep -qx "CONFIG_${opt}=y" .config; done
    if [[ $target == vmlinux-direct-smp ]]; then
        for opt in SMP VIRTIO_NET EXT4_FS; do grep -qx "CONFIG_${opt}=y" .config; done
    fi
fi
if [[ $target == vmlinux-link ]]; then grep -qx "CONFIG_VIRTIO_NET=y" .config; fi
if [[ $target == vmlinux-system ]]; then
    for opt in PCI ACPI VMGENID VIRTIO_NET SERIAL_8250_PNP VIRTIO_BALLOON PAGE_REPORTING; do
        grep -qx "CONFIG_${opt}=y" .config
    done
fi
for opt in CPU_MITIGATIONS VMAP_STACK VM_EVENT_COUNTERS COMPACTION CGROUPS STACKPROTECTOR_STRONG \
           FORTIFY_SOURCE HARDENED_USERCOPY SLAB_FREELIST_HARDENED SLAB_FREELIST_RANDOM; do
    grep -qx "CONFIG_${opt}=y" .config || { echo "missing Linux option $opt" >&2; exit 1; }
done
make -j"${JOBS:-12}" vmlinux
objcopy --strip-all vmlinux "$root/build/$target.tmp"
mv "$root/build/$target.tmp" "$root/build/$target"
