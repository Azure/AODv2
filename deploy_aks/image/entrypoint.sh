#!/bin/sh
set -eu
umask 077
# Tell systemd that it is running in a container.
export container=oci

prepare_cgroup() {
    current=$(cat /proc/1/cgroup)
    if [ "$current" = '0::/' ]; then
        return
    fi

    # AKS containerd can expose the node's cgroup hierarchy instead of a private root.
    root=/sys/fs/cgroup
    if ! printf '%s\n' "$current" | grep -Eq '^0::/kubepods\.slice/([a-zA-Z0-9_-]+\.slice/)+cri-containerd-[0-9a-f]{64}\.scope$' ||
       [ "$(findmnt -nr -M "$root" -o FSTYPE,PROPAGATION,FSROOT)" != 'cgroup2 private /' ]; then
        echo "Unsupported cgroup layout: $current" >&2
        exit 1
    fi

    subtree=$root${current#0::}
    if ! grep -qx 1 "$subtree/cgroup.procs"; then
        echo "PID 1 is not in the collector cgroup" >&2
        exit 1
    fi

    # Expose only our subtree, then repeat the startup checks as PID 1 in the new namespace.
    mount --bind "$subtree" "$root"
    exec unshare --cgroup /bin/sh "$0"
}

check_runtime_requirements() {
    if [ "${AOD_CONFIG:-}" != /etc/aodv2/config.yaml ] || [ ! -f "$AOD_CONFIG" ] || [ ! -r "$AOD_CONFIG" ]; then
        echo "Mount a readable configuration at /etc/aodv2/config.yaml and set AOD_CONFIG to that path" >&2
        exit 1
    fi

    # Fail closed if used outside the intended pod or pointed at a shared mount.
    if [ "$$" -ne 1 ] || [ "$(findmnt -nr -M /sys/fs/bpf -o PROPAGATION)" != private ] ||
       [ "$(findmnt -nr -M /sys/fs/bpf -o FSTYPE)" = bpf ]; then
        echo "Expected PID 1 and a private emptyDir mount at /sys/fs/bpf" >&2
        exit 1
    fi

    prepare_cgroup
    if [ "$(cat /proc/1/cgroup)" != '0::/' ] || [ ! -w /sys/fs/cgroup/cgroup.procs ]; then
        echo "Container systemd requires a private, writable cgroup v2 subtree" >&2
        exit 1
    fi
}

check_runtime_requirements

boot_unit=slices.target # Boot systemd with AOD idle.
case "${AOD_SERVICE:-}" in
    start) boot_unit=aodv2.service ;;
    stop)  ;;
    *)     echo "AOD_SERVICE must be start or stop, not '${AOD_SERVICE:-}'. Defaulting to stop." >&2 ;;
esac

# The NFS probes use the node kernel, but only AOD needs the aodrb pin.
# Mount fresh bpffs over the pod's emptyDir, not the node's /sys/fs/bpf.
mount -t bpf -o nosuid,nodev,noexec bpf /sys/fs/bpf

# Container-only settings for aodv2.service. The pod can write to /run but not /etc.
install -D -m 644 /dev/stdin /run/systemd/system/aodv2.service.d/container.conf <<'EOF'
[Unit]
# Skip VM initialization, then restore only the shutdown dependencies.
DefaultDependencies=no
Conflicts=shutdown.target
Before=shutdown.target
# Keep the node mount table and output directory available for the shutdown bundle.
RequiresMountsFor=/var/lib/aod /reference/node-mounts

[Service]
UMask=0077
PassEnvironment=AOD_LOG_STDERR PYTHONDONTWRITEBYTECODE
StandardOutput=file:/run/aodv2-console
StandardError=inherit
EOF

# Keep a copy of container stderr for kubectl logs before systemd resets it.
# Opening both ends of the FIFO keeps cat alive across AOD restarts.
[ -p /run/aodv2-console ] || mkfifo /run/aodv2-console
cat <>/run/aodv2-console >&2 &
exec /usr/lib/systemd/systemd --unit="$boot_unit"
