# AKS deployment: from build to startup and service control

| When | File | What it does |
|---|---|---|
| Build time | [Dockerfile](image/Dockerfile) | Packages AOD and its tools into an image. Nothing is installed on an AKS node by this step. |
| Before deployment | [kustomization.yaml](deployment/kustomization.yaml) | Renders the DaemonSet and its configuration, substituting the image the nodes should pull. |
| After deployment | [daemonset.yaml](deployment/daemonset.yaml) | Tells Kubernetes which nodes need a collector pod and which node resources each pod can use. |
| Each time a collector starts | [entrypoint.sh](image/entrypoint.sh) | Mounts the pod's private BPF filesystem and always boots systemd with AOD stopped. |
| Start, stop or inspect | [aod_manager.sh](deployment/aod_manager.sh) | Runs on the workstation. Saves changes in `aodv2-state` and applies them in the selected collectors. |
| Startup, readiness and service changes | [collector_state.sh](deployment/collector_state.sh) | Mounted by the deployment. Reads the node override, then the default, falling back to idle. |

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
| 3-5 | `resources` | Includes the collector DaemonSet and [state ConfigMap](deployment/state.yaml). Its name stays fixed so changing state does not roll the pods. |
| 6-9 | `configMapGenerator`; `name`; `files: config.yaml` | Creates a ConfigMap with the [AOD config](deployment/config.yaml) stored under the key `config.yaml`. Kustomize adds a content hash to `aodv2-config` and updates the DaemonSet's reference; changing config rolls the pods when applied. |
| 10-14 | `aodv2-lifecycle` | Packages the collector script in its own immutable ConfigMap. A script change gets a new hash and rolls the pods without rebuilding the image. |
| 15-16 | `images`; `name: aodv2` | Finds the short `image: aodv2` reference in the DaemonSet so it can be replaced. |
| 17 | `newName` | Supplies the full registry/repository name. The published example is a placeholder; use a registry the cluster is approved and authorized to pull from. |
| 18 | `newTag` | Set this to the published collector tag. The example `latest` does not select a new development tag automatically. |

`kubectl kustomize deploy_aks/deployment` shows the result without deploying. `kubectl apply -k deploy_aks/deployment` renders **and** submits it. Neither command builds an image.

### [state.yaml](deployment/state.yaml): where is the requested state stored?

| Lines | Meaning |
|---|---|
| 1-2 | `v1` and `ConfigMap` tell Kubernetes to create a namespaced key/value store, not another pod. |
| 3-4 | `metadata.name` gives it the stable name `aodv2-state`. The manager and every collector use this name. |
| 5-6 | The comments explain why `data` is omitted. A fresh map is empty; the scripts interpret that as idle. Reapplying the manifest does not reset the manager's entries. |

