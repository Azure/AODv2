# AOD diagnostics on AKS

Run one privileged AOD collector per eligible Linux/amd64 node. The current
profile observes NFSv4.1 activity from other pods; it does not install a node service, mount
customer shares, generate traffic or upload diagnostics. See the
[AKS design and validation results](design.md).

**Customers:** Follow the [AKS install quickstart](deployment/README.md)
using the deployment folder supplied by your AOD maintainer. No repo clone is needed.

## Prepare the image (maintainer)

Follow the [developer runbook](image/README.md) to prepare the native tools,
build and publish the image, and share `REGISTRY/aodv2:latest`. The
[image design](image/design.md) shows what gets packaged and checked.

## Install and configure (cluster administrator)

Before sharing the deployment folder, set the image registry in
[kustomization.yaml](deployment/kustomization.yaml), confirm the target nodes in
[daemonset.yaml](deployment/daemonset.yaml), and set retention in
[config.yaml](deployment/config.yaml). Give the customer the prepared `deployment/`
folder and point them to the [quickstart](deployment/README.md) inside it.

### NFS collection settings

The supplied config starts with the tested NFS settings: a one-second watch
interval and latency thresholds of 20 ms (50 ms for writes). Its 0.5 MiB
bundle budget is for testing: increase it before relying on manual incident
export. The AKS config also enables socket-change detection and lists the
quick actions explicitly for each trigger. Node mount snapshots require an AOD
build that honors `mounts_path`. The config sets it to `/reference/node-mounts`,
where the DaemonSet mounts the node's `/proc/1/mounts` read-only. Builds that
read only `/proc/mounts` capture the pod's mount table. Long recordings are off initially. Uncomment
**one** recorder under `latency.actions`; AOD shares it across the NFS triggers:

| Selection | Node effect |
|---|---|
| `tcpdump` | Rotating packet files, NFS port 2049, on the node network. Keep both `-C` and `-W`; `-s` limits bytes per packet but does not guarantee payload redaction. |
| `trace-cmd` | Records the configured kernel events into per-CPU buffers. AOD starts, stops, extracts and **resets the node's default tracer**. Coordinate exclusive use first. Tracefs is writable in the shipped DaemonSet even when the recorder is off. |

These are alternatives, not additive: AOD builds one recorder per protocol.
Neither switch disables the NFS eBPF detectors. If `trace-cmd` exhausts its
startup attempts before the configured events exist, restart the collector on
that node after NFS is active; loader retry is separate from recorder retry.

## Retrieve an incident (no upload)

Record the **UTC incident window**, cluster/context and affected node(s).
From a trusted workstation with Python 3, kubectl, GNU tar and zstd, export into a **new**
directory on protected local storage. The operator needs `get daemonsets`,
`list/get pods` and `create pods/exec` in this namespace. Exec into a privileged
collector is powerful access; do not grant it as a general read-only viewer role.

```sh
python3 deploy_aks/export_logs.py --namespace aod-system \
  --start 2026-04-01T10:00:00Z --end 2026-04-01T10:15:00Z \
  --output ./incident-001
# Add --node NODE_NAME to select one node.
```

The result is `incident-001/<node-name>/aod_{quick,capture}_*.tar.zst`.
Selection uses the AOD detection timestamp, start inclusive and end exclusive;
leave margin around the issue for detection and wait for bundling to finish.
The exporter checks the local copy's size, compressed frame and tar structure
before giving it its final name; AOD may still be writing a listed filename.
A node reporting `0` had no *retained, completed* archives in that window
at listing time. An unavailable collector, retention race or transfer error
is a failure, not zero matches: the command exits nonzero and keeps only
successfully copied archives. Retry into a new directory. Export covers
currently scheduled collectors, not nodes that have left the cluster.

Review the bundles locally (e.g. `tar --zstd -tf ARCHIVE` lists members).
They can contain node-wide logs, mount paths, addresses and workload data
from multiple tenants. Submit only the relevant, approved data through your
support channel. `kubectl logs` is collector status, **not** the bundles.
No storage account, credentials, or upload service is required.

## Retention and removal

`/var/lib/aod/batches` on **each node** holds compressed bundles, including
those still being written.
`captures` holds active recorder files. Retention applies to completed
bundles, not a hard quota on temporary data; allow headroom and monitor node
disk. An ungraceful exit can leave incomplete staging data. Pod replacement
on the **same node** preserves bundles, but node reimage, scale-in or retention
can destroy them. Export early.

Export first; then run the following from the **same deployment folder**, with
the same YAMLs, context, and namespace used to deploy. If you're in a new
terminal, set `CTX` and `NS` again as in the [install quickstart](deployment/README.md).

```sh
kubectl --context "$CTX" -n "$NS" delete -k .
```

Old generated ConfigMaps from prior updates can
be removed after confirming they are no longer referenced or needed for
rollback. Uninstall does not erase the node directory; arrange deletion
through your node-data retention process. Do not delete the workload PVC.

For rollout validation see the [two-node acceptance test](../tests/aks/README.md).
