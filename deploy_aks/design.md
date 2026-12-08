# Design: node-local NFS diagnostics on AKS

## Decision and scope

Run one AOD collector on each eligible Linux/amd64 node using a
[DaemonSet](daemonset.yaml). The goal is to diagnose NFSv4.1 operations from
workloads on that node, without changing application pods, mounting their
shares in the collector, or installing AOD as a node service. SMB monitoring,
arbitrary remote command execution and storage-account upload are out of scope.

The node and its pods share a kernel. NFS tracepoints therefore let the
containerized loaders observe a separate workload's NFS operations. Privilege
permits attachment, but does **not** give the collector the node's mount table
or TCP view. Use explicit mounts and the host network for those inputs.
Entering the host mount or PID namespace via `nsenter`, or installing and
supervising AOD with node systemd, adds host coupling without supplying any
additional input needed by the tested handlers.

## What happens on one node

1. A workload uses its NFS mount. `nfsslower` and `nfsiosnoop` attach to the
   node kernel; the [dispatcher](../src/EventDispatcher.py) reads their ring
   buffer. Separately, the socket handler samples established TCP endpoints
   with remote port 2049; it does not need an NFS request to detect a change.
2. The [watcher](../src/AnomalyWatcher.py) evaluates the configured triggers.
   On detection the [collector](../src/LogCollector.py) runs that trigger's
   quick actions. If enabled, it also requests a snapshot from the node's one
   recorder for NFS (`tcpdump` **or** `trace-cmd`, not both).
3. Quick-action and capture archives land under `/var/lib/aod/batches` on
   **the detecting node**. An operator uses the [exporter](export_logs.py) to
   copy retained archives by UTC window and optionally by node to a trusted
   workstation. There is no central collector or automatic upload. Daemon
   status in `kubectl logs` is separate from these diagnostic archives.

## Host access and isolation

| Input or output | How it reaches AOD | Why |
|---|---|---|
| Kernel BTF and NFS tracepoints | `/sys/kernel/btf` read-only, node tracefs at `/sys/kernel/tracing` | `nfsslower` and `nfsiosnoop` need kernel support and active NFS hooks; AOD doesn't load filesystem modules or create a share. |
| BPF map pins | Private emptyDir at `/sys/fs/bpf`, propagation `None`; [entrypoint](entrypoint.sh) mounts **filesystem type `bpf`** over it | Both loaders and the [dispatcher](../src/EventDispatcher.py) share `/sys/fs/bpf/aodrb` in this pod. A plain directory cannot hold BPF pins. No host bpffs bind is needed. |
| TCP table and packets | `hostNetwork: true`, host-network DNS policy | [Socket detection](../src/handlers/SockconnAnomalyHandler.py) and [packet recording](../src/handlers/TcpdumpCapture.py) need the node network, not the collector's private sockets. This is not a view of every isolated pod network interface. |
| Node mount table | Host `/proc/1/mounts` mounted read-only at `/reference/node-mounts`; `mounts_path` in the AOD config selects this pod path | [Mount collection](../src/handlers/MountsQuickAction.py) reads a live node view **when an event fires**, including later kubelet mounts. Builds that hard-code `/proc/mounts` capture the pod's table instead. |
| Node kernel journal, journal and syslog | `/var/log`, `/run/log`, `/etc/machine-id` read-only | Quick actions read node logs into diagnostic bundles. The kernel-log action uses `journalctl -k`; syslog file availability depends on the node image. |
| Collector status | stderr and the node's `/dev/log` socket | `kubectl logs` shows stderr. The read-only socket mount also lets AOD send warnings and errors to node syslog. |
| Optional kernel tracing | Host tracefs **writable**; trace-cmd in the image | [TraceCmdCapture](../src/handlers/TraceCmdCapture.py) changes shared tracing state, including reset. It is not private like the BPF pins. If prohibited, keep the recorder disabled and make the tracefs volume mount read-only. |
| Diagnostic data | Dedicated hostPath `/var/lib/aod`, restrictive creation umask | [LogCollector](../src/LogCollector.py) writes bundles; [SpaceWatcher](../src/SpaceWatcher.py) enforces age/size retention. Pod replacement is not node backup. |

The root filesystem is read-only. The pod needs neither a Kubernetes API
token nor host PID/IPC, full host root, debugfs tree, host executables,
host Python libraries, customer PVC mounts or cloud credentials. A privileged
pod is nevertheless a node trust boundary, **not** a tenant sandbox.
Restrict who can change the DaemonSet or ConfigMap, exec into a collector,
or retrieve archives: node-wide logs and captures may include other workloads.

## Deployment and failure boundaries

- **Image vs. config:** The [image](Dockerfile) contains the Python runtime,
  loaders and native dependencies. The [base](kustomization.yaml) pins an
  image digest; the kubelet needs pull access to the approved registry.
  Thresholds, actions and retention live in the [config](config.yaml).
  Kustomize changes the ConfigMap name when its contents change, rolling the
  collectors without rebuilding the image. Never run two AOD collectors on
  the same node.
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
| Collector syslog delivery | The standalone probe passed on node A. All three collectors were Ready with the socket mount; a matching node-journal record, not readiness, is the delivery check on each node. |

The separate [pod-replacement acceptance check](../tests/aks/README.md)
remains open: retrieve the same archives after replacing a collector on its
node, then verify the replacement collects a fresh event. Before broader
rollout, confirm the approved image and privileges, kernel/logging support
and resource budgets on the target pools. If off-node upload is required,
design its identity, destination and data-handling policy separately. See the
[operations guide](README.md) for install, export and removal.
