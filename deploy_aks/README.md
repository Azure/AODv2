# NFS diagnostics on AKS

Run one privileged AOD collector per eligible Linux/amd64 node. It observes
NFSv4.1 traffic from other pods; it does not install a node service, mount
customer shares, generate traffic or upload diagnostics. See the
[AKS design and validation results](design.md).

## Prepare the image (maintainer)

Use a trusted Linux/amd64 build machine and a **local** Docker/BuildKit engine.
Build from the repository root using the prebuilt `nfsslower`, `nfsiosnoop`,
and `libringbuf_shim.so` in `src/bin/`. No submodule checkout or rebuild is
needed when those files are present:

```sh
docker build --platform linux/amd64 -f deploy_aks/Dockerfile -t YOUR_REGISTRY/aodv2:YOUR_TAG .
```

The three native files are not tracked by Git. For a fresh checkout, populate
`src/bin/` with a matched Linux/amd64 set from a trusted build of the pinned
`monitoring_tools` revision. The [Dockerfile](Dockerfile) imports the runtime
and runs both loaders with `--help`; these checks do not verify where the
binaries came from or whether they can attach to a particular node kernel.

For the same runtime with an extra build-time smoke test, use
`-f deploy_aks/DockerFile_max` instead. [DockerFile_max](DockerFile_max)
also checks that `journalctl`, `tail`, `tcpdump`, `trace-cmd`, `findmnt`,
and `mount` are on `PATH`.

Publish through your registry's approved process. In [kustomization.yaml](kustomization.yaml),
replace the `registry.example.invalid/aodv2` placeholder with the approved
image repository for your cluster (`newName`) and set `digest` to
the published image digest (or use `newTag` instead of `digest`). No tools or
packages are downloaded at pod startup.

## Install and configure (cluster administrator)

Use a dedicated namespace approved for privileged pods, host networking, and
the [declared host paths](daemonset.yaml). Do not relax cluster-wide admission
policy. The operator is responsible for image pull access and sufficient
node disk/memory. Only trusted administrators should be able to modify this
workload, its image or ConfigMaps, or exec into its pods.

Every selected node must expose a working syslog socket at `/dev/log`. The
collector keeps logging to stderr and also sends warnings and errors to that
socket. If the path is missing or is not a socket, the collector cannot start
on that node. Use the [standalone socket probe](../tests/aks/README.md#syslog-socket-probe-one-node-no-rollout)
to verify delivery on an unfamiliar node image before rolling out.

1. Review the [NFS config](config.yaml). Set thresholds, actions and retention
   for this cluster. Keep **both** `aod_output_dir` values at `/var/lib/aod`:
   this is the node volume the cleanup worker and exporter use.
2. Select eligible node pools in [daemonset.yaml](daemonset.yaml); add specific
   tolerations if the target pools are tainted. Do not run two collectors on
   the same node (including a host-installed AOD). If an older DaemonSet has a
   different name, remove it and wait for its collectors to stop before applying
   this version; Kubernetes treats the new name as a separate DaemonSet. The resource settings are
   starting values, not measured production bounds.
3. Use your approved namespace (examples below use `aod-system`), confirm the
   kubectl context, then render and deploy:

   ```sh
   kubectl config current-context
   kubectl kustomize deploy_aks
   kubectl -n aod-system apply -k deploy_aks
   kubectl -n aod-system rollout status ds/aodv2
   kubectl -n aod-system get ds aodv2
   kubectl -n aod-system get pods -l app.kubernetes.io/name=aodv2 -o wide
   ```

Compare desired/ready pods and node names with the intended pools. `Running`
does **not** prove attachment: a node without an NFS workload may not yet
expose NFS module BTF or tracepoints. Check `kubectl -n aod-system logs POD -c collector`
for loader failures/retries and use real workload-generated bundles to verify
coverage. If failures continue with an active NFS mount, inspect node BTF,
tracefs, the selected image and pod events (including OOM kills).

### Can customers change the config?

Yes. Edit [config.yaml](config.yaml) in the deployment copy and `apply -k`
again. Kustomize creates a content-named ConfigMap and updates the DaemonSet's
pod template. Kubernetes replaces collectors one node at a time; each reads
the new file via `AOD_CONFIG` at startup. No image rebuild, SSH, or live
reload is involved. Editing a running pod or its generated ConfigMap is not
the update mechanism. Roll back by reapplying the last known-good files.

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

Export first; then `kubectl -n aod-system delete -k deploy_aks` with the
installed configuration. Old generated ConfigMaps from prior updates can
be removed after confirming they are no longer referenced or needed for
rollback. Uninstall does not erase the node directory; arrange deletion
through your node-data retention process. Do not delete the workload PVC.

For rollout validation see the [two-node acceptance test](../tests/aks/README.md).
