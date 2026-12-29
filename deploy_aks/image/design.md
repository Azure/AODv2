# Design: the AOD collector image for AKS

The [package pipeline](../../.github/aod-build.yaml) builds AOD and its native
tools once. The [image build](README.md) installs the same Ubuntu amd64 DEB
that can be installed on a compatible VM. Nothing is installed on the AKS node.

```mermaid
flowchart LR
    Package["DEB + SHA256"] --> Verify["Verify package checksum"]
    Verify --> Install["APT install on Ubuntu 24.04"]
    Install --> Image["Collector image"]
```

## Build inputs and checks

- The [context rules](Dockerfile.dockerignore) allow the DEB,
  the [service drop-in](container.conf) and [launcher](entrypoint.sh).
  The build never copies the checkout's
  Python tree or `src/bin`. The DEB supplies `/opt/aodv2/src`, including
  generated dependency metadata, all packaged tools and the ring-buffer shim.
- Before building, check the checksum of the single amd64 DEB as described
  in the [build instructions](README.md#prepare-the-package). This does not verify a signature.
- APT installs required dependencies, including Python, native libraries and
  systemd. The image explicitly installs `ss`, `mount`, `findmnt`, `tcpdump`
  and `trace-cmd` without pulling in other recommended packages. Installation
  starts neither recorder. Review the mounted config before starting AOD;
  keep `trace-cmd` disabled because it changes the node's shared tracer.
- The [Dockerfile](Dockerfile) removes the packaged VM configuration.

## Startup

The [DaemonSet](../deployment/daemonset.yaml) mounts the [ConfigMap](../deployment/config.yaml)
at `/etc/aodv2` and sets `AOD_CONFIG=/etc/aodv2/config.yaml`. The launcher
requires a readable file before mounting anything. The launcher and service
both start in `/` with `umask 077`. The pod still supplies writable `/tmp`
for scratch files. Python bytecode writes are disabled for the read-only root.

The shell must be PID 1. `findmnt` must report a private mount at
`/sys/fs/bpf` that is not already a BPF filesystem. Kubernetes supplies a
private `emptyDir`; the launcher mounts bpffs over it with `nosuid,nodev,noexec`
so the loaders and dispatcher can share the pinned ring buffer.

The DEB normally enables [aodv2.service](../../aodv2.service). The image
disables (not masks) it. `exec` replaces the shell with systemd as PID 1.
The launcher always boots `slices.target`, without AOD or the VM's multi-user
services. It needs neither a node name nor a saved state.
The DaemonSet supplies the [postStart hook and state reader](../deployment/design.md#how-collectors-apply-saved-state) separately.
The image-only [drop-in](container.conf) sets the
service umask and logging, and controls startup and shutdown:

- `DefaultDependencies=no` avoids pulling in VM initialization targets such as
  `sysinit.target`. It also removes the usual shutdown dependencies.
- `Conflicts=shutdown.target` schedules AOD to stop when shutdown starts.
- `Before=shutdown.target` makes systemd wait for that stop before reaching
  the shutdown target.
- `RequiresMountsFor=/var/lib/aod /reference/node-mounts` keeps the node mount
  table readable and the output directory writable until AOD finishes its
  shutdown bundle.

The package's `ExecStart`
still runs `/usr/bin/python3 -O /opt/aodv2/src/aod_entry.py`.

Systemd needs a private writable `/run` and a writable cgroup v2 subtree.
If PID 1 already sees `0::/`, the launcher uses that root. When AKS containerd
exposes the node hierarchy, the launcher checks for a private-propagation
cgroup2 mount and verifies that PID 1 belongs to the selected `cri-containerd`
scope under `kubepods.slice`. It bind-mounts only that scope over `/sys/fs/cgroup`,
then re-executes itself with `unshare --cgroup`. Systemd and AOD inherit the new
cgroup namespace; `kubectl exec` processes may still see the original namespace.
Unsupported layouts or a non-writable root stop startup before systemd runs.
Do not mount the node's cgroup hierarchy or systemd socket into the pod.
The image requests `SIGRTMIN+3` for orderly shutdown. See the
[systemd container interface](https://systemd.io/CONTAINER_INTERFACE/).

Local OCI testing with a read-only root and private cgroup namespace verified
idle boot, start, snapshot, restart, stop and shutdown using an NFS socket-only
profile. A read-only cgroup mount prevented boot. A one-node AKS trial on
Ubuntu 24.04 with containerd 2.3.7 verified the launcher approach, resource
limits, start/stop, snapshots and pod replacement using the socket-only
profile. The same Ubuntu collector image subsequently produced time-matched
NFS WRITE and missing-lookup bundles with the workload mounts on Ubuntu 24.04
and Azure Linux 3 AKS nodes. These were controlled tests, not a guarantee for
other kernels or container runtimes.

Rebuild the DEB for AOD or native tool changes. Rebuild the image for a new
DEB, base, runtime utilities or launcher. Thresholds, retention and node
selection only require a deployment update.
