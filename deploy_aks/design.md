# Design: node-local AOD diagnostics on AKS

## High-level design

**Problem:** When a storage request is slow or fails, we need diagnostics
from the node that handled it, without modifying the application or
requiring it to reproduce the problem on demand. The current implementation
and validation cover NFSv4.1; SMB is a possible future AKS profile.

**Decision:** Run AOD in a privileged collector pod, not as a service installed
on the node. A [DaemonSet](deployment/daemonset.yaml) places one collector on each eligible
Linux/amd64 node, including new nodes as the pool grows. One cluster-wide pod
would miss requests handled by other nodes' kernels. One collector per
application is unnecessary: pods on the same node share its kernel.

```text
On each selected AKS node

Workload pod ---> Node kernel: NFS client <------> NFS storage server
                            |
                      eBPF observations (not file contents)
                            v
                  Ring buffer in kernel RAM
                            |
                            v
                  AOD collector pod: apply rules
                            | on an anomaly
                            v
                  Bundles on node disk
```

The collector loads the probes; the probes run in the **node kernel**. NFS
file data does not pass through AOD, and the collector does not need the
workload's share mounted. Each node has **8 MiB of ring-buffer capacity**:
**24 MiB across three monitored nodes**, not the total memory used by AOD.

### Decisions for review

- **Node access:** Use the host network and selected host mounts. Privilege
  permits probe attachment but does not give the pod the node's mount table
  or network view. The tested handlers did not require host PID/IPC, entry
  into the host mount namespace, or a host installation. The trade-off is
  that a trusted, privileged collector can observe other workloads on its node.
- **Node-local storage:** Keep bundles on the detecting node. This needs no
  cloud credentials but risks losing evidence on node removal. Remote command
  execution and storage-account upload are out of scope.

## Implementation details

### From detection to a bundle

1. At startup, the collector attaches `nfsslower` (request duration) and
   `nfsiosnoop` (errors) to the node kernel. When a matching NFS operation
   occurs, the probe emits an event. The [dispatcher](../src/EventDispatcher.py)
   drains the shared ring buffer into a Python queue inside the collector.
   The socket handler takes a separate path: it polls established TCP
   connections to remote port 2049 for changes.
2. The [watcher](../src/AnomalyWatcher.py) evaluates the configured triggers.
   On detection the [collector](../src/LogCollector.py) runs that trigger's
   quick actions. If enabled, it also requests a snapshot from the node's one
   recorder for NFS (`tcpdump` **or** `trace-cmd`, not both).
