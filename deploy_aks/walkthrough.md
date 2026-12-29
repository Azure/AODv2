# AKS deployment: from build to startup

| When | File | What it does |
|---|---|---|
| Build time | [Dockerfile](image/Dockerfile) | Packages AOD and its tools into an image. Nothing is installed on an AKS node by this step. |
| Before deployment | [kustomization.yaml](deployment/kustomization.yaml) | Renders the DaemonSet and its configuration, substituting the image the nodes should pull. |
| After deployment | [daemonset.yaml](deployment/daemonset.yaml) | Tells Kubernetes which nodes need a collector pod and which node resources each pod can use. |
| Each time a collector starts | [entrypoint.sh](image/entrypoint.sh) | Mounts the pod's private BPF filesystem and always boots systemd with AOD stopped. |

For the reasons behind the design, see the [design doc](design.md); for commands to deploy it, see the [operations guide](deployment/README.md).

## 1. Dockerfile: what goes into the image?

Follow the [image runbook](image/README.md) to verify the DEB and build the collector.

| Instruction | Meaning |
|---|---|
| `FROM ubuntu:24.04` | Supplies the collector's userspace, independent of the node distribution. |
| `COPY debs/...` | Stages the verified DEB, not development binaries or Python sources. |
| `RUN ... apt-get install ...` | Installs the DEB and tools, including `tcpdump` and `trace-cmd`, then removes the installer and APT indexes from the image filesystem. Neither recorder starts during installation. |
| `RUN rm /etc/aodv2/config.yaml ...` | Removes the VM profile, disables automatic AOD startup without preventing manual starts, and clears only the image's machine ID. |
| `ENV container=oci PYTHONDONTWRITEBYTECODE=1` | Marks this as a container and disables Python cache writes on the read-only root. |
| `COPY ... container.conf` | Adds the [image-only settings](image/container.conf) for the packaged service. |
| `STOPSIGNAL SIGRTMIN+3` | Requests orderly systemd shutdown when the runtime stops the container. |
| `COPY ... entrypoint.sh`, `ENTRYPOINT [...]` | Installs the launcher in `/opt/aodv2/` and starts it in `/`. |

## 2. Kustomization: what will Kubernetes receive?

| Lines | Setting | Meaning |
|---|---|---|
| 1-2 | `apiVersion`; `kind: Kustomization` | Identifies this file as instructions to Kustomize, not a workload to run in the cluster. |
| 3-4 | `resources: daemonset.yaml` | Includes the collector DaemonSet in the rendered output. |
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
| 5-7, 9-12 | `spec.selector.matchLabels`; `template.metadata.labels`; `template.spec` | The selector identifies the pods this DaemonSet manages. The template gives each new pod the matching label and describes how to run it. |
| 8 | `minReadySeconds: 10` | A new pod must stay Ready for ten seconds before it counts as available. This does not verify that its NFS probes are collecting events. |
| 13-15 | `nodeSelector`: `linux`, `amd64` | Both node labels must match. Unlike `matchLabels` above, this selects **nodes**, not pods. |
| 16-17 | `hostNetwork: true`; `ClusterFirstWithHostNet` | Shares the node network so the collector can observe node TCP connections and traffic. The DNS policy keeps cluster service-name resolution for this host-network pod. |
| 18 | `automountServiceAccountToken: false` | Does not automatically put Kubernetes API credentials in the pod. The collector does not need them to observe NFS. |
| 19 | `terminationGracePeriodSeconds: 120` | Gives systemd time to finish shutdown beyond the service's 90-second timeout. |

The default DaemonSet rollout replaces one collector at a time without a surge. The pod uses the default isolated PID and IPC namespaces, even though it shares the node network.

### Collector process

