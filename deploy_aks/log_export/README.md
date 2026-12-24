# Collect AOD bundles from AKS with kubectl

Run [export_logs.py](export_logs.py) on your Linux workstation to copy bundles
that AOD has already collected. It reads `/var/lib/aod/batches` through the
collector pod on each selected node. It does not collect new diagnostics,
delete the originals, or upload anything. `kubectl logs` shows collector
status, not these bundles.

Keep [list_bundles.py](list_bundles.py) beside the exporter. The exporter
streams this helper to Python in each collector using `kubectl exec -i`;
it does not install a file in the pod or require an image rebuild.

### 1. Confirm the cluster and namespace

Get the `log_export/` folder from your maintainer and open a terminal **inside
it**. No repository clone is required. You need Python 3.8 or later, `kubectl`,
GNU tar with zstd support, and `zstd` on your workstation. Use an account
authorized to get the `aodv2` DaemonSet, list/get pods, and exec into its
privileged collectors in the deployment namespace.

```sh
kubectl config get-contexts -o name
CTX="YOUR_DEPLOYMENT_CONTEXT"
NS="YOUR_DEPLOYMENT_NAMESPACE"
```

Choose the context used to deploy AOD. Passing `--context` to the exporter
targets that context for every kubectl command without changing your
kubeconfig. If you omit it, kubectl uses its current context.

### 2. Choose a local output directory

Set `OUTPUT_DIR` to a protected local directory. **If it already exists,
skip the `mkdir` command.**

```sh
OUTPUT_DIR="$HOME/aod-logs"
mkdir -p -m 700 "$OUTPUT_DIR"
```

### 3. Export all bundles or choose a time window

Run **one** of the blocks below for each export, including retries. The shell
uses the current UTC time to name the subdirectory. The exporter creates it
and refuses to reuse an existing one, so don't create `EXPORT_DIR` yourself.

**Export all retained bundles and review them locally.** Omit both `--start`
and `--end` to copy every completed AOD bundle still available on the selected
nodes. By default this covers all running collectors, so check local disk
space before a large export.

```sh
EXPORT_DIR="$OUTPUT_DIR/$(date -u +%Y-%m-%d_%H-%M-%S)"
python3 export_logs.py --context "$CTX" --namespace "$NS" \
  --output "$EXPORT_DIR"
```

**Filter by UTC detection time.** Use `--start` for bundles detected at or
after a time, `--end` for bundles detected before a time, or both for a
specific window. The filter does not use the file's modification time.

```sh
EXPORT_DIR="$OUTPUT_DIR/$(date -u +%Y-%m-%d_%H-%M-%S)"
python3 export_logs.py --context "$CTX" --namespace "$NS" \
  --start 2026-04-01T10:00:00Z --end 2026-04-01T10:15:00Z \
  --output "$EXPORT_DIR"
```

**Not sure when the incident happened?** To narrow the export, first
[check the collector logs for anomaly detections](../deployment/detect_anomalies.md).
Use the UTC detection time to choose your window and confirm collection
finished before exporting.

Both options accept NFS, SMB, I/O, and full-system AOD bundles, depending
on what the collector is configured to collect.

Omit the node option to check all currently scheduled collectors. To restrict
the same command, add `--node node-a` or `--nodes node-a node-b`. Use Kubernetes
node names, not pod names. In Bash you can also set `NODES=(node-a node-b)` and
pass `--nodes "${NODES[@]}"`. A repeated name is checked once. If a requested
node has no usable collector, the exporter reports the skip and continues
with the available collectors. It does not check the DaemonSet's desired
node count. Nodes that have left the cluster cannot be queried.

### 4. Check what was copied

The script reports the result for each node. Copies are grouped
by node in the output directory:

```sh
find "$EXPORT_DIR" -type f -name '*.tar.zst'
```

- **No logs available:** AOD has not created `/var/lib/aod/batches` on that
  node. This is not an export failure. There is no need to create the directory;
  the exporter continues with the remaining nodes.
- **Zero archives:** The node's bundle directory exists but contains no
  retained archives matching your selection.
- **Skipping:** The exporter could not inspect this node. It reports
  whether no collector was found, a pod is marked for deletion with no
  replacement, a pod is not running (with its name and phase), or multiple
  non-terminating collector pods match.
  This does not mean the node has no bundles. Skips alone do not fail an
  export if at least one collector was usable.
- **Nonzero exit:** If no collector is usable, the exporter exits without
  creating the output folder. Discovery, listing, copy, verification, or
  local output errors also fail the export. Verified copies are kept.
  Resolve the reported error and retry into a new output directory.

To list an archive's contents without extracting it, run
`tar --zstd -tf /path/to/ARCHIVE.tar.zst`. Bundles can contain node-wide logs
and data from multiple workloads. Review locally and share only approved
bundles through your support channel.

See the [export design and flow diagram](design.md) for why the exporter
reads node-local bundles through collector pods.
