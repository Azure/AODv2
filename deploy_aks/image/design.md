# Design: the AOD collector image for AKS

The [package pipeline](../../.github/aod-build.yaml) builds AOD and its native
tools once. The [image build](README.md) installs the same Ubuntu amd64 DEB
that can be installed on a compatible VM. Nothing is installed on the AKS node.

```mermaid
flowchart LR
    Package["DEB + SHA256"] --> Verify["Check one amd64 AOD package"]
    Verify --> Install["APT install on Ubuntu 24.04"]
    Install --> Image["Collector image"]
    Image --> Check["Pipeline smoke tests before export"]
```

## Build inputs and checks

- The [context rules](Dockerfile.dockerignore) allow the DEB
  and [launcher](entrypoint.sh).
  The build never copies the checkout's
  Python tree or `src/bin`. The DEB supplies `/opt/aodv2/src`, including
  generated dependency metadata, all packaged tools and the ring-buffer shim.
- Before building, the pipeline checks that one DEB matches the expected
  name, architecture, filename and checksum. This is not signature verification.
- APT installs required dependencies, including Python, native libraries and
  systemd. The DEB recommends the `tcpdump` and `trace-cmd` recorders, so APT
  installs them too, along with other recommended packages. The base image
  and systemd's dependencies supply `mount`, `findmnt` and `unshare` for the
  launcher. Installation starts neither recorder. Review the mounted config before starting AOD;
  keep `trace-cmd` disabled because it changes the node's shared tracer.
- The build deletes APT's package lists (about 55 MB) and the copied DEB.
  `apt-get clean` removes neither. It deletes downloaded `.deb` files, which the
  Ubuntu image already does after each install.
- The [Dockerfile](Dockerfile) removes the packaged VM configuration. Before
  export, the pipeline checks the installed version and systemd units, runs
  Python preflight, imports the controller, loads the shim and runs both NFS
  loaders with `--help`. It bypasses the launcher and requires no node access.

## Startup

The DEB normally enables [aodv2.service](../../aodv2.service); the image
disables it. The [launcher](entrypoint.sh) prepares the container and then
replaces itself with systemd as PID 1:

1. **Checks:** it requires a readable `/etc/aodv2/config.yaml`, must be PID 1,
   and needs a private mount at `/sys/fs/bpf` that is not already a BPF
   filesystem. Otherwise it stops with an error before changing anything.
2. **Cgroup:** systemd needs a writable cgroup v2 tree of its own. If PID 1
   already sees `0::/`, the launcher uses that. AKS can instead show the
   container the whole node's tree. The launcher then checks that PID 1 belongs
   to its own `cri-containerd` scope under `kubepods.slice`, mounts only that
   scope over `/sys/fs/cgroup`, and runs itself again in a new cgroup
   namespace. Other layouts stop startup. `kubectl exec` processes may still
   see the original namespace.
3. **`AOD_SERVICE`:** `start` boots `aodv2.service`. `stop` boots only
   `slices.target`, leaving AOD off. Neither starts the VM's other services.
   Any other value logs a warning and leaves AOD off; the pod stays NotReady
   until it is corrected.
4. **BPF filesystem:** mounted over the pod's private `emptyDir`, so the tools
   and AOD share a ring buffer that no other pod sees.
5. **Service settings:** added under `/run/systemd/system`, because the pod's
   `/etc` is read-only.
6. **Logs:** a pipe forwards AOD's messages to `kubectl logs`.

The packaged service reads the [mounted ConfigMap](../deployment/config.yaml)
at `/etc/aodv2/config.yaml`. The container-only settings are:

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

Systemd also needs a private writable `/run`.
Do not mount the node's cgroup hierarchy or systemd socket into the pod.
The image requests `SIGRTMIN+3` for orderly shutdown. See the
[systemd container interface](https://systemd.io/CONTAINER_INTERFACE/).

Local OCI testing with a read-only root and private cgroup namespace verified
idle boot, start, snapshot, restart, stop and shutdown using an NFS socket-only
profile. A read-only cgroup mount prevented boot. A one-node AKS trial on
Ubuntu 24.04 with containerd 2.3.7 verified the launcher approach, resource
limits, start/stop, snapshots and pod replacement using the socket-only
profile. Node logs and NFS probe attachment still need separate validation.

Rebuild the DEB for AOD or native tool changes. Rebuild the image for a new
DEB, base, runtime utilities or launcher. Thresholds, retention and node
selection only require a deployment update.