| Lines | Setting | Meaning |
|---|---|---|
| 20-22 | `containers`; `name: collector`; `image: aodv2` | Defines the container addressed by `kubectl logs ... -c collector`. Kustomize replaces its short image name before deployment. |
| 23 | `imagePullPolicy: Always` | Resolves the selected tag at each container start. Cached layers can be reused; running containers do not update in place. |
| 24-26 | `securityContext`; `privileged: true`; `runAsUser: 0` | Runs as root with broad node-level privileges for kernel tracing and mounting the BPF filesystem. Only trusted operators should control this pod. |
| 27 | `readOnlyRootFilesystem: true` | Prevents writes to the container's root filesystem. Explicit writable mounts still work. |
| 28-29 | `AOD_CONFIG=/etc/aodv2/config.yaml` | Tells AOD to read the config file mounted from the generated ConfigMap. |
| 30 | `AOD_LOG_STDERR=1` | Makes AOD status visible in `kubectl logs`. It does not disable sending warnings and errors to `/dev/log`. |
| 31-32 | `resources.requests`: `100m` CPU, `128Mi` memory | Kubernetes schedules for a request of one tenth of a CPU and 128 MiB of memory. These aren't usage measurements or upper bounds. |
| 33 | `resources.limits`: `250m` CPU, `512Mi` memory | The collector and its tools share a quarter of one CPU per quota period, from startup through shutdown. CPU throttling can delay collection; exceeding the memory cap can cause an out-of-memory kill. |

### Volumes: read each pair of lines together

`volumes` (line 48) defines **where something comes from**. `volumeMounts` (line 34) defines **where the container sees it**. The `name` connects the two. A `hostPath` is on this particular node; an `emptyDir` starts empty for this pod and is discarded when the pod is removed.

| Mount / source lines | Volume | Source → path in container | Why it is there |
|---|---|---|---|
| 35 / 49 | `config` | Generated ConfigMap → `/etc/aodv2` (read-only) | The `config.yaml` key appears as the file named by `AOD_CONFIG`. |
| 36 / 50 | `output` | Node `/var/lib/aod` → same path (writable) | `DirectoryOrCreate` lets Kubernetes create the directory if absent. Bundles stay on that node when the pod is replaced. |
| 37 / 51 | `tmp` | `emptyDir` → `/tmp` (writable) | Gives tools scratch space even though the container root is read-only. |
| 38 / 52 | `pins` | Separate `emptyDir` → `/sys/fs/bpf` | Mount propagation defaults to `None`, keeping the entrypoint's BPF mount private. The ring-buffer **data** is in kernel RAM, not in this directory. |
| 39 / 53 | `btf` | Node `/sys/kernel/btf` → same path (read-only) | Exposes kernel type information used by the loaders to interpret kernel data and select tracing hooks. |
| 40-41 / 54 | `tracing` | Node `/sys/kernel/tracing` → same path (writable) | Exposes trace events. Optional `trace-cmd` recording needs to start, stop and reset the **node's** tracer, not a private pod tracer. |
| 42 / 55 | `syslog` | Node `/dev/log` → same path (read-only mount) | `type: Socket` requires an existing Unix socket. AOD can still **send** warnings through the socket; this is not a log file. |
| 43 / 56 | `logs` | Node `/var/log` → same path (read-only) | Reads node logs such as `/var/log/syslog` into diagnostics; also exposes persistent journal files if present. |
| 44 / 57 | `runtime` | Memory-backed `emptyDir` → `/run` | Private writable space for systemd and the log pipe. |
| 45 / 58 | `run-logs` | Node `/run/log` → same path (read-only) | Lets `journalctl` read runtime journal files on nodes that use them. |
| 46 / 59 | `machine-id` | Node `/etc/machine-id` → same file (read-only) | Gives `journalctl` the node's machine identity when reading its journals. |
| 47 / 60 | `node-mounts` | Node `/proc/1/mounts` → `/reference/node-mounts` (read-only) | Lets AOD snapshot the **node's** mounts rather than the pod's. It exposes the mount list, not the contents of any NFS share. |

For `hostPath`, `Directory`, `File` and `Socket` require an existing path of that type. If the check fails on a node, its collector cannot start. Only `output` uses `DirectoryOrCreate`.

## 4. Entrypoint: what happens when the container starts?

