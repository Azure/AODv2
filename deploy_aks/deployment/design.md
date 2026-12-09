# Design: running one AOD collector per AKS node

The [image](../image/design.md) defines **what runs**. The three deployment
YAMLs define **where it runs**, **what it sees**, and **when it collects**.
For installation, see the [customer quickstart](README.md).

**Protocol scope:** The DaemonSet, image pull policy, and ConfigMap delivery
do not depend on NFS. The current AKS image and config target NFS; the WRITE
diagram below is a worked NFS example. A future SMB profile could use the
same deployment pattern, but would need its own tools, rules, and validation
of node access and collection.

```mermaid
flowchart LR
    YAML["Three YAML files"] --> Render["kubectl apply -k"]
    Render --> DS["DaemonSet"]
    Render --> CM["ConfigMap"]
    DS -->|one per eligible node| Pod["AOD collector pod"]
    CM -->|config file| Pod
    Pod -->|on a configured trigger| Disk["Bundles on that node"]
```

### 1. Turn a local config file into a file each pod can read

From [kustomization.yaml](kustomization.yaml):

```yaml
resources:
  - daemonset.yaml
configMapGenerator:
  - name: aodv2-config
    files:
      - config.yaml
```

- `resources` includes the DaemonSet. `configMapGenerator` puts the local
  YAML text into a ConfigMap under the key `config.yaml`.
- Kustomize adds a content hash to the ConfigMap name and updates the
  DaemonSet reference. Applying a changed config therefore changes the pod
  template. AOD reads the mounted file on startup; no image rebuild is needed.
- The `images` section replaces the short `aodv2` name with the configured
  registry repository and `:latest`. Deploying does not build an image.

### 2. Place one collector on each eligible node

From [daemonset.yaml](daemonset.yaml), inside the pod template:

```yaml
nodeSelector:
  kubernetes.io/os: linux
  kubernetes.io/arch: amd64
```

- A DaemonSet targets nodes rather than a fixed replica count. A new matching,
  schedulable node gets a collector without a separate install.
- `imagePullPolicy: Always` resolves the collector's `:latest` tag on each
  container start. A registry push alone does not change the pod template.
- `RollingUpdate` with `maxUnavailable: 1` and `maxSurge: 0` replaces collectors
  one at a time without scheduling a second collector ahead of the old one.

### 3. Give the collector the node access it needs

```yaml
securityContext:
  privileged: true
  runAsUser: 0
  readOnlyRootFilesystem: true
```

- The collector runs as trusted root in the pod. It shares the node network
  for socket monitoring and packet capture, not the host PID or IPC namespace.
  It does not need a Kubernetes service-account token or the workload's PVC.
- The image's root filesystem stays read-only. The [volume mounts](#volume-mounts)
  provide the writable paths and node resources the collector actually uses.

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
|   `-- src/
|       |-- aod_entry.py               starts AOD
|       `-- bin/                       nfsslower, nfsiosnoop, libringbuf_shim.so
|-- etc/
|   |-- aodv2/config.yaml              ConfigMap: rules AOD reads at startup
|   `-- machine-id                     node: identity used to read its journal
|-- sys/
|   |-- fs/bpf/                        pod: initially empty; see startup below
|   |   `-- aodrb                      appears when a loader pins the ring
|   `-- kernel/
|       |-- btf/vmlinux                node: read-only kernel type information
|       `-- tracing/                   node: shared tracing controls
|-- dev/log                            node: socket for sending log messages
|-- run/log/                           node: volatile logs
|-- reference/node-mounts              node: read-only view of /proc/1/mounts
|-- tmp/                               pod: writable working directory
`-- var/
    |-- log/                           node: persistent logs, when available
    `-- lib/aod/                       node: writable diagnostic output
        |-- batches/                   created as needed for incident bundles
        `-- captures/nfs/              created if an NFS recorder is enabled
```

