# AKS deployment: from build to startup

| When | File | What it does |
|---|---|---|
| Build time | [Dockerfile](image/Dockerfile) | Packages AOD and its tools into an image. Nothing is installed on an AKS node by this step. |
| Before deployment | [kustomization.yaml](deployment/kustomization.yaml) | Renders the DaemonSet and its configuration, substituting the image the nodes should pull. |
| After deployment | [daemonset.yaml](deployment/daemonset.yaml) | Tells Kubernetes which nodes need a collector pod and which node resources each pod can use. |
| Each time a collector starts | [entrypoint.sh](image/entrypoint.sh) | Mounts the pod's private BPF filesystem and boots systemd, with AOD on or off according to `AOD_SERVICE`. |

For the reasons behind the design, see the [design doc](design.md); for commands to deploy it, see the [operations guide](deployment/README.md).

## 1. Dockerfile: what goes into the image?

Follow the [image runbook](image/README.md) to verify the DEB and build the collector.
The pipeline smoke-tests the installed package, systemd units, Python and native tools before export.

| Instruction | Meaning |
|---|---|
| `FROM ubuntu:24.04` | Supplies the collector's userspace, independent of the node distribution. |
| `COPY debs/...` | Stages the verified DEB, not development binaries or Python sources. |
| `RUN ... apt-get install ...` | Installs the DEB and tools, including `tcpdump` and `trace-cmd`, then removes the installer and APT indexes from the image filesystem and clears only the image's machine ID. Neither recorder starts during installation. |
| `RUN rm /etc/aodv2/config.yaml` | Removes the VM profile. |
| `RUN systemctl disable aodv2.service` | Stops AOD starting on boot. It can still be started by hand. |
| `ENV PYTHONDONTWRITEBYTECODE=1` | Disables Python cache writes on the read-only root. |
| `STOPSIGNAL SIGRTMIN+3` | Requests orderly systemd shutdown when the runtime stops the container. |
| `COPY ... entrypoint.sh`, `ENTRYPOINT [...]` | Installs the launcher as `/entrypoint.sh` and starts it in `/`. |

## 2. Kustomization: what will Kubernetes receive?

| Lines | Setting | Meaning |
|---|---|---|
| 1-2 | `apiVersion`; `kind: Kustomization` | Identifies this file as instructions to Kustomize, not a workload to run in the cluster. |
| 3-4 | `resources` | Includes the collector DaemonSet. |
| 5-8 | `configMapGenerator`; `name`; `files: config.yaml` | Creates a ConfigMap with the [AOD config](deployment/config.yaml) stored under the key `config.yaml`. Kustomize adds a content hash to `aodv2-config` and updates the DaemonSet's reference; changing config rolls the pods when applied. |
| 9-10 | `images`; `name: aodv2` | Finds the short `image: aodv2` reference in the DaemonSet so it can be replaced. |
| 11 | `newName` | Supplies the full registry/repository name. The published example is a placeholder; use a registry the cluster is approved and authorized to pull from. |
| 12 | `newTag` | Set this to the published collector tag. The example `latest` does not select a new development tag automatically. |

`kubectl kustomize deploy_aks/deployment` shows the result without deploying. `kubectl apply -k deploy_aks/deployment` renders **and** submits it. Neither command builds an image.

## 3. DaemonSet: what runs on each node?

### Pod selection and rollout

| Lines | Setting | Meaning |
|---|---|---|
| 1-4 | `apiVersion: apps/v1`; `kind: DaemonSet`; `metadata.name: aodv2` | Defines a Kubernetes workload named `aodv2` whose controller maintains one pod on each eligible node. |
| 5-7, 11-14 | `spec.selector.matchLabels`; `template.metadata.labels`; `template.spec` | The selector identifies the pods this DaemonSet manages. The template gives each new pod the matching label and describes how to run it. |
| 8 | `minReadySeconds: 10` | A new pod must stay Ready for ten seconds before it counts as available. This does not verify that its NFS probes are collecting events. |
| 9-10 | `updateStrategy` | Replaces all collectors together, so changing `AOD_SERVICE` starts or stops AOD on every node at once. |
| 15-17 | `nodeSelector`: `linux`, `amd64` | Both node labels must match. Unlike `matchLabels` above, this selects **nodes**, not pods. |
| 18-19 | `hostNetwork: true`; `ClusterFirstWithHostNet` | Shares the node network so the collector can observe node TCP connections and traffic. The DNS policy keeps cluster service-name resolution for this host-network pod. |
| 20 | `automountServiceAccountToken: false` | Does not automatically put Kubernetes API credentials in the pod. The collector does not need them to observe NFS. |
| 21 | `terminationGracePeriodSeconds: 120` | Gives systemd time to finish shutdown beyond the service's 90-second timeout. |

A node never runs two collectors at once. The pod uses the default isolated PID and IPC namespaces, even though it shares the node network.