| Lines | Shell instruction | Meaning |
|---|---|---|
| 1 | `#!/bin/sh` | Uses the system shell. The Dockerfile explicitly invokes `/bin/sh` with this script. |
| 2 | `set -eu` | Stops on a failed setup command (`-e`) or use of an unset variable (`-u`). |
| 3 | `umask 077` | Restricts launcher-created files. The service drop-in sets `UMask=0077` separately. |
| 5-9 | `prepare_cgroup` | Reads PID 1's cgroup. If the container already sees its own root (`0::/`), no setup is needed. |
| 11-17 | `grep`, `findmnt` | Accepts only the expected Kubernetes containerd scope on a cgroup v2 mount with private propagation and filesystem root `/`. |
| 19-23 | `subtree`, `cgroup.procs` | Strips the `0::` prefix and verifies that PID 1 belongs to this exact scope. |
| 25-28 | `mount --bind`, `exec unshare --cgroup` | Mounts only the collector's subtree over `/sys/fs/cgroup` and restarts the launcher as PID 1 in a new cgroup namespace. The checks run again, now seeing `0::/`. |
| 30, 50 | `check_runtime_requirements` | Defines the checks and runs them in the same shell, so `$$` still identifies the entrypoint. |
| 31-34 | `AOD_CONFIG` checks | Requires a readable configuration file before attempting a mount. |
| 36-37 | `if [ "$$" -ne 1 ]` | Refuses to run unless this shell is PID 1, the initial process in the container. |
| 37 | `findmnt ... -M /sys/fs/bpf -o PROPAGATION` | Checks that the exact mount point reports `private`. `-n` omits headings and `-r` uses raw output so the shell compares only the value. |
| 38 | `findmnt ... -o FSTYPE` | Rejects an existing `bpf` filesystem there rather than mounting over it. The `\|\|` operators mean **any** of the three failed safety conditions triggers the error branch. |
| 39-41 | `echo ... >&2`; `exit 1`; `fi` | Writes the reason to stderr and exits before mounting anything if the checks fail. `fi` ends the conditional. |
| 43-47 | cgroup checks | Prepares and verifies a writable cgroup v2 root before starting systemd. |
| 52-54 | `mount -t bpf -o nosuid,nodev,noexec bpf /sys/fs/bpf` | Mounts fresh bpffs over the private `emptyDir`. The NFS tools share the node kernel but don't need the node's existing pins. |
| 56-58 | `test -p`, `mkfifo` | Creates a named pipe in the pod's memory-backed `/run` if it doesn't already exist. It does not store log history. |
| 59 | `cat <>/run/aodv2-console >&2 &` | Opens the pipe read/write so `cat` survives writer restarts, forwards messages to the original container stderr for `kubectl logs`, and runs in the background. |
| 60 | `exec /usr/lib/systemd/systemd --unit=slices.target` | Replaces the shell with systemd as PID 1 without starting AOD. Systemd resets its standard streams, but `cat` still has the original stderr. |

`slices.target` requests the root slice (`-.slice`) and `system.slice` for
resource management. It does not contain a list of services to start or stop.

### [container.conf](image/container.conf): how does the packaged service behave here?

The image installs this drop-in alongside the original [aodv2.service](../aodv2.service).
It changes only the container, not a VM installation.

| Lines | Meaning |
|---|---|
| 1-3 | `[Unit]` begins dependency settings. `DefaultDependencies=no` avoids pulling in normal VM initialization and removes the usual shutdown dependencies too. |
| 4 | `Conflicts=shutdown.target` tells systemd to stop AOD when it activates the shutdown target. |
| 5 | `Before=shutdown.target` orders the stop before shutdown completes. |
| 6-7 | `RequiresMountsFor=/var/lib/aod /reference/node-mounts` keeps both mounts available so AOD can read the node mount table and write its final bundle. |
| 9-10 | `[Service]` begins process settings. `UMask=0077` removes group and other permissions from newly created files and directories. |
| 11 | `PassEnvironment` passes the container's logging and Python bytecode settings to AOD. |
| 12-13 | Send stdout to the launcher's FIFO and make stderr use the same destination. This is the path to `kubectl logs`, not where diagnostic bundles are stored. |
