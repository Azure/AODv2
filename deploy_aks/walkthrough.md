# AKS deployment: four files, from build to startup

| When | File | What it does |
|---|---|---|
| Build time | [Dockerfile](image/Dockerfile) | Packages AOD and its tools into an image. Nothing is installed on an AKS node by this step. |
| Before deployment | [kustomization.yaml](deployment/kustomization.yaml) | Renders the DaemonSet and its configuration, substituting the image the nodes should pull. |
| After deployment | [daemonset.yaml](deployment/daemonset.yaml) | Tells Kubernetes which nodes need a collector pod and which node resources each pod can use. |
| Each time a collector starts | [entrypoint.sh](image/entrypoint.sh) | Mounts the pod's private BPF filesystem and starts AOD. AOD creates its own archive directory when needed. |

The line numbers below refer to those four files. For the reasons behind the design, see the [design doc](design.md); for commands to deploy it, see the [operations guide](README.md).

## 1. Dockerfile: what goes into the image?

Build from the repository root. `COPY` sources below are relative to that root; relative destinations are inside the image's current working directory.

| Lines | Instruction | Meaning |
|---|---|---|
| 1 | `FROM .../azurelinux/base/python:3.12` | Builds on Azure Linux with Python 3.12. The tag can move to a newer base build within that Python version. |
| 2-4 | `RUN tdnf -y --repoid=azurelinux-official-base install ...` | Installs from the specified package repository without prompting. NumPy handles event batches, PyYAML reads config, and `python3-zstandard` compresses bundles. |
| 3-4 | `systemd libbpf util-linux tcpdump trace-cmd` | Provides `journalctl` for reading logs, the library for working with eBPF, `findmnt`/`mount` for startup, and the optional packet/trace recorders. Installing `systemd` does **not** start it in the pod. |
| 4 | `&& tdnf clean all` | Clears package-manager caches after a successful install so they don't remain in the image. |
| 5 | `ENV PYTHONDONTWRITEBYTECODE=1` | Stops Python from trying to write `.pyc` cache files beside the source on the read-only container filesystem. |
| 6 | `WORKDIR /opt/aodv2` | Sets the destination for the following copies and the working directory for build checks. |
| 7 | `COPY src/ src/` | Copies the allowed runtime files, including prebuilt `nfsslower`, `nfsiosnoop` and the ring-buffer reader library. The [build-context rules](image/Dockerfile.dockerignore) select them; this line does **not** compile them. |
| 8-10 | Three more `COPY` instructions | Copy the dependency generator into `tools/`, the project metadata into `/opt/aodv2/`, and the startup script into that same directory. |
| 11 | `RUN python3 tools/gen_deps.py` | Generates the list of Python dependencies and minimum versions that AOD checks at startup. |
| 12 | `PYTHONPATH=src ... verify_runtime_deps(); import Controller` | Checks the installed dependencies and verifies that the controller can be imported. Importing it is not the same as starting the daemon. |
| 13 | `nfsslower --help` and `nfsiosnoop --help` | Checks that both native tools can start; `>/dev/null` discards help text. The `&&` chain fails the build if a check fails. It does not test attachment to an AKS kernel. |
| 14-15 | `WORKDIR /tmp`; `ENTRYPOINT [...]` | New containers start in `/tmp`. Their first process is `/bin/sh` running the entrypoint script, not a systemd service. |

## 2. Kustomization: what will Kubernetes receive?

| Lines | Setting | Meaning |
|---|---|---|
| 1-2 | `apiVersion`; `kind: Kustomization` | Identifies this file as instructions to Kustomize, not a workload to run in the cluster. |
| 3-4 | `resources: daemonset.yaml` | Includes the collector DaemonSet in the rendered output. |
| 5-8 | `configMapGenerator`; `name`; `files: config.yaml` | Creates a ConfigMap with the [AOD config](deployment/config.yaml) stored under the key `config.yaml`. Kustomize adds a content hash to `aodv2-config` and updates the DaemonSet's reference; changing config rolls the pods when applied. |
| 9-10 | `images`; `name: aodv2` | Finds the short `image: aodv2` reference in the DaemonSet so it can be replaced. |
| 11 | `newName` | Supplies the full registry/repository name. The published example is a placeholder; use a registry the cluster is approved and authorized to pull from. |
| 12 | `newTag: latest` | AKS pulls the **finished collector** by `:latest`. The builder, not the node, selects the Azure Linux base by `:3.12`. |