### Collector process

| Lines | Setting | Meaning |
|---|---|---|
| 22-24 | `containers`; `name: collector`; `image: aodv2` | Defines the container addressed by `kubectl logs ... -c collector`. Kustomize replaces its short image name before deployment. |
| 25 | `imagePullPolicy: Always` | Resolves the selected tag at each container start. Cached layers can be reused; running containers do not update in place. |
| 26-28 | `securityContext`; `privileged: true`; `runAsUser: 0` | Runs as root with broad node-level privileges for kernel tracing and mounting the BPF filesystem. Only trusted operators should control this pod. |
| 29 | `readOnlyRootFilesystem: true` | Prevents writes to the container's root filesystem. Explicit writable mounts still work. |
| 31 | `AOD_SERVICE=stop` | `start` boots AOD in each new collector; `stop` leaves it off. See [how AOD starts and stops](deployment/design.md#how-aod-starts-and-stops). |
| 32 | `AOD_CONFIG=/etc/aodv2/config.yaml` | Tells AOD to read the config file mounted from the generated ConfigMap. |
| 33 | `AOD_LOG_STDERR=1` | Makes AOD status visible in `kubectl logs`. It does not disable sending warnings and errors to `/dev/log`. |
| 34-35 | `resources.requests`: `100m` CPU, `128Mi` memory | Kubernetes schedules for a request of one tenth of a CPU and 128 MiB of memory. These aren't usage measurements or upper bounds. |
| 36 | `resources.limits`: `250m` CPU, `512Mi` memory | The collector and its tools share a quarter of one CPU per quota period, from startup through shutdown. CPU throttling can delay collection; exceeding the memory cap can cause an out-of-memory kill. |
| 38 | `readinessProbe` | Kubernetes runs this check every ten seconds to decide whether the pod is Ready. Three failures in a row make it NotReady. It never starts, stops or restarts AOD. |
| 39 | `timeoutSeconds: 5` | Allow five seconds for one check. |
| 40-41 | `exec.command` | Succeeds if `AOD_SERVICE` is `stop`, or if AOD is running. |

### Volumes: read each pair of lines together

`volumes` (line 56) defines **where something comes from**. `volumeMounts` (line 42) defines **where the container sees it**. The `name` connects the two. A `hostPath` is on this particular node; an `emptyDir` starts empty for this pod and is discarded when the pod is removed.

| Mount / source lines | Volume | Source → path in container | Why it is there |
|---|---|---|---|
| 43 / 57 | `config` | Generated ConfigMap → `/etc/aodv2` (read-only) | The `config.yaml` key appears as the file named by `AOD_CONFIG`. |
| 44 / 58 | `output` | Node `/var/lib/aod` → same path (writable) | `DirectoryOrCreate` lets Kubernetes create the directory if absent. Bundles stay on that node when the pod is replaced. |
| 45 / 59 | `tmp` | `emptyDir` → `/tmp` (writable) | Gives tools scratch space even though the container root is read-only. |
| 46 / 60 | `pins` | Separate `emptyDir` → `/sys/fs/bpf` | Mount propagation defaults to `None`, keeping the entrypoint's BPF mount private. The ring-buffer **data** is in kernel RAM, not in this directory. |
| 47 / 61 | `btf` | Node `/sys/kernel/btf` → same path (read-only) | Exposes kernel type information used by the loaders to interpret kernel data and select tracing hooks. |
| 48-49 / 62 | `tracing` | Node `/sys/kernel/tracing` → same path (writable) | Exposes trace events. Optional `trace-cmd` recording needs to start, stop and reset the **node's** tracer, not a private pod tracer. |
| 50 / 63 | `syslog` | Node `/dev/log` → same path (read-only mount) | `type: Socket` requires an existing Unix socket. AOD can still **send** warnings through the socket; this is not a log file. |
| 51 / 64 | `logs` | Node `/var/log` → same path (read-only) | Reads node logs such as `/var/log/syslog` into diagnostics; also exposes persistent journal files if present. |
| 52 / 65 | `runtime` | Memory-backed `emptyDir` → `/run` | Private writable space for systemd and the log pipe. |
| 53 / 66 | `run-logs` | Node `/run/log` → same path (read-only) | Lets `journalctl` read runtime journal files on nodes that use them. |
| 54 / 67 | `machine-id` | Node `/etc/machine-id` → same file (read-only) | Gives `journalctl` the node's machine identity when reading its journals. |
| 55 / 68 | `node-mounts` | Node `/proc/1/mounts` → `/reference/node-mounts` (read-only) | Lets AOD snapshot the **node's** mounts rather than the pod's. It exposes the mount list, not the contents of any NFS share. |

For `hostPath`, `Directory`, `File` and `Socket` require an existing path of that type. If the check fails on a node, its collector cannot start. Only `output` uses `DirectoryOrCreate`.

## 4. Entrypoint: what happens when the container starts?

| Lines | Shell instruction | Meaning |
|---|---|---|
| 1 | `#!/bin/sh` | Uses the system shell. `ENTRYPOINT` runs the file directly, so it must stay executable. |
| 2 | `set -eu` | Stops on a failed setup command (`-e`) or use of an unset variable (`-u`). |
| 3 | `umask 077` | Restricts launcher-created files. The service drop-in sets `UMask=0077` separately. |
| 4-5 | `export container=oci` | Tells systemd that it runs in a container, so it skips host-only setup. |
| 7-11 | `prepare_cgroup` | Reads PID 1's cgroup. If the container already sees its own root (`0::/`), no setup is needed. |
| 13-19 | `grep`, `findmnt` | Accepts only the expected Kubernetes containerd scope on a cgroup v2 mount with private propagation and filesystem root `/`. |
| 21-25 | `subtree`, `cgroup.procs` | Strips the `0::` prefix and verifies that PID 1 belongs to this exact scope. |
| 27-30 | `mount --bind`, `exec unshare --cgroup` | Mounts only the collector's subtree over `/sys/fs/cgroup` and restarts the launcher as PID 1 in a new cgroup namespace. The checks run again, now seeing `0::/`. |
| 32, 52 | `check_runtime_requirements` | Defines the checks and runs them in the same shell, so `$$` still identifies the entrypoint. |
| 33-36 | `AOD_CONFIG` checks | Requires a readable configuration file before attempting a mount. |
| 38-39 | `if [ "$$" -ne 1 ]` | Refuses to run unless this shell is PID 1, the initial process in the container. |
| 39 | `findmnt ... -M /sys/fs/bpf -o PROPAGATION` | Checks that the exact mount point reports `private`. `-n` omits headings and `-r` uses raw output so the shell compares only the value. |
| 40 | `findmnt ... -o FSTYPE` | Rejects an existing `bpf` filesystem there rather than mounting over it. The `\|\|` operators mean **any** of the three failed safety conditions triggers the error branch. |
| 41-43 | `echo ... >&2`; `exit 1`; `fi` | Writes the reason to stderr and exits before mounting anything if the checks fail. `fi` ends the conditional. |
| 45-49 | cgroup checks | Prepares and verifies a writable cgroup v2 root before starting systemd. |
| 54-59 | `boot_unit`, `case "$AOD_SERVICE"` | Chooses what systemd boots: AOD for `start`, only `slices.target` for `stop`. Any other value logs a warning and is treated as `stop`. |
| 61-63 | `mount -t bpf -o nosuid,nodev,noexec bpf /sys/fs/bpf` | Mounts fresh bpffs over the private `emptyDir`. The NFS tools share the node kernel but don't need the node's existing pins. |
| 65-80 | `install ... container.conf` | Writes the [service settings](#service-settings-how-does-the-packaged-service-behave-here) to `/run`, because the root filesystem is read-only. |
| 82-84 | `test -p`, `mkfifo` | Creates a named pipe in the pod's memory-backed `/run` if it doesn't already exist. It does not store log history. |
| 85 | `cat <>/run/aodv2-console >&2 &` | Opens the pipe read/write so `cat` survives writer restarts, forwards messages to the original container stderr for `kubectl logs`, and runs in the background. |
| 86 | `exec /usr/lib/systemd/systemd --unit="$boot_unit"` | Replaces the shell with systemd as PID 1 and boots the chosen unit. Systemd resets its standard streams, but `cat` still has the original stderr. |

`slices.target` requests the root slice (`-.slice`) and `system.slice` for
resource management. It does not contain a list of services to start or stop.
With either value, `systemctl start` and `stop` work inside the collector until
the pod is replaced.

### Service settings: how does the packaged service behave here?

Lines 67-79 of [entrypoint.sh](image/entrypoint.sh) become a drop-in that systemd reads alongside the original [aodv2.service](../aodv2.service).
It changes only the container, not a VM installation.

| Lines | Meaning |
|---|---|
| 67-69 | `[Unit]` begins dependency settings. `DefaultDependencies=no` avoids pulling in normal VM initialization and removes the usual shutdown dependencies too. |
| 70 | `Conflicts=shutdown.target` tells systemd to stop AOD when it activates the shutdown target. |
| 71 | `Before=shutdown.target` orders the stop before shutdown completes. |
| 72-73 | `RequiresMountsFor=/var/lib/aod /reference/node-mounts` keeps both mounts available so AOD can read the node mount table and write its final bundle. |
| 75-76 | `[Service]` begins process settings. `UMask=0077` removes group and other permissions from newly created files and directories. |
| 77 | `PassEnvironment` passes the container's logging and Python bytecode settings to AOD. |
| 78-79 | Send stdout to the launcher's FIFO and make stderr use the same destination. This is the path to `kubectl logs`, not where diagnostic bundles are stored. |
