# Design: exporting AOD bundles from AKS nodes

## Why read through a pod if the bundles live on the node?

The [DaemonSet](../deployment/daemonset.yaml) mounts the node's `/var/lib/aod`
at the same path inside the collector pod using `hostPath`. This is one
directory, not two copies. If one pod writes a bundle and dies, a replacement
pod on the **same node** can read it as long as the bundle is still on disk.
A pod on a different node sees that other node's directory instead.

The Kubernetes Node API can list nodes, but it doesn't tell us which ones
have files in `/var/lib/aod/batches`. Reading the directory directly on a
node would require separate OS access, such as SSH. Instead, the
[exporter](export_logs.py) uses `kubectl exec` in the existing collector to
read the mounted directory. It needs neither a node login nor a new pod.

**No running collector means the node could not be inspected, not that it has
no bundles.** The exporter reports "no logs available" only when it can
inspect the node through the collector and finds no `batches` directory.

**During a rollout**, the exporter never reads from a pod marked for deletion,
even if it still shows `Running`. It uses a running replacement on the same
node without warning about the old pod. If there is no replacement, the
exporter names the terminating pod in the node's skip message. If a replacement is
present but not running, it reports the replacement's phase instead.
An incomplete export does not wait for a replacement or retry a failed copy.
Retry with the same options and a new local folder once the replacement is
running on the same node. It can read any bundles still retained there, but
it can't recover diagnostics that were never collected while AOD was down.

## How the exporter works

The exporter works **one node at a time**. On each node it runs the
[listing helper](list_bundles.py) once through the collector pod. The helper
reads filenames and sizes, not archive contents. The workstation downloads
only the matching archives before moving to the next node.

```mermaid
flowchart TD
    Start["Read the requested nodes and validate the optional UTC window"]
    Candidates["In the selected namespace, get the aodv2 DaemonSet and list all pods<br/>labeled app.kubernetes.io/name=aodv2. These pods are the candidates."]
    Find["For each candidate on a selected node: check that the DaemonSet owns it.<br/>Note terminating pods only to explain a missing replacement."]
    Prepare["Report skipped nodes. If any collector is usable, create a new local output folder."]
    List["For each usable collector: list archive filenames and byte sizes"]
    Select["Keep completed AOD bundles on this node.<br/>Filter by detection time only if a UTC window was supplied."]
    Copy["For each matching archive: copy it to this node's local folder.<br/>Verify size, compression, and tar contents before renaming it."]
    Report["After each node: report the archive count, no logs available, or an error"]
    Done["After all nodes: exit with success or incomplete export"]

    Start --> Candidates --> Find --> Prepare --> List --> Select --> Copy --> Report --> Done
```

The exporter does not compare the number of collectors to the DaemonSet's
desired node count. It reports requested nodes with no pod and skips
unusable collectors. If none are usable, it exits nonzero before creating
the output folder. Otherwise, skips do not affect the exit status. A listing
or transfer failure still makes the export fail; other nodes are processed
and earlier verified copies stay.