**When does AOD write to `/tmp`?** There is no `/tmp` write step in the
default NFS collection flow. The [image](../image/Dockerfile) *starts* in
`/tmp`; a working directory is not an output destination. The pod supplies
it as writable scratch space if a tool needs it. On a trigger, the
[log collector](../../src/LogCollector.py) stages quick-action files under
`/var/lib/aod/batches/aod_quick_<batch_id>/` and writes the `.tar.zst` beside
that directory, not in `/tmp`. If enabled, `tcpdump` writes its live capture
under `/var/lib/aod/captures/nfs/`; `trace-cmd` instead records in kernel
memory and extracts to that directory when stopped for a snapshot.

### Configuration, output, and scratch space

| Name | Source | Path in collector | Access | Why AOD needs it |
|---|---|---|---|---|
| `config` | Generated ConfigMap `aodv2-config` (name gets a content hash) | `/etc/aodv2` | Read-only | Its `config.yaml` key becomes `/etc/aodv2/config.yaml`, the file named by `AOD_CONFIG`. This delivers the cluster's rules without baking them into the image. |
| `output` | Node `/var/lib/aod` (`DirectoryOrCreate`) | `/var/lib/aod` | Read-write | AOD writes active recordings and diagnostic bundles here. Kubernetes creates the directory if absent. Bundles survive replacement of the pod **on that node**, but can be lost when the node is removed. |
| `tmp` | Pod `emptyDir` | `/tmp` | Read-write | Gives tools writable scratch space in the image's initial working directory despite the read-only root. It lasts for the life of the pod; it is **not** where AOD keeps incident bundles. |

### Kernel instrumentation

| Name | Source | Path in collector | Access | Why AOD needs it |
|---|---|---|---|---|
| `pins` | Separate pod `emptyDir` | `/sys/fs/bpf` | Read-write, private | The [entrypoint](../image/entrypoint.sh) mounts a BPF filesystem here so loaders and the reader can open the same map by name (`aodrb`). `mountPropagation: None` keeps this mount off the host. The pin names the buffer; its **events live in kernel RAM**, not in the directory. |
| `btf` | Node `/sys/kernel/btf` (`Directory`) | `/sys/kernel/btf` | Read-only | Supplies type information for the **running node kernel** and its available modules. The eBPF loaders use it to interpret kernel structures and select compatible hooks. |
| `tracing` | Node `/sys/kernel/tracing` (`Directory`) | `/sys/kernel/tracing` | Read-write | Exposes the node's trace events. Write access lets the optional [trace-cmd recorder](../../src/handlers/TraceCmdCapture.py) start, stop, extract, and reset the **shared node tracer**. Unlike `pins`, this is not private. The manifest mounts it writable even when recording is off. |

### Node logs and mount inventory

| Name | Source | Path in collector | Access | Why AOD needs it |
|---|---|---|---|---|
| `syslog` | Node `/dev/log` (`Socket`) | `/dev/log` | Read-only mount | AOD **sends its own warnings and errors** to the node's syslog service. A read-only mount still permits sending messages through the socket. This is not how AOD reads logs for a bundle. |
| `logs` | Node `/var/log` (`Directory`) | `/var/log` | Read-only | The [syslogs action](../../src/handlers/SysLogsQuickAction.py) reads `/var/log/syslog` here if present. `journalctl` can also read persistent journal files under `/var/log/journal` on nodes that keep them. |
| `run-logs` | Node `/run/log` (`Directory`) | `/run/log` | Read-only | Exposes volatile journal files under `/run/log/journal`. Mounting `/var/log` alone would miss journal entries on nodes that keep them only until reboot. |
| `machine-id` | Node `/etc/machine-id` (`File`) | `/etc/machine-id` | Read-only | Gives `journalctl` the node's machine identity when opening its journals. Both the journal action and the [kernel-log action](../../src/handlers/DmesgQuickAction.py) use `journalctl`. The ID is not a log itself. |
| `node-mounts` | Node `/proc/1/mounts` (`File`) | `/reference/node-mounts` | Read-only | The [mounts action](../../src/handlers/MountsQuickAction.py) reads the path selected by `mounts_path` to capture the **node's** mount list. Reading the pod's `/proc/mounts` would give a different view. This exposes mount metadata, not files on the customer's share. |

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
    A->>K: Mount private BPF filesystem at /sys/fs/bpf
    Note over K,A: The directory is ready. No aodrb pin yet.

    Note over K,A: 2. Start observation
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
