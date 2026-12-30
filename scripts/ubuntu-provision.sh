#!/bin/sh
# PID 1, inside the disposable Ubuntu installer VM only. All .debs are local.
set -eu
[ "$$" = 1 ] || exit 1
trap 'printf "BB-INSTALL-END\n"; exec /bin/sleep infinity' EXIT
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export DEBIAN_FRONTEND=noninteractive HOME=/root LC_ALL=C
mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t devtmpfs dev /dev 2>/dev/null || :
mkdir -p /dev/pts /dev/shm
mount -t devpts devpts /dev/pts
mount -t tmpfs -o nosuid,nodev tmpfs /dev/shm
mount -t tmpfs -o nosuid,nodev tmpfs /run
# The base image supplies policy-rc.d, preventing premature service starts.
[ -x /usr/sbin/policy-rc.d ]
mkdir /run/no-sources
: >/run/sources.list
apt-get -o Dpkg::Use-Pty=0 -o Dir::Etc::sourcelist=/run/sources.list \
    -o Dir::Etc::sourceparts=/run/no-sources -y --no-install-recommends install /var/tmp/bb-setup/*.deb
dpkg --configure -a
audit=$(dpkg --audit)
if [ -n "$audit" ]; then printf '%s\n' "$audit"; exit 1; fi
dpkg-query -W systemd systemd-sysv udev dbus kmod
rm -rf /var/tmp/bb-setup
rm -f /var/lib/dbus/machine-id /var/lib/systemd/random-seed
: >/etc/machine-id
ln -s /etc/machine-id /var/lib/dbus/machine-id
# Release the installer's open script before unlinking it and switching
# the filesystem read-only, so there are no open unlinked inodes.
exec /bin/sh -c '
    rm -f /etc/bb-provision
    sync
    if mount -o remount,ro /; then
        printf "BB-PROVISIONED\n"
    else
        ls -l /proc/[0-9]*/fd
    fi
    printf "BB-INSTALL-END\n"
    exec /bin/sleep infinity
'
