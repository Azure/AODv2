# Design: running one AOD collector per AKS node

The [image](../image/design.md) defines **what runs**. The deployment
defines **where it runs**, **what it sees**, and **when it collects**.
For installation, see the [customer quickstart](README.md).

**Protocol scope:** The DaemonSet, image pull policy, and ConfigMap delivery
do not depend on NFS. The current AKS image and config target NFS; the WRITE
diagram below is a worked NFS example. A future SMB profile could use the
same deployment pattern, but would need its own tools, rules, and validation
of node access and collection.

```mermaid
flowchart LR
    YAML["Deployment YAML"] --> Render["kubectl apply -k"]
    Render --> DS["DaemonSet"]
    Render --> CM["Monitoring ConfigMap"]
    Render --> State["State ConfigMap"]
    Render --> Lifecycle["Immutable lifecycle ConfigMap"]
    Lifecycle -->|collector_state.sh| Pod
    Manager["aod_manager.sh"] -->|patch| State
    Manager -->|exec service command| Pod
    State -->|default and overrides| Pod
    DS -->|one per eligible node| Pod["AOD collector pod"]
    CM -->|config file| Pod
    Pod -->|on a configured trigger| Disk["Bundles on that node"]
```

### 1. Turn a local config file into a file each pod can read

From [kustomization.yaml](kustomization.yaml):

```yaml
resources:
  - daemonset.yaml
  - state.yaml
configMapGenerator:
  - name: aodv2-config
    files:
      - config.yaml
  - name: aodv2-lifecycle
    options:
      immutable: true
    files:
      - collector_state.sh
```

- `resources` includes the DaemonSet and [state ConfigMap](state.yaml).
  Its stable name allows live, read-only projection of manager updates.
  `configMapGenerator` packages the monitoring YAML and the
  [lifecycle script](collector_state.sh) separately. The script runs as
  root, so restrict its deployment and keep its ConfigMap immutable.
- Kustomize adds a content hash to each generated ConfigMap name and updates
  the DaemonSet references. Applying a changed config or script therefore
  rolls the pods without an image rebuild.
- The `images` section replaces the short `aodv2` name with the configured
  registry repository and `:latest`. Deploying does not build an image.

### 2. Place one collector on each eligible node

Which [DaemonSet settings](daemonset.yaml) are necessary? **Required** means
Kubernetes or the current AOD deployment depends on it. **Feature** means a
specific capability needs it. **Safeguards** reduce exposure; **tunable** values
are policy choices, not AOD requirements.

| Setting | Necessary? | Why or when to change it |
|---|---|---|
| `apiVersion: apps/v1`, `kind: DaemonSet` | Required | Kubernetes runs one collector per eligible node, including new nodes, rather than a fixed replica count. |
| `metadata.name: aodv2` | Required | The [exporter](../log_export/export_logs.py) looks up this DaemonSet by name to verify pod ownership. |
| `spec.selector.matchLabels` and `template.metadata.labels`: `app.kubernetes.io/name: aodv2` | Required | The selector must match the pod labels. The exporter also uses this label to find collectors. |
| `minReadySeconds: 10` | Tunable | Waits ten seconds after a pod becomes Ready before counting it as available during rollout. The default is zero. Neither verifies that NFS probes are collecting events. |
| `nodeSelector` → `kubernetes.io/os: linux` | Required for Linux support | The collector relies on Linux eBPF, procfs and tracing. Exclude Windows nodes. |
| `nodeSelector` → `kubernetes.io/arch: amd64` | Required for this build | The native tools target x86-64. Keep Arm64 nodes excluded until a compatible image is built and tested. |
| `containers[].name: collector` | Required | The exporter targets this container with `kubectl exec -c collector`. |
| `image: aodv2` | Required | This is the name Kustomize matches. Set the pullable repository and tag in [kustomization.yaml](kustomization.yaml). |
| `imagePullPolicy: Always` | Tunable | Resolves the image on each start. This is already the default for `:latest` on creation; keeping it explicit also applies it to versioned tags. A registry push alone does not restart pods. |
| `terminationGracePeriodSeconds: 120` | Tunable | Allows 30 seconds beyond the packaged unit's 90-second stop timeout for container shutdown. |

The omitted `updateStrategy` defaults to `RollingUpdate` with `maxUnavailable: 1`
and `maxSurge: 0`: replace one collector at a time without starting an extra one.

### 3. Give the collector the node access it needs