`kubectl kustomize deploy_aks/deployment` shows the result without deploying. `kubectl apply -k deploy_aks/deployment` renders **and** submits it. Neither command builds an image.

## 3. DaemonSet: what runs on each node?

### Pod selection and rollout

| Lines | Setting | Meaning |
|---|---|---|
| 1-4 | `apiVersion: apps/v1`; `kind: DaemonSet`; `metadata.name: aodv2` | Defines a Kubernetes workload named `aodv2` whose controller maintains one pod on each eligible node. |
| 5-7, 12-15 | `spec.selector.matchLabels`; `template.metadata.labels`; `template.spec` | The selector identifies the pods this DaemonSet manages. The template gives each new pod the matching label and describes how to run it. |
| 8-10 | `RollingUpdate`; `maxUnavailable: 1`; `maxSurge: 0` | During updates Kubernetes can take one collector offline at a time; it does not start an extra collector ahead of the old one. |
| 11 | `minReadySeconds: 10` | A new pod must stay Ready for ten seconds before it counts as available. This does not verify that its NFS probes are collecting events. |
| 16-18 | `nodeSelector`: `linux`, `amd64` | Both node labels must match. Unlike `matchLabels` above, this selects **nodes**, not pods. |
| 19-20 | `hostNetwork: true`; `ClusterFirstWithHostNet` | Shares the node network so the collector can observe node TCP connections and traffic. The DNS policy keeps cluster service-name resolution for this host-network pod. |
| 21-22 | `hostPID: false`; `hostIPC: false` | Does not join the node's process-ID or interprocess-communication namespaces. Sharing the kernel is enough for the eBPF probes to run. |
| 23 | `automountServiceAccountToken: false` | Does not automatically put Kubernetes API credentials in the pod. The collector does not need them to observe NFS. |
| 24 | `terminationGracePeriodSeconds: 90` | Gives the pod up to 90 seconds to shut down before Kubernetes can force it to stop. |

### Collector process

| Lines | Setting | Meaning |
|---|---|---|
| 25-27 | `containers`; `name: collector`; `image: aodv2` | Defines the container addressed by `kubectl logs ... -c collector`. Kustomize replaces its short image name before deployment. |
| 28 | `imagePullPolicy: Always` | Resolves `:latest` at each container start. Cached layers can be reused; running containers do not update in place. |
| 29-31 | `securityContext`; `privileged: true`; `runAsUser: 0` | Runs as root with broad node-level privileges for kernel tracing and mounting the BPF filesystem. Only trusted operators should control this pod. |
| 32 | `readOnlyRootFilesystem: true` | Prevents writes to the container's root filesystem. Explicit writable mounts still work. |
| 33-34 | `AOD_CONFIG=/etc/aodv2/config.yaml` | Tells AOD to read the config file mounted from the generated ConfigMap. |
| 35 | `AOD_LOG_STDERR=1` | Makes AOD status visible in `kubectl logs`. It does not disable sending warnings and errors to `/dev/log`. |
| 36-37 | `resources.requests`: `100m` CPU, `128Mi` memory | Kubernetes schedules for a request of one tenth of a CPU and 128 MiB of memory. These aren't usage measurements or upper bounds. |
| 38 | `resources.limits.memory: 512Mi` | Sets the container's memory cap; exceeding it can cause an out-of-memory kill. This manifest sets no CPU limit. |

### Volumes: read each pair of lines together

`volumes` (line 52) defines **where something comes from**. `volumeMounts` (line 39) defines **where the container sees it**. The `name` connects the two. A `hostPath` is on this particular node; an `emptyDir` starts empty for this pod and is discarded when the pod is removed.

