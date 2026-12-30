# AOD diagnostics on AKS

Run one privileged AOD collector per eligible Linux/amd64 node. The current
profile observes NFSv4.1 activity from other pods; it does not install a node service, mount
customer shares, generate traffic or upload diagnostics. See the
[AKS design and validation results](design.md).

**Customers:** Follow the [AKS install quickstart](deployment/README.md)
using the `deployment/` folder supplied by your AOD maintainer. No repo clone is needed.

## Prepare the image (maintainer)

Follow the [developer runbook](image/README.md) to select an Ubuntu amd64 DEB,
build and publish the image, and share `REGISTRY/aodv2:TAG`. The
[image design](image/design.md) shows what gets packaged and checked.

## Install and configure (cluster administrator)

Before sharing the deployment folder, set the image registry and tag in
[kustomization.yaml](deployment/kustomization.yaml), confirm the target nodes in
[daemonset.yaml](deployment/daemonset.yaml), and set retention in
[config.yaml](deployment/config.yaml). Give the customer the prepared `deployment/`
folder. One [setting](deployment/README.md#start-and-stop-collection) starts or stops AOD on all nodes,
and replacement pods follow it.

### NFS collection settings

**The current config is for the isolated [NFS demo](../tests/personal_aks_testing/demo/README.md)
only.** It uses a one-second watch interval and triggers on 20 writes slower
than 50 ms, or on a single `NFS4ERR_NOENT` or `NFS4ERR_NOTEMPTY` error. Both
rules collect mounts, journalctl, dmesg and syslogs, and share one `tcpdump`
recorder.
Retention is one day with a 128 MiB bundle budget. Review the triggers,
capture settings and retention before sharing the deployment folder.

Node mount snapshots require an AOD
build that honors `mounts_path`. The config sets it to `/reference/node-mounts`,
where the DaemonSet mounts the node's `/proc/1/mounts` read-only. Builds that
read only `/proc/mounts` capture the pod's mount table. To disable recording,
remove `tcpdump` from **both** rules. Use at most one recorder for NFS:

| Selection | Node effect |
|---|---|
| `tcpdump` | Rotating packet files, NFS port 2049, on the node network. Keep both `-C` and `-W`; `-s` limits bytes per packet but does not guarantee payload redaction. |
| `trace-cmd` | **Keep disabled on AKS.** AOD resets the node's shared tracer, which can disrupt other tracing sessions. Unexpected termination can leave events enabled, and even a graceful stop may leave the per-CPU buffer size changed. |

NFS eBPF detection and quick diagnostics work without either recorder.
The DaemonSet still mounts tracefs writable even when `trace-cmd` is off.

## Retrieve an incident (no upload)

For manual retrieval, give the operator the optional `log_export/` folder.
Follow the [kubectl log export guide](log_export/README.md) to copy retained
bundles from one node or all collectors, optionally filtered by UTC incident
window. This folder is not required for deployment. Exec into a privileged collector is
powerful access; do not grant it as a general read-only viewer role.

## Retention and removal

Before restarting AOD, [review SpaceWatcher retention](deployment/design.md#retention-on-restart).
It can prune existing bundles immediately on startup.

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

For rollout validation see the [two-node acceptance test](../tests/personal_aks_testing/README.md).