For example, after starting all collectors and stopping just `node-2`, the
**live** ConfigMap contains `default: running` and `node-2: idle`. Kubernetes
projects these as two files in `/etc/aodv2-state/` in every collector. The
local YAML file never changes.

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
| 28-32 | `NODE_NAME` | Kubernetes supplies `spec.nodeName` so the container can find its override without an API token. |
| 33 | `AOD_CONFIG=/etc/aodv2/config.yaml` | Tells AOD to read the config file mounted from the generated ConfigMap. |
| 34 | `AOD_LOG_STDERR=1` | Makes AOD status visible in `kubectl logs`. It does not disable sending warnings and errors to `/dev/log`. |
| 35-36 | `resources.requests`: `100m` CPU, `128Mi` memory | Kubernetes schedules for a request of one tenth of a CPU and 128 MiB of memory. These aren't usage measurements or upper bounds. |
| 37 | `resources.limits`: `250m` CPU, `512Mi` memory | The collector and its tools share a quarter of one CPU per quota period, from startup through shutdown. CPU throttling can delay collection; exceeding the memory cap can cause an out-of-memory kill. |
| 38-41 | `lifecycle.postStart` | Kubelet runs `collector_state.sh startup` alongside the entrypoint. It waits up to 30 seconds for systemd, then starts or stops AOD according to the [saved state](deployment/design.md#how-collectors-apply-saved-state). A failed hook causes a container restart. |
| 42 | `readinessProbe` | Reports whether systemd is healthy and AOD matches the mounted request. It never starts, stops or restarts the service. |
| 43 | `initialDelaySeconds: 0` | No extra wait before the first check. The startup hook handles waiting for systemd. |
| 44 | `periodSeconds: 10` | Schedule a check every ten seconds. Kubernetes may check more often while the pod is unready. |
| 45 | `timeoutSeconds: 5` | Allow five seconds for **one** check. A timeout counts as a failure; it does not end future checks. |
| 46 | `failureThreshold: 3` | Mark a Ready collector unready after three consecutive failures. A single timeout does not do this. |
| 47 | `successThreshold: 1` | One successful check is enough to become Ready again. |
| 48-49 | `exec.command` | Run `/bin/sh /opt/aodv2/lifecycle/collector_state.sh check` inside the container. Exit code zero means success. |

### Volumes: read each pair of lines together

`volumes` (line 66) defines **where something comes from**. `volumeMounts` (line 50) defines **where the container sees it**. The `name` connects the two. A `hostPath` is on this particular node; an `emptyDir` starts empty for this pod and is discarded when the pod is removed.

| Mount / source lines | Volume | Source → path in container | Why it is there |
|---|---|---|---|
| 51 / 67 | `config` | Generated ConfigMap → `/etc/aodv2` (read-only) | The `config.yaml` key appears as the file named by `AOD_CONFIG`. |
| 52 / 68 | `state` | Stable ConfigMap → `/etc/aodv2-state` (read-only) | The `default` and node-name keys appear as files that kubelet updates in place. |
| 53 / 69 | `lifecycle` | Immutable ConfigMap → `/opt/aodv2/lifecycle` (read-only) | The hook, readiness probe and manager use the same script. |
| 54 / 70 | `output` | Node `/var/lib/aod` → same path (writable) | `DirectoryOrCreate` lets Kubernetes create the directory if absent. Bundles stay on that node when the pod is replaced. |
| 55 / 71 | `tmp` | `emptyDir` → `/tmp` (writable) | Gives tools scratch space even though the container root is read-only. |
| 56 / 72 | `pins` | Separate `emptyDir` → `/sys/fs/bpf` | Mount propagation defaults to `None`, keeping the entrypoint's BPF mount private. The ring-buffer **data** is in kernel RAM, not in this directory. |
| 57 / 73 | `btf` | Node `/sys/kernel/btf` → same path (read-only) | Exposes kernel type information used by the loaders to interpret kernel data and select tracing hooks. |
| 58-59 / 74 | `tracing` | Node `/sys/kernel/tracing` → same path (writable) | Exposes trace events. Optional `trace-cmd` recording needs to start, stop and reset the **node's** tracer, not a private pod tracer. |
| 60 / 75 | `syslog` | Node `/dev/log` → same path (read-only mount) | `type: Socket` requires an existing Unix socket. AOD can still **send** warnings through the socket; this is not a log file. |
| 61 / 76 | `logs` | Node `/var/log` → same path (read-only) | Reads node logs such as `/var/log/syslog` into diagnostics; also exposes persistent journal files if present. |
| 62 / 77 | `runtime` | Memory-backed `emptyDir` → `/run` | Private writable space for systemd and the log pipe. |
| 63 / 78 | `run-logs` | Node `/run/log` → same path (read-only) | Lets `journalctl` read runtime journal files on nodes that use them. |
| 64 / 79 | `machine-id` | Node `/etc/machine-id` → same file (read-only) | Gives `journalctl` the node's machine identity when reading its journals. |
| 65 / 80 | `node-mounts` | Node `/proc/1/mounts` → `/reference/node-mounts` (read-only) | Lets AOD snapshot the **node's** mounts rather than the pod's. It exposes the mount list, not the contents of any NFS share. |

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
The [postStart hook](deployment/daemonset.yaml) and [manager](deployment/aod_manager.sh)
use [collector_state.sh](deployment/collector_state.sh) to ask this same systemd
process to start or stop `aodv2.service` without changing the target.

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

## 5. [collector_state.sh](deployment/collector_state.sh): inside one collector

Kubernetes mounts this file at `/opt/aodv2/lifecycle/collector_state.sh`.
Each invocation is short-lived. The first argument (`$1`) selects the caller's
operation. Only `apply` needs a second argument (`$2`).

| Caller | Arguments | What it can change |
|---|---|---|
| Kubelet at container creation | `startup` | Wait for systemd, then start or stop AOD according to the mounted state. |
| Kubelet readiness probe | `check` | Nothing. Report whether the service matches the mounted request. |
| Manager via `kubectl exec` | `apply running` or `apply idle` | Start or stop AOD using the argument, without waiting for the volume to update. |

### Read the request

| Lines | Meaning |
|---|---|
| 1-2 | Run with `/bin/sh`. `-e` exits on unhandled command failures; `-u` rejects unset variables. |
| 4 | `:` does nothing, but the shell first expands `${NODE_NAME:?...}`. A missing or empty node name stops the script with the supplied error. |
| 6-8 | Define `wait_for_systemd`. The hook may run before systemd exists. `until` retries the local systemd check after a one-second sleep; `timeout 30s` bounds the loop. |
| 9-12 | A failed wait reports the node and exits 1. The wait is for systemd, not AOD or pod readiness. |
| 14-15 | Define `read_state`. When invoked, it changes only this shell's working directory to `/etc/aodv2-state`. |
| 16-17 | `-f` tests for a file named after this node. On `node-2`, `$(cat "$NODE_NAME")` reads `/etc/aodv2-state/node-2` into `state`. |
| 18-19 | If there is no node file, read `/etc/aodv2-state/default` when present. |
| 20-23 | If neither exists, use `idle`. A present but empty file is invalid, not a missing file. |

### Choose the operation and verify the result

| Lines | Meaning |
|---|---|
| 25 | Select the operation. `${1:-}` lets a missing argument reach the error branch. |
| 26-29 | `startup` waits for systemd and then reads the mounted request. |
| 30-33 | `apply` takes the state from the manager's second argument. `:?` rejects a missing or empty value. The manager already saved the request; the local files may still show the previous state. |
| 34-36 | `check` reads the mounted request. It never waits for the next ConfigMap update. |
| 37-38 | Reject unknown operations. |
| 40-44 | For `running`, choose `start` and expect systemd to report `active`. |
| 45-48 | For `idle`, choose `stop` and expect `inactive`. |
| 49-53 | Reject any other value before issuing a service command. |
| 55-57 | Both `startup` and `apply` run the chosen `systemctl` action. Only `check` skips the action. |
| 59 | All three paths reach this verification unless an earlier step failed. Require a healthy systemd manager. |
| 60 | Ask systemd for the actual `ActiveState` of `aodv2.service`. `--value` returns just the value. |
| 61-64 | Report a mismatch on stderr and exit 1. Otherwise the caller sees success: the hook can finish, the manager can report the service verified, or the readiness probe passes. |

For example, `apply idle` stops AOD and verifies `inactive` even if the
mounted file still says `running`. During that interval, `check` expects
`active` and fails without restarting AOD. Once the file reads `idle`, the
next check passes if the service is still inactive.

## 6. [aod_manager.sh](deployment/aod_manager.sh): on the operator's machine

From `deployment/`, consider `bash aod_manager.sh stop "$CTX" "$NS" --node node-2`.
Here `node-2` stands for a real name from the `NODE` column of `status`.
Only the command sent through `kubectl exec` runs inside the collector.

### Parse the command and define helpers

| Lines | Meaning |
|---|---|
| 1-2 | Use Bash for arrays and background jobs. `pipefail` also exposes failures earlier in a pipeline, such as a failed `kubectl get` feeding `jq`. |
| 4-7 | Define `usage`: print the accepted syntax to stderr and exit 2 for an invalid invocation. |
| 9-13 | `case $#` accepts three arguments, or five if the fourth is `--node` and the fifth is nonempty. Otherwise call `usage`. |
| 14-17 | `$1` is the action, `$2` the required context, `$3` the required namespace. `${5:-}` gives an empty node name for cluster-wide commands. |
| 18-21 | Reject `default` and malformed node names. This checks syntax, not whether a node exists. |
| 23-28 | Translate `start` to `running` and `stop` to `idle`. `status` needs no new state. Other actions print usage. |
| 30-32 | `run_kubectl` always supplies the chosen context and namespace. `"$@"` forwards the remaining arguments without joining them into one string. |
| 34-37 | `save_state` builds a JSON patch in a local variable. `jq -c` emits compact JSON; `--arg` passes the node and state as strings. |
| 38 | No node: build **only** `{"default": "running"}` or `{"default": "idle"}`. Replacing the data with this object clears every override, even if the default is unchanged. |
| 39 | Named node: merge the idle fallback, existing data and the new node entry, in that order. The rightmost value wins. Other overrides survive. |
| 40 | Name that result `$settings` inside `jq`. This is not a shell assignment. |
| 41 | First patch operation: test that the server's `resourceVersion` still matches the version we read. A conflicting edit rejects the patch. |
| 42 | Second operation: add or replace the whole `/data` object with the result from lines 38-40. |
| 43 | `<<< "$config"` supplies the current ConfigMap JSON to `jq`. Return on failure rather than submitting an invalid patch. |
| 44-45 | Send the patch to the live `aodv2-state` ConfigMap and return the updated JSON on stdout. This does not edit `state.yaml`. |
| 47-50 | `get_collectors` lists matching pods and passes the owner UID, node filter and saved settings to `jq`. |
| 51-53 | Skip terminating and unscheduled pods. Require the DaemonSet's controller UID and, if specified, the requested node name. |
| 54-55 | Group by node and reject duplicates rather than running commands against an ambiguous collector. |
| 56-59 | Emit one tab-separated row per node: node, pod, desired state, pod phase and collector readiness. `//` falls back to the default when the override is absent. |
| 61-62 | Define `apply_state`. Its own `$1` and `$2` are the node and pod names supplied by the loop below. |
| 63 | `kubectl exec` targets the `collector` container. After `--` comes the command to run there. For this example, the script receives `apply idle`. |
| 64-69 | Print the verified result on success. Otherwise print a per-node error to stderr and return 1 so the caller can report partial failure. |

### Execute the request

| Lines | Meaning |
|---|---|
| 71-73 | Fetch the DaemonSet, extract its unique ID and read the live state ConfigMap. `jq -er` returns raw text and fails on a missing or null ID. |
| 74-77 | For `start` or `stop`, call `save_state` **before** discovering pods. `Saved` means Kubernetes accepted the setting, not that a service has changed yet. |
| 78-80 | Build effective settings with the `idle` fallback, then call `get_collectors`. |
| 81-85 | If the named node has no collector, report what its next collector will do and exit 1. Any saved request remains in Kubernetes. |
| 86-89 | If no collectors are found for a global request, report the settings and exit 1. |
| 91-99 | `status` sizes the node and pod columns to fit both the headings and the longest names. |
| 100-107 | Print the headings and rows with the same format. `status` neither patches the map nor runs `systemctl`. Readiness can lag a state update. |
| 109-111 | Start with a success flag and an empty list of background job IDs. |
| 112-119 | For a global operation, compare the number of discovered collectors with the DaemonSet's desired count. Record a mismatch but still try reachable collectors. |
| 121 | Read one row at a time. `_` discards readiness: an unready but Running pod may be exactly the one we need to fix. |
| 122-126 | Skip pods outside the `Running` phase and flag the incomplete operation. Saved state still applies on the next startup. |
| 127-129 | `&` runs each `apply_state` call in parallel on the workstation. `$!` is its local job PID. `<<< "$pods"` supplies the rows to the loop. |
| 131-133 | Wait for every job. A failure sets `failed=1` without cancelling other nodes' operations. |
| 135-138 | Read the ConfigMap again. Compare all settings for a global command, or just the requested override for a named node. `jq -e` turns the comparison into an exit status. |
| 139-141 | Report a conflicting change and exit 1. Already applied changes are not rolled back. |
| 142 | Return 0 if all required operations succeeded or 1 if any failed. |

In the example, the manager saves `node-2: idle` and stops only that collector.
If its pod is replaced, the new hook sees the override and leaves AOD stopped.
If the operator had used only `systemctl stop` inside the old pod, the saved
state would still be `running` and the next hook would start AOD again.
