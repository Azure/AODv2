#!/bin/sh
set -eu
umask 077

# Fail closed if used outside the intended pod or pointed at a shared mount.
if [ "$$" -ne 1 ] || [ "$(findmnt -nr -M /sys/fs/bpf -o PROPAGATION)" != private ] ||
   [ "$(findmnt -nr -M /sys/fs/bpf -o FSTYPE)" = bpf ]; then
    echo "Expected PID 1 and a private emptyDir mount at /sys/fs/bpf" >&2
    exit 1
fi
mount -t bpf -o nosuid,nodev,noexec bpf /sys/fs/bpf
mkdir -p /var/lib/aod/batches
exec python3 /opt/aodv2/src/aod_entry.py