| Mount / source lines | Volume | Source → path in container | Why it is there |
|---|---|---|---|
| 40 / 53 | `config` | Generated ConfigMap → `/etc/aodv2` (read-only) | The `config.yaml` key appears as the file named by `AOD_CONFIG`. |
| 41 / 54 | `output` | Node `/var/lib/aod` → same path (writable) | `DirectoryOrCreate` lets Kubernetes create the directory if absent. Bundles stay on that node when the pod is replaced. |
| 42 / 55 | `tmp` | `emptyDir` → `/tmp` (writable) | Gives tools scratch space even though the container root is read-only. |
| 43 / 56 | `pins` | Separate `emptyDir` → `/sys/fs/bpf` | Provides a private mount point. `mountPropagation: None` keeps the entrypoint's BPF mount from propagating to the host. The ring-buffer **data** is in kernel RAM, not in this directory. |
| 44 / 57 | `btf` | Node `/sys/kernel/btf` → same path (read-only) | Exposes kernel type information used by the loaders to interpret kernel data and select tracing hooks. |
| 45-46 / 58 | `tracing` | Node `/sys/kernel/tracing` → same path (writable) | Exposes trace events. Optional `trace-cmd` recording needs to start, stop and reset the **node's** tracer, not a private pod tracer. |
| 47 / 59 | `syslog` | Node `/dev/log` → same path (read-only mount) | `type: Socket` requires an existing Unix socket. AOD can still **send** warnings through the socket; this is not a log file. |
| 48 / 60 | `logs` | Node `/var/log` → same path (read-only) | Reads node logs such as `/var/log/syslog` into diagnostics; also exposes persistent journal files if present. |
| 49 / 61 | `run-logs` | Node `/run/log` → same path (read-only) | Lets `journalctl` read runtime journal files on nodes that use them. |
| 50 / 62 | `machine-id` | Node `/etc/machine-id` → same file (read-only) | Gives `journalctl` the node's machine identity when reading its journals. |
| 51 / 63 | `node-mounts` | Node `/proc/1/mounts` → `/reference/node-mounts` (read-only) | Lets AOD snapshot the **node's** mounts rather than the pod's. It exposes the mount list, not the contents of any NFS share. |

For `hostPath`, `Directory`, `File` and `Socket` require an existing path of that type. If the check fails on a node, its collector cannot start. Only `output` uses `DirectoryOrCreate`.

## 4. Entrypoint: what happens when the container starts?

| Lines | Shell instruction | Meaning |
|---|---|---|
| 1 | `#!/bin/sh` | Uses the system shell. The Dockerfile explicitly invokes `/bin/sh` with this script. |
| 2 | `set -eu` | Stops on a failed setup command (`-e`) or use of an unset variable (`-u`). |
| 3 | `umask 077` | Removes group and other-user permissions from newly created files and directories. AOD inherits this setting; existing files are not changed. |
| 5-6 | `if [ "$$" -ne 1 ]` | Refuses to run unless this shell is PID 1, the initial process in the container. |
| 6 | `findmnt ... -M /sys/fs/bpf -o PROPAGATION` | Checks that the exact mount point reports `private`. `-n` omits headings and `-r` uses raw output so the shell compares only the value. |
| 7 | `findmnt ... -o FSTYPE` | Rejects an existing `bpf` filesystem there rather than mounting over it. The `\|\|` operators mean **any** of the three failed safety conditions triggers the error branch. |
| 8-10 | `echo ... >&2`; `exit 1`; `fi` | Writes the reason to stderr and exits before mounting anything if the checks fail. `fi` ends the conditional. |
| 11 | `mount -t bpf -o nosuid,nodev,noexec bpf /sys/fs/bpf` | **Required for this DaemonSet:** Kubernetes supplies a private `emptyDir`, not a BPF filesystem. The entrypoint mounts that filesystem; the loaders then create or reuse the ring buffer and pin it there as `aodrb`. The mount itself does not allocate the buffer. `nosuid,nodev,noexec` disable set-ID behavior, device-file use and program execution on the mount. |
| 12 | `exec python3 /opt/aodv2/src/aod_entry.py` | Replaces the shell with AOD. Python is now PID 1 and receives Kubernetes shutdown signals directly. |
