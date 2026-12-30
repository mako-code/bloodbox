#!/usr/bin/env bash
# Offline whole-system fixtures. Their local serial shell is guest root.
# Trusted distribution inputs only, no host mounts or package scripts.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
mkdir -p build/systems .tools/systems/apt/archives
stage=$(mktemp -d build/systems/.pack-XXXXXXXX)
trap 'rm -rf -- "$stage"' EXIT
disk=$stage/image.ext4
case ${1:-} in
    alpine)
        size=128
        echo 'b1382140c8e6c1b83d2aa7a1e2f1ea96d049110e9e75f79ea64af63ec0fa5a53  .tools/alpine.tar.gz' | sha256sum -c
        tree=$stage/rootfs
        mkdir "$tree"
        tar --no-same-owner --same-permissions -C "$tree" -xzf .tools/alpine.tar.gz
        cat >"$tree/etc/inittab" <<'TABLE'
::sysinit:/bin/sh /etc/bb-boot
::respawn:/bin/busybox cttyhack /bin/sh /etc/bb-console
::shutdown:/bin/sync
::shutdown:/bin/umount -a -r
TABLE
        cat >"$tree/etc/bb-boot" <<'BOOT'
mount -t devtmpfs dev /dev 2>/dev/null || :
mount -t proc proc /proc
mount -t sysfs sys /sys
driver=/usr/lib/modules/$(uname -r)/vmgenid.ko
if [ -f "$driver" ]; then insmod "$driver"; fi
mount -t tmpfs -o nosuid,nodev tmpfs /run
mkdir -p /dev/pts /dev/shm
mount -t devpts devpts /dev/pts
mount -t tmpfs -o nosuid,nodev tmpfs /dev/shm
ip link set lo up
hostname bloodbox
case " $(cat /proc/cmdline) " in
    *" bloodbox.agent=1 "*)
        mount -t cgroup2 -o nosuid,nodev,noexec cgroup2 /sys/fs/cgroup || exit 1
        /usr/libexec/bloodbox-agent </dev/null >/run/bloodbox-agent.log 2>&1 &
        ;;