3. Quick-action and capture archives land under `/var/lib/aod/batches` on
   **the detecting node**. An operator uses the [exporter](log_export/export_logs.py) to
   copy retained archives, optionally filtered by UTC window and node, to a trusted
   workstation. There is no central collector or automatic upload. Daemon
   status in `kubectl logs` is separate from these diagnostic archives.
   See [how stderr and syslog differ](deployment/design.md#how-aod-messages-reach-kubectl-logs)
   and [how to check for anomalies](deployment/detect_anomalies.md).

### Ring-buffer memory

Each monitored node has one ring buffer in kernel memory, shared by
`nfsslower` and `nfsiosnoop`. Its [event capacity](../src/utils/shared_data.py)
is 2,048 x 4,096 bytes = **8 MiB per node**. The three-node lab therefore has
**24 MiB of ring-buffer capacity** across three independent buffers, not one
cluster-wide queue. This is not AOD's total memory usage: kernel bookkeeping,
other BPF maps, and the collector's own buffers and queues use additional RAM.

### Host access and isolation

| Input or output | How it reaches AOD | Why |
|---|---|---|
| Kernel BTF and NFS tracepoints | `/sys/kernel/btf` read-only, node tracefs at `/sys/kernel/tracing` | `nfsslower` and `nfsiosnoop` need kernel support and active NFS hooks; AOD doesn't load filesystem modules or create a share. |
| BPF map pins | Private emptyDir at `/sys/fs/bpf`, propagation `None`; [entrypoint](image/entrypoint.sh) mounts **filesystem type `bpf`** over it | Both loaders and the [dispatcher](../src/EventDispatcher.py) share `/sys/fs/bpf/aodrb` in this pod. A plain directory cannot hold BPF pins. No host bpffs bind is needed. |
| TCP table and packets | `hostNetwork: true`, host-network DNS policy | [Socket detection](../src/handlers/SockconnAnomalyHandler.py) and [packet recording](../src/handlers/TcpdumpCapture.py) need the node network, not the collector's private sockets. This is not a view of every isolated pod network interface. |
| Node mount table | Host `/proc/1/mounts` mounted read-only at `/reference/node-mounts`; `mounts_path` in the AOD config selects this pod path | [Mount collection](../src/handlers/MountsQuickAction.py) reads a live node view **when an event fires**, including later kubelet mounts. Builds that hard-code `/proc/mounts` capture the pod's table instead. |
| Node kernel journal, journal and syslog | `/var/log`, `/run/log`, `/etc/machine-id` read-only | Quick actions read node logs into diagnostic bundles. The kernel-log action uses `journalctl -k`; syslog file availability depends on the node image. |
| Collector status | stderr and the node's `/dev/log` socket | `kubectl logs` shows stderr. The read-only socket mount also lets AOD send warnings and errors to node syslog. |
| Kernel tracing | Host tracefs **writable**; `trace-cmd` installed in the Ubuntu collector | Keep [TraceCmdCapture](../src/handlers/TraceCmdCapture.py) disabled. It changes shared tracing state, including reset. It is not private like the BPF pins. |
| Diagnostic data | Dedicated hostPath `/var/lib/aod`, restrictive creation umask | [LogCollector](../src/LogCollector.py) writes bundles; [SpaceWatcher](../src/SpaceWatcher.py) enforces age/size retention. Pod replacement is not node backup. |

The root filesystem is read-only. The pod needs neither a Kubernetes API
token nor host PID/IPC, full host root, debugfs tree, host executables,
host Python libraries, customer PVC mounts or cloud credentials. A privileged
pod is nevertheless a node trust boundary, **not** a tenant sandbox.
Restrict who can change the DaemonSet or its ConfigMaps, exec into a collector,
or retrieve archives: node-wide logs and captures may include other workloads.

### Deployment and failure boundaries

- **Image vs. config:** The [image](image/Dockerfile) contains the Python runtime,
  loaders and native dependencies. Set the [image tag](deployment/kustomization.yaml)
  to the published build. Each collector resolves the tag at startup; publishing a new
  build does not restart existing pods. The kubelet needs registry pull access.
  Thresholds, actions and retention live in the [config](deployment/config.yaml).
  Kustomize changes the ConfigMap name when its contents change, rolling the
  collectors without rebuilding the image. Never run two AOD collectors on
  the same node.
- **Collection state:** The [manager](deployment/README.md#start-and-stop-collection) changes
  `aodv2-state` independently of the monitoring config. It applies the
  default or a per-node override to running collectors without a rollout.
  On each container start, the DaemonSet's `postStart` hook applies that
  state after the image boots systemd idle.
- **Readiness vs. coverage:** A Ready pod proves neither eBPF attachment nor
  data collection. NFS hooks may not yet be present until a workload mounts
  NFS. Verify with a workload event and inspect the resulting bundle. A
  missing `/dev/log` socket blocks pod startup; a successful socket mount
  alone does not prove a warning reached the node's logging service.
- **Retention vs. durability:** `hostPath` is intended to preserve bundles
  through pod replacement on the same node, not node reimage or scale-in.
  SpaceWatcher prunes matching archives by age and size; its budget is not
  a filesystem quota. Export before retention or node removal.

## Validation and remaining work

Results from the three-node NFSv4.1 lab are scoped to the tested node image:

| What was checked | Evidence and extent |
|---|---|
| Latency, error; `mounts`, `journalctl`, `dmesg`, `syslogs` | Writes and failed lookups on all three nodes produced time-correlated bundles. Mount snapshots matched the writer's pod UID and NFS PV; log contents were checked against node sources. |
| `tcpdump`, `trace-cmd` | Tested separately on all three nodes. Decoded captures contained port-2049 traffic in the operation window; decoded NFS trace events showed the failed lookup. |
| `sockconn` | On node A, opening and closing one controlled connection produced the two expected deltas and two mount bundles. |
| SpaceWatcher | On node A, the image's worker pruned the expired and oldest test files in an isolated directory; live retention settings were unchanged. |
| Collector syslog delivery | In the three-node NFS rotation, each collector's 105 detection messages in `kubectl logs` also appeared in its node journal. This checks the `/dev/log` path, not whether every node writes a text syslog file. |

**Before broader rollout:**

- For `trace-cmd`, verify the node's tracer after termination as well as
  during collection. In the lab, an interrupted startup left NFS and RPC
  events enabled after pod deletion. A later graceful shutdown disabled
  the events but left the per-CPU buffer size changed. Pod removal alone
  does not guarantee restoration of shared tracing state.
- Complete the [pod-replacement check](../tests/aks/README.md): retrieve the
  same archives after replacing a collector on its node, then collect a fresh
  event.
- Measure application latency, collector resource use and node disk usage
  under representative load. The lab established functional coverage, not a
  latency overhead or production memory limit.
- Confirm registry approval, privileges, and kernel/logging support for the
  intended node pools. See the [operations guide](README.md) for installation,
  export and removal.
