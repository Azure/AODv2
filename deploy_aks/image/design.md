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

- The [context rules](Dockerfile.dockerignore) allow the DEB
  and [launcher](entrypoint.sh).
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
starts in the pod's writable `/tmp` with `umask 077`. Python bytecode writes
are disabled for the read-only root.

The shell must be PID 1. `findmnt` must report a private mount at
`/sys/fs/bpf` that is not already a BPF filesystem. Kubernetes supplies a
private `emptyDir`; the launcher mounts bpffs over it with `nosuid,nodev,noexec`
so the loaders and dispatcher can share the pinned ring buffer.

The launcher runs `python3 /opt/aodv2/src/aod_entry.py` as PID 1. The DEB
installs that same path, so the launcher does not need a source checkout.

Rebuild the DEB for AOD or native tool changes. Rebuild the image for a new
DEB, base, runtime utilities or launcher. Thresholds, retention and node
selection only require a deployment update.