esac
BOOT
        ;;
    ubuntu)
        size=512
        sha=a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd
        image=$PWD/.tools/workloads/ubuntu-$sha
        if [[ ! -f $image/index.json ]]; then
            mkdir -p .tools/workloads
            skopeo --override-os linux --override-arch amd64 copy --retry-times 3 \
                "docker://docker.io/library/ubuntu@sha256:$sha" "oci:$stage/image:root"
            mv "$stage/image" "$image"
        fi
        umoci unpack --rootless --image "$image:root" "$stage/bundle"
        tree=$stage/bundle/rootfs
        install -d -m 0755 "$tree/var/tmp/bb-setup"
        install -m 0755 scripts/ubuntu-provision.sh "$tree/etc/bb-provision"
        while read -r hash path; do
            pkg=.tools/systems/apt/archives/${path##*/}
            if [[ ! -f "$pkg" ]]; then
                curl -fsSL --retry 2 "https://archive.ubuntu.com/ubuntu/$path" -o "$stage/pkg" ||
                    curl -fsSL --retry 2 "https://snapshot.ubuntu.com/ubuntu/20261229T000000Z/$path" -o "$stage/pkg"
                echo "$hash  $stage/pkg" | sha256sum -c --quiet
                mv "$stage/pkg" "$pkg"
            fi
            echo "$hash  $pkg" | sha256sum -c --quiet
            install -m 0644 "$pkg" "$tree/var/tmp/bb-setup/"
        done <scripts/ubuntu-system.lock
        units=$tree/etc/systemd/system
        mkdir -p "$units/multi-user.target.wants"
        chmod 0755 "$tree/etc/systemd" "$units" "$units/multi-user.target.wants"
        echo bloodbox >"$tree/etc/hostname"
        : >"$tree/etc/machine-id"
        cat >"$units/bloodbox-console.service" <<'UNIT'
[Unit]
Description=Bloodbox local serial console
After=basic.target
ConditionKernelCommandLine=!console=hvc0

[Service]
Type=simple
ExecStart=/bin/sh /etc/bb-console
StandardInput=tty-force
StandardOutput=tty
StandardError=tty
TTYPath=/dev/ttyS0
TTYReset=yes
# Interactive shells ignore SIGTERM. Give them the same hangup they get
# when a real terminal disappears, then let systemd finish unmounting.
KillSignal=SIGHUP
TimeoutStopSec=5s
Restart=always
UNIT
        sed 's/!console=hvc0/console=hvc0/;s|/dev/ttyS0|/dev/hvc0|' \
            "$units/bloodbox-console.service" >"$units/bloodbox-hvc.service"
        chmod 0644 "$units/bloodbox-hvc.service"
        for unit in bloodbox-console bloodbox-hvc; do
            ln -s "../$unit.service" "$units/multi-user.target.wants/"
        done
        install -m 0644 scripts/bloodbox-agent.service "$units/"
        ln -s ../bloodbox-agent.service "$units/multi-user.target.wants/"
        for tty in ttyS0 hvc0; do
            ln -sf /dev/null "$units/serial-getty@$tty.service"
        done
        ln -sf /usr/lib/systemd/system/multi-user.target "$units/default.target"
        # Load the signed driver from the matching Ubuntu kernel package.
        # The compact kernel has the same driver built in.
        mkdir -p "$units/sysinit.target.wants"
        cat >"$units/bloodbox-generation.service" <<'UNIT'
[Unit]
Description=Load the VM generation ID driver
DefaultDependencies=no
Before=sysinit.target systemd-random-seed.service
ConditionPathExists=/usr/lib/modules/%v/vmgenid.ko

[Service]
Type=oneshot
ExecStart=/sbin/insmod /usr/lib/modules/%v/vmgenid.ko
RemainAfterExit=yes
UNIT
        chmod 0644 "$units/bloodbox-console.service" "$units/bloodbox-generation.service"
        ln -s ../bloodbox-generation.service "$units/sysinit.target.wants/"
        ;;
    *) echo "usage: $0 alpine|ubuntu" >&2; exit 2 ;;
esac
# A dedicated locked account lets local NSS and D-Bus resolve the service
# without borrowing the identity of the OS administrator or a login user.
if grep -Eq '^bb-agent:|^[^:]*:[^:]*:55000:' "$tree/etc/passwd" "$tree/etc/group"; then
    echo "guest account or group 55000 already in use" >&2
    exit 1
fi
printf '%s\n' 'bb-agent:!:55000:55000:Bloodbox service:/workspace:/bin/false' >>"$tree/etc/passwd"
printf '%s\n' 'bb-agent:!:55000:' >>"$tree/etc/group"
install -D -m 0755 build/bloodbox-agent "$tree/usr/libexec/bloodbox-agent"
chmod 0755 "$tree/usr/libexec"
release=$(<build/kernels/ubuntu/release)
[[ $release =~ ^[0-9a-z.-]+$ ]]
install -D -m 0644 build/kernels/ubuntu/vmgenid.ko "$tree/usr/lib/modules/$release/vmgenid.ko"
cat >"$tree/etc/bb-console" <<'CONSOLE'
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root TERM=vt100 PS1='bb# '
cd /root
printf 'BLOODBOX-CONSOLE\n'
exec /bin/sh -i
CONSOLE
chmod 0755 "$tree"
# Only these locally provisioned fixtures are populated on the host. The
# VMM does not mount, parse, or extract an imported or guest-modified disk.
fakeroot -- bash -euc '
    chown -hR 0:0 "$1"
    mke2fs -q -t ext4 -F -b 4096 -E lazy_itable_init=1,lazy_journal_init=1 \
        -L bloodbox -d "$1" "$2" "$(($3 * 256))"
' _ "$tree" "$disk" "$size"
if [[ $1 == ubuntu ]]; then
    python3 -I scripts/provision.py "$disk"
fi
mv "$disk" "build/systems/$1.ext4"
