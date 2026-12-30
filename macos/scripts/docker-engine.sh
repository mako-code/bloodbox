#!/bin/sh
# Runs in the guest, as its root: /usr/local/libexec/bloodbox-engine in the image `docker`. The agent starts it once in a VM of the
# profile --docker, in a cgroup of its own, and waits until the engine answers on its socket.
set -eu
mount -t tmpfs -o nosuid,nodev,mode=755 run /run
exec >/run/engine.log 2>&1
chmod 644 /run/engine.log
mount -t cgroup2 -o nosuid,nodev,noexec cgroup2 /sys/fs/cgroup
# A second disk is only there while the image is made: an archive to load.
[ ! -b /dev/vdb ] || { chgrp 1000 /dev/vdb; chmod 440 /dev/vdb; }
echo -500 >/proc/self/oom_score_adj # if memory runs out, a container goes first
# The settings are in /etc/docker/daemon.json
exec dockerd