| Setting | Necessary? | Why or when to change it |
|---|---|---|
| `hostNetwork: true` | Feature: node networking | The [socket detector](../../src/handlers/SockconnAnomalyHandler.py) reads node TCP tables and [tcpdump](../../src/handlers/TcpdumpCapture.py) observes node traffic. This does not expose every pod's private network namespace. |
| `dnsPolicy: ClusterFirstWithHostNet` | Feature: cluster DNS | Keeps Kubernetes DNS with host networking. Current NFS monitoring does not require cluster names. Omitting it changes resolver behavior to node DNS. |
| `automountServiceAccountToken: false` | Safeguard | The collector does not call the Kubernetes API. Avoid injecting a token; the external exporter uses the operator's kubeconfig. |
| `securityContext.privileged: true` | Keep for the tested setup | The [entrypoint](../image/entrypoint.sh) mounts bpffs before the NFS tools attach to the kernel. Only the privileged profile passed the [one-node check](#one-node-aks-check). It grants much broader access to the node, so restrict who can deploy or exec into the pod. |
| `securityContext.runAsUser: 0` | Required | AOD must run as root (UID 0). |
| `securityContext.readOnlyRootFilesystem: true` | Safeguard | Protects the image filesystem while allowing writes to the designated [volume mounts](#volume-mounts). |
| `env` → `AOD_CONFIG=/etc/aodv2/config.yaml` | Required | Selects the mounted ConfigMap file instead of the controller's image-relative fallback. |
| `env` → `AOD_LOG_STDERR=1` | Feature: `kubectl logs` | Enables a second destination for AOD messages without replacing node syslog. |
| `env` → `NODE_NAME` | Downward API | `spec.nodeName` selects the node override in the [state ConfigMap](state.yaml). |
| `lifecycle.postStart` | Startup | Runs `collector_state.sh startup` alongside the entrypoint. Waits up to 30 seconds for systemd before applying the mounted state. A failed hook triggers a container restart. |
| `readinessProbe` | Rollout check | Requires a running systemd manager and an active service for `running` or an inactive service for `idle`. It does not change the service state. |

Readiness runs in both states, with no initial delay. The probe runs every
10 seconds and may run more often while unready. Five seconds is the timeout
for **one check**, not the interval. Three consecutive failures mark a Ready
pod unready. One success restores readiness. Without a probe, Kubernetes
would not check AOD after startup:
systemd can keep the container running even when AOD has stopped.

`hostPID` and `hostIPC` default to `false`. Neither namespace needs to be
shared. Enabling `hostPID` would also break the [entrypoint's](../image/entrypoint.sh)
PID 1 check. Host networking does not share the node's mount namespace.

For future automatic uploads, verify DNS resolution for the storage endpoint
and configure Azure authentication separately. Blob upload alone does not
require cluster DNS or the default Kubernetes API token.

#### How collectors apply saved state

The [manager](aod_manager.sh) reads the DaemonSet and state ConfigMap and lists
pods. Start and stop also require patching `aodv2-state` and executing commands
in privileged collectors. Restrict these permissions to trusted operators.

The manager saves the request first. A global command replaces all entries
with `default`; a per-node command updates just the named override. The
[manifest](state.yaml) omits `data` so reapplying it preserves live settings.
For startup and readiness, the [collector script](collector_state.sh) reads
the node file, then `default`, then falls back to idle. `default` is reserved
and overrides do not expire.

On each container start, the [postStart hook](https://kubernetes.io/docs/concepts/containers/container-lifecycle-hooks/)
waits for systemd, then applies the mounted state. The hook is part of
container startup, not a callback after readiness. The
[readiness worker](https://github.com/kubernetes/kubernetes/blob/v1.34.0/pkg/kubelet/prober/worker.go#L283-L294)
skips checks until the container is [started](https://github.com/kubernetes/kubernetes/blob/v1.34.0/staging/src/k8s.io/api/core/v1/types.go#L3345-L3354).
For startup failures, inspect
`kubectl --context "$CTX" -n "$NS" describe pod "$POD"` for `FailedPostStartHook`
events. Hook output is not part of `kubectl logs`.

For existing collectors, the manager sends `apply running` or `apply idle`
in parallel. It verifies the service against that request without waiting
for [mounted files to update](https://kubernetes.io/docs/concepts/configuration/configmap/#mounted-configmaps-are-updated-automatically).
Readiness can temporarily disagree until kubelet refreshes the files. Neither
readiness nor a direct ConfigMap edit changes the running service. Serialize
manager commands: the final ConfigMap check can report a conflicting update
but cannot undo an action already sent to a collector.

#### How AOD messages reach `kubectl logs`

[Controller.main](../../src/Controller.py) reads `AOD_LOG_STDERR` at startup.
When set to `1`, [setup_logging](../../src/utils/syslogger.py) adds a Python
handler that writes to standard error (INFO and above by default). In the
systemd image, the [drop-in](../image/container.conf) directs service output
to a private FIFO. The launcher starts a reader that forwards it to the
container's original stderr because systemd resets its inherited streams at boot.
The operator's `kubectl logs` command reads
those records through the Kubernetes API and kubelet; AOD does not call the API.

The same logger still sends WARNING and above to the node's `/dev/log` socket
by default, just as on a VM. A CRITICAL anomaly message goes to both destinations;
an INFO status message normally appears only in the container log. Neither
destination is the diagnostic archive. The `syslogs` quick action separately
**reads** the node's `/var/log/syslog` if present. See
[Detect an anomaly](detect_anomalies.md) for the operator commands.

#### Resource sizing per collector

| Setting | Necessary? | Why or when to change it |
|---|---|---|
| `resources.requests.cpu: 100m` | Tunable | The scheduler accounts for 0.1 CPU per node. This also affects CPU share under contention, not maximum usage. |
| `resources.limits.cpu: 250m` | Tunable safeguard | Caps the collector and its tools at a quarter of one CPU per quota period to protect application workloads. Throttling can delay startup and archive creation. |
| `resources.requests.memory: 128Mi` | Tunable | Scheduling estimate, not a cap. Removing it while keeping the limit can make Kubernetes use the limit as the request. |
| `resources.limits.memory: 512Mi` | Tunable safeguard | Bounds container memory. Exceeding it can cause an OOM kill and interrupt collection. It does not limit node disk usage. |

These are starting values, not measured production requirements. Before
tuning, compare steady usage with peaks during sustained NFS traffic,
concurrent triggers and capture compression. Check restarts and workload
latency, not just whether the pod stays Ready.

#### One-node AKS check

On Ubuntu 24.04 (kernel 6.8, containerd 2.3), we tested the same image as
root with private bpffs, read-only tracefs and temporary output. Both
non-privileged profiles used `RuntimeDefault` seccomp.

| Profile | Result |
|---|---|
| Non-privileged, default capabilities | bpffs mount failed: permission denied. |
| Non-privileged, drop all then add `SYS_ADMIN`, `BPF`, `PERFMON` | bpffs mount reported already mounted or busy. The cause was not established. |
| Privileged | Both NFS tools ran. WRITE and missing-file events produced bundles matching the workload's NFS mount, with all four quick-action logs nonempty. |

Both failures occurred **before** probe attachment. This comparison does not
establish the minimum permissions for eBPF. Admission policies warned about
privilege, root, host networking and capabilities. The test also drew a
warning for omitting a CPU limit; the DaemonSet now sets one. Clusters
enforcing the other policies may still reject the pod.

| Privileged collector | CPU mean / highest 1 s sample | Memory working set mean / highest sample |
|---|---|---|
| Idle (26 s) | 4.4m / 4.9m | 69 / 69 MiB |
| 200 writes with fsync and 200 missing lookups over 20 s | 62m / 72m | 77 / 85 MiB |

The [test profile](../../tests/aks/config.yaml) produced 41 quick bundles
during the load window. Peak cgroup memory was 89.3 MiB with no OOM kills
or restarts. Measurements include the in-container sampler. This short run
did not cover packet capture, trace recording or uploads; it does not
justify lowering the resource settings.

### 4. Tell AOD what to observe and where to write

From [config.yaml](config.yaml):

```yaml
watch_interval_sec: 1
aod_output_dir: /var/lib/aod
# Use the pod path where the DaemonSet mounts the node's /proc/1/mounts read-only.
mounts_path: /reference/node-mounts
```

- The ConfigMap is mounted at `/etc/aodv2`. `AOD_CONFIG` points AOD to the
  file `/etc/aodv2/config.yaml`, not to the Kubernetes API.
- The default NFS rules watch latency, selected errors, and socket changes.
  On a trigger, quick actions collect mounts and logs. `mounts_path` makes the
  snapshot describe the **node's** mounts rather than the collector's.
- Completed archives go under `/var/lib/aod/batches` on the detecting node.
  Cleanup uses the same output root. Collection is node-local.

#### Retention on restart

[SpaceWatcher](../../src/SpaceWatcher.py) checks `/var/lib/aod/batches/aod_*.tar.zst`
immediately at startup. In the [cleanup settings](config.yaml), `cleanup_interval_sec`
is the delay between size checks, not a startup grace period. File age is based
on modification time, so time stopped counts toward `max_log_age_days`. Above
97% of `max_total_log_size_mb`, the oldest bundles are removed until usage is
at or below 85%. Active captures are not part of this budget.

## Volume mounts

Read each mount in [daemonset.yaml](daemonset.yaml) as a pair: `volumes`
defines **where it comes from**; `volumeMounts` defines **where the collector
sees it** and whether it can write there. The `name` connects the two.
For example, the mount table has different paths on the node and in the pod:

```yaml
# volumes: source on this node
- {name: node-mounts, hostPath: {path: /proc/1/mounts, type: File}}
# volumeMounts: destination inside the collector
- {name: node-mounts, mountPath: /reference/node-mounts, readOnly: true}
```

### What the collector sees

This is the filesystem **inside the running collector**, not a copy of the
node's root directory. The labels show where each path comes from.

```text
/  (collector container)
|-- opt/aodv2/                         image: read-only collector software
|   |-- entrypoint.sh                  runs when the container starts
|   |-- lifecycle/collector_state.sh   immutable ConfigMap: startup, readiness and commands
|   `-- src/
|       |-- aod_entry.py               starts AOD
|       `-- bin/                       nfsslower, nfsiosnoop, libringbuf_shim.so
|-- etc/
|   |-- aodv2/config.yaml              ConfigMap: rules AOD reads at startup
|   |-- aodv2-state/                   ConfigMap: default and node overrides
|   `-- machine-id                     node: identity used to read its journal
|-- sys/
|   |-- fs/bpf/                        pod: initially empty; see startup below
|   |   `-- aodrb                      appears when a loader pins the ring
|   `-- kernel/
|       |-- btf/vmlinux                node: read-only kernel type information
|       `-- tracing/                   node: shared tracing controls
|-- dev/log                            node: socket for sending log messages
|-- run/                               pod: systemd runtime and log pipe
|   `-- log/                           node: read-only volatile logs
|-- reference/node-mounts              node: read-only view of /proc/1/mounts
|-- tmp/                               pod: writable scratch space
`-- var/
    |-- log/                           node: persistent logs, when available
    `-- lib/aod/                       node: writable diagnostic output
        |-- batches/                   created as needed for incident bundles
        `-- captures/nfs/              created if an NFS recorder is enabled
```

**When does AOD write to `/tmp`?** There is no `/tmp` write step in the
default NFS collection flow. The launcher and AOD service both start in `/`
inside the container. The pod supplies `/tmp` as writable scratch space
if a tool needs it. On a trigger, the
[log collector](../../src/LogCollector.py) stages quick-action files under
`/var/lib/aod/batches/aod_quick_<batch_id>/` and writes the `.tar.zst` beside
that directory, not in `/tmp`. If enabled, `tcpdump` writes its live capture
under `/var/lib/aod/captures/nfs/`; `trace-cmd` instead records in kernel
memory and extracts to that directory when stopped for a snapshot.

### Configuration, output, and scratch space

| Name | Source | Path in collector | Access | Necessary? |
|---|---|---|---|---|
| `config` | Generated ConfigMap `aodv2-config` (name gets a content hash) | `/etc/aodv2` | Read-only | **Required.** Its `config.yaml` key supplies the file named by `AOD_CONFIG`. |
| `state` | ConfigMap `aodv2-state` | `/etc/aodv2-state` | Read-only | **Required.** Mount the whole directory, not a `subPath`, so kubelet can project changes. |
| `lifecycle` | Generated ConfigMap `aodv2-lifecycle` | `/opt/aodv2/lifecycle` | Read-only | **Required.** The hook, readiness probe and manager invoke the same script via `/bin/sh`. |
| `output` | Node `/var/lib/aod` (`DirectoryOrCreate`) | `/var/lib/aod` | Read-write | **Required.** Kubernetes creates this directory if absent. Recordings and bundles survive pod replacement on the same node, not necessarily node removal. The exporter expects `batches` here. |
| `tmp` | Pod `emptyDir` | `/tmp` | Read-write | **Optional scratch space.** No default NFS action writes here. Check enabled tools before removing it. |
| `runtime` | Memory-backed `emptyDir` | `/run` | Read-write | **Required for systemd.** Keeps the manager socket and service log pipe private to the pod. `/run/log` remains a separate read-only mount. |

### Kernel instrumentation

| Name | Source | Path in collector | Access | Necessary? |
|---|---|---|---|---|
| `pins` | Separate pod `emptyDir` | `/sys/fs/bpf` | Read-write, private | **Required.** The [entrypoint](../image/entrypoint.sh) checks for a private mount, then mounts bpffs so the tools and reader can share `aodrb`. Propagation defaults to `None`. Events live in kernel RAM. |
| `btf` | Node `/sys/kernel/btf` (`Directory`) | `/sys/kernel/btf` | Read-only | **Required by the tested eBPF setup.** Loaders use running kernel and module type information to interpret kernel structures and select hooks. |
| `tracing` | Node `/sys/kernel/tracing` (`Directory`) | `/sys/kernel/tracing` | Read-write | **Feature-dependent access.** NFS probes inspect trace events. The optional [trace-cmd recorder](../../src/handlers/TraceCmdCapture.py) needs write access to control the **shared node tracer**. The mount defaults to writable even when recording is off; test read-only access before restricting it. |

### Node logs and mount inventory

| Name | Source | Path in collector | Access | Necessary? |
|---|---|---|---|---|
| `syslog` | Node `/dev/log` (`Socket`) | `/dev/log` | Read-only mount | **Feature: node logging.** AOD [sends warnings and errors](../../src/utils/syslogger.py) through the socket even on a read-only mount. This is not an input to log bundles. |
| `logs` | Node `/var/log` (`Directory`) | `/var/log` | Read-only | **Feature: persistent logs.** The [syslogs action](../../src/handlers/SysLogsQuickAction.py) reads `/var/log/syslog` if present. `journalctl` can also read `/var/log/journal`. |
| `run-logs` | Node `/run/log` (`Directory`) | `/run/log` | Read-only | **Feature: volatile journals.** Exposes `/run/log/journal` on nodes that keep logs only until reboot. |
| `machine-id` | Node `/etc/machine-id` (`File`) | `/etc/machine-id` | Read-only | **Feature: node journal identification.** Both the journal and [kernel-log](../../src/handlers/DmesgQuickAction.py) actions use `journalctl`. NFS probes do not need this file. |
| `node-mounts` | Node `/proc/1/mounts` (`File`) | `/reference/node-mounts` | Read-only | **Feature: node mount inventory.** The [mounts action](../../src/handlers/MountsQuickAction.py) reads `mounts_path` instead of the pod's `/proc/mounts`. This exposes mount metadata, not share contents. |

**Startup vs. feature use:** Kubernetes checks every declared `hostPath`
before the container starts, even if a related action is disabled. `Directory`,
`File`, and `Socket` paths must already exist with the declared type. Only
`output` uses `DirectoryOrCreate`. A successful mount does not guarantee
there are journal entries, active NFS hooks, or events to collect.

## What happens when a workload makes an NFS request?

**The workload writes to storage, not to AOD.** Here is the vocabulary needed
to follow one write, then the setup that makes it observable.

### Terms used in the diagrams

| Term | Meaning in this example |
|---|---|
| **RPC** (remote procedure call) | A request to run an operation on another machine and get a reply. A WRITE RPC asks the storage server to write data. Linux can buffer writes, so one application `write()` need not equal one RPC. |
| **Node kernel** | The core of Linux on the AKS node. Both pods use this one kernel; it runs the NFS client that sends the RPC. |
| **eBPF** | A Linux facility for running small programs in the kernel. AOD uses it to observe operations without changing the workload. |
| **Probe** | A small observation program. For example, one probe saves the start time of an RPC. |
| **Hook** | The point in kernel execution where a probe runs, such as entry to the function that completes an RPC. |
| **Loader** | A process in the collector pod, such as `nfsslower`, that loads probes into the kernel and attaches them to hooks. |
| **libbpf** | The library the loaders use to work with eBPF programs and maps. |
| **BTF** (BPF Type Format) | A description of how this kernel's data is laid out. The loader reads it when preparing probes. It is not a log of requests. |
| **Map** | A data structure managed by the kernel. For example, one map holds the start time for each RPC being timed. |
| **Ring buffer** | A fixed-size buffer in kernel memory. Probes put event records in it and AOD reads them. `rb` in `aodrb` means ring buffer. |
| **bpffs** (BPF filesystem) | The special filesystem mounted at `/sys/fs/bpf` in the collector so kernel objects can be named. |
| **Pin** | A name such as `/sys/fs/bpf/aodrb` that lets different processes open the same kernel object. It is not a file containing the events. |

**How to read the diagrams:** read down for time and across to see who is
doing the work. An arrow back to the same lane means that work happens
there. The box labeled **One AKS node** groups things on the same VM.

### Diagram 1: collector startup, before any workload request

The workload and NFS server have no part in setup. The first arrow shows
the collector's filesystem being prepared **before any process runs in it**.

```mermaid
sequenceDiagram
    box One AKS node
        participant U as Kubernetes on node<br/>(kubelet and runtime)
        participant K as Node kernel
        participant A as AOD collector pod
    end

    Note over U,A: 1. Prepare a new pod
    U->>A: Mount empty pins volume at /sys/fs/bpf<br/>and separate scratch volume at /tmp
    U->>A: Start /opt/aodv2/entrypoint.sh
    U->>A: Run postStart concurrently; wait for systemd
    A->>K: Mount private BPF filesystem at /sys/fs/bpf
    A->>A: Boot container systemd with slices.target (AOD stopped)
    A->>A: Hook reads the mounted node override or default
    A->>A: If idle, stop AOD and verify inactive
    Note over K,A: The directory is ready. No aodrb pin yet.

    Note over K,A: 2. Only when the effective state is running
    A->>A: Hook runs systemctl start aodv2.service
    A->>A: Run aod_entry.py and check dependencies<br/>Read /etc/aodv2/config.yaml
    A->>A: Start nfsslower, nfsiosnoop and event reader
    A->>K: Loaders read type information via /sys/kernel/btf
    A->>K: Loader requests a ring pinned by name
    K->>K: Allocate 8 MiB in RAM<br/>Expose the pin /sys/fs/bpf/aodrb
    A->>K: Loaders attach probes to kernel hooks<br/>Both use that same ring
    A->>K: Reader opens /sys/fs/bpf/aodrb
    Note over K,A: Ready for events. The pin exists even with no traffic.
```

- **Directory first.** Kubernetes provides the `emptyDir` mount; the
  [entrypoint](../image/entrypoint.sh) does not call `mkdir`. It checks that
  it is PID 1 and the mount is private and not already bpffs, then mounts
  bpffs there. That mount alone does **not** create the ring.
- **Name second.** The [controller](../../src/Controller.py) starts both NFS
  loaders. During loading, `libbpf` asks the kernel to create and pin the
  ring by name, or reuse the compatible ring already pinned there. Neither
  loader is guaranteed to be first. The [event reader](../../src/EventDispatcher.py)
  starts concurrently: it retries opening the pin and need not wait for
  both loaders to finish attaching.
- **Records later.** The pin is a name, not a log file. The first event
  record enters the ring in kernel RAM only when an attached probe observes
  a qualifying event, as in diagram 2.

### Diagram 2: one workload NFSv4.1 WRITE, after setup

The NFS server is outside the node. The workload and the AOD collector are
separate pods on the node; neither pod has its own kernel. **`opt` means
"optional":** run the steps inside that box only if the condition in its
label is true. If the latency rule does not match, AOD keeps monitoring
without collecting a bundle for this write. [Diagram 3](#diagram-3-how-aod-collects-logs)
expands what happens inside that box.

```mermaid
sequenceDiagram
    participant S as NFS server<br/>(off-node)
    box One AKS node
        participant W as Workload pod
        participant K as Node kernel
        participant A as AOD collector pod
        participant D as Node disk
    end

    Note over K,A: Startup complete: probes attached,<br/>reader has opened /sys/fs/bpf/aodrb
    Note over S,K: 1. Handle a workload WRITE
    W->>K: Write to an NFS-mounted file
    K->>K: Start probe saves RPC task timestamp
    K->>S: NFS WRITE RPC
    S-->>K: RPC response
    K->>K: Completion probe measures elapsed time<br/>Submit qualifying metadata to aodrb

    Note over K,D: 2. Evaluate events and collect diagnostics
    A->>K: EventDispatcher polls via native reader
    K-->>A: Event records, not workload file contents
    A->>A: Copy batch to eventQueue<br/>AnomalyWatcher evaluates it
    opt Latency rule matches
        A->>A: Queue action for LogCollector
        A->>K: Example action: read /reference/node-mounts<br/>(node /proc/1/mounts)
        A->>D: Write bundle under /var/lib/aod/batches
    end
```

### Where are the bytes, and who puts them there?

| What the flow uses | Where it lives | Who produces it / who reads it |
|---|---|---|
| Kernel and module types | `/sys/kernel/btf/vmlinux`; `/sys/kernel/btf/<module-name>` when module BTF is available | The kernel build produces BPF Type Format (BTF) metadata describing types and field layouts. The **running kernel** exposes its own metadata through [read-only sysfs entries](https://www.kernel.org/doc/Documentation/ABI/testing/sysfs-kernel-btf), and exposes module metadata as modules load. Kubernetes mounts the directory read-only into the collector. The loader reads it; neither AOD nor Kubernetes writes it. It contains descriptions, not live RPC events. |
| RPC timing map and event ring | **RAM of the AKS node VM**, in pages managed by its Linux kernel. These pages have no ordinary filesystem path. | The kernel allocates the maps when the probes are loaded (or reuses the pinned ring). The probes save timestamps and submit measurements. `/sys/fs/bpf/aodrb` in the pod is a **name for the ring**, not where its event bytes are stored. |
| Python queues | **AOD process memory** in the collector pod; no file path | The dispatcher uses `/opt/aodv2/src/bin/libringbuf_shim.so` to read the ring. It copies records to `eventQueue`; the watcher puts triggered actions on `anomalyActionQueue`. These queues use memory on the same VM but are not the kernel ring. |
| Completed archive | `/var/lib/aod/batches` in the pod **and** on the node, via the `output` host mount | The log collector writes a bundle here after a trigger. This is diagnostic output on disk, unlike the metadata in sysfs or the events in RAM. |

### Step by step

1. **The workload writes to its mounted file.** The application uses the
   file normally. It does not call AOD, and the collector does not need the
   workload's mount.
2. **The node handles the RPC.** The node's NFS client
   sends the WRITE to storage and handles the response. File contents travel
   on this path, not through the collector.
3. **The probes time the client-side operation.** At `nfs4_setup_sequence`,
   the start probe saves a timestamp for the tracked RPC task in a temporary
   kernel map. At `rpc_exit_task`, the completion probe looks up the same
   task and subtracts the start time. This measures **between the two client
   hooks**: neither the full application `write()` time nor server-only latency.
4. **The kernel publishes a record, not a bundle.** If the operation passes
   the loader's minimum latency filter and space is available, the completion
   probe submits metadata such as the command, RPC ID, and elapsed time to
   `aodrb`. This ring buffer has [8 MiB of event capacity](../../src/utils/shared_data.py)
   in **this node's kernel RAM**. Three monitored nodes have three independent
   buffers (24 MiB capacity total), not one cluster queue or a 24 MiB limit on AOD.
5. **The pod reads that specific kernel buffer.** `/sys/fs/bpf/aodrb` is a
   pinned name for the map, not a disk file containing events. Through its
   native reader, the [dispatcher](../../src/EventDispatcher.py) opens that
   pin, polls for records, and copies a batch to `eventQueue` in pod memory.
   So yes, the records come from kernel RAM, but AOD reads the buffer through
   the BPF interface; it does not scan the node's memory.
6. **AOD decides whether the events warrant collection.** The
   [watcher](../../src/AnomalyWatcher.py) takes the batch from `eventQueue`.
   With the [base config](config.yaml), a 60 ms WRITE crosses the 50 ms WRITE
   threshold, but **one such event alone does not trigger a bundle**. The
   [latency rule](../../src/handlers/LatencyAnomalyHandler.py) triggers on ten
   or more events meeting their respective thresholds in the evaluated batch,
   or on a single event taking at least one second.
7. **Only on a trigger: write diagnostics on that node.** The watcher puts
   an action on `anomalyActionQueue`. The [log collector](../../src/LogCollector.py)
   runs the configured quick actions. The mount-list read in the diagram is
   **one example**: `/reference/node-mounts` exposes the node's `/proc/1/mounts`
   to the collector. It reads a list of mounts, not the file the workload wrote.
   Other configured actions collect node logs. The collector writes a
   compressed archive under `/var/lib/aod/batches`. If a long
   recorder was enabled, it also requests a snapshot of the ongoing recording.

This example follows **latency**. `nfsiosnoop` reports **errors** into the
same node-local ring buffer. [Socket-change detection](../../src/handlers/SockconnAnomalyHandler.py)
instead polls the node's TCP connection tables; it does not use this buffer.

## Diagram 3: how AOD collects logs

Start where diagram 2's latency rule matched. **The event is the reason to
collect; it is not the log data.** The watcher passes a request to the log
collector inside the same pod. That collector reads the detecting node's
existing logs and mount list, not the workload's files or container logs.
**Every command below runs inside the AOD collector container.** The
[DaemonSet](daemonset.yaml) mounts node files into that container, so its
commands can read node data without SSH, `kubectl exec`, or a shell on the node.

```mermaid
sequenceDiagram
    box One AKS node
        participant N as Node sources<br/>(logs and mount list)
        participant A as AOD collector pod
        participant D as Node disk<br/>(/var/lib/aod)
    end

    Note over A,D: 1. Select the actions for this trigger
    A->>A: AnomalyWatcher puts the trigger on anomalyActionQueue
    A->>A: LogCollector takes it and selects the configured actions
    opt An NFS recorder is configured (off by default)
        A->>A: Request a snapshot of the ongoing capture<br/>Continue without waiting for it
    end

    Note over N,D: 2. Run the quick actions
    A->>D: Create staging directory<br/>/var/lib/aod/batches/aod_quick_ID/
    A->>N: mounts: Python reads /reference/node-mounts<br/>(node /proc/1/mounts)
    A->>N: journalctl: run journalctl on node journals<br/>in /var/log/journal or /run/log/journal
    A->>N: dmesg: run journalctl -k on the same journal
    A->>N: syslogs: run tail -n100 on /var/log/syslog
    A->>D: Write each action's output in the staging directory

    Note over A,D: 3. Package the results
    A->>D: Write compressed archive beside the directory<br/>aod_quick_ID.tar.zst
    A->>D: Remove the staging directory
```

In the diagram, `ID` stands for the trigger timestamp, protocol and anomaly
type, for example `<timestamp>_nfs_latency`. A **quick action** reads a
source when the trigger fires. The [base configuration](config.yaml) selects
the same four actions for latency, error and socket-change triggers. AOD
schedules the actions together; the arrows list the reads, not a required order.

| Quick-action handler | How it collects inside the container | Which node resource it accesses | Output file |
|---|---|---|---|
| [mounts](../../src/handlers/MountsQuickAction.py) | AOD's Python process calls `Path.read_bytes()` on `/reference/node-mounts`. It does **not** launch `cat` or `mount`. | The node's `/proc/1/mounts`, exposed at that pod path: a list of mounts, not the contents of the shares. | `mounts.log` |
| [journalctl](../../src/handlers/JournalctlQuickAction.py) | Starts `journalctl --since "300 seconds ago"` to read the last five minutes of system journal entries. | Node journal files under `/var/log/journal` (persistent) or `/run/log/journal` (volatile), as available. The node's `/etc/machine-id` is also mounted for journal identification. | `journalctl.log` |
| [dmesg](../../src/handlers/DmesgQuickAction.py) | Starts `journalctl -k --since "300 seconds ago"`. `-k` selects kernel messages; AOD does **not** execute `dmesg`. | The same mounted node journals under `/var/log/journal` or `/run/log/journal`, not `/dev/kmsg`. | `dmesg.log` |
| [syslogs](../../src/handlers/SysLogsQuickAction.py) | Starts `tail -n100 /var/log/syslog` to read the last 100 lines. | The node's `/var/log/syslog`, visible at the same path via the `/var/log` mount. It does **not** read the `/dev/log` socket. | `syslogs.log` |

For the three command-based handlers, the [quick-action runner](../../src/base/QuickAction.py)
starts the executable directly (no shell), captures its standard output,
and writes it to the named file only if there are bytes to write. For example,
if the node has no `/var/log/syslog`, there is no `syslogs.log` in the archive.

The [log collector](../../src/LogCollector.py) writes the quick-action
archive under `/var/lib/aod/batches` on **this node**. The two optional
recorders work differently: AOD starts the selected recorder **before** a
trigger and requests a snapshot **at** the trigger. Neither is enabled by
default; the NFS configuration allows one at a time.

| Recorder | What runs inside the container | Which node resource it accesses |
|---|---|---|
| [tcpdump](../../src/handlers/TcpdumpCapture.py) | Runs `tcpdump` with the configured capture options, `-w /var/lib/aod/captures/nfs/cap.pcap` and the filter `port 2049`. On a snapshot, AOD stops the process and packages its capture files. | Live packets on the node network, not an existing log file. The pod shares the node network; the default interface is `any`. |
| [trace-cmd](../../src/handlers/TraceCmdCapture.py) | Runs `trace-cmd reset`, then `trace-cmd start` with the configured events. On a snapshot it runs `stop`, `extract -o /var/lib/aod/captures/nfs/cap.dat`, then `reset`, all via `trace-cmd`. | The node's tracing controls and kernel trace buffers via the writable `/sys/kernel/tracing` mount. The reset affects the node's shared tracer, not just the pod. |

If capture data is available, the [recorder](../../src/base/LongCapture.py)
can write a separate `aod_capture_ID.tar.zst` beside the quick-action
archive. Neither path uploads anything.
