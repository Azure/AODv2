# Detect an AOD anomaly on AKS

Use `kubectl logs` to find **when and where** AOD detected an anomaly. This
is a manual check, not an automatic alert. It reads collector messages, not
the diagnostic files. You need permission to list pods and read pod logs
(`pods/log`) in the AOD namespace. You don't need `kubectl exec` for this check.

## 1. Identify the collectors

In Bash, set the context and namespace you used for deployment:

```bash
CTX="YOUR_CONTEXT_NAME"
NS="YOUR_APPROVED_NAMESPACE"
kubectl --context "$CTX" -n "$NS" get pods -l app.kubernetes.io/name=aodv2 -o wide
```

Check that each expected node has a running collector. Use the `NAME` and
`NODE` columns to map a pod in the log output to its node.

## 2. Find detections in the last 24 hours

```bash
set -o pipefail
kubectl --context "$CTX" -n "$NS" logs -l app.kubernetes.io/name=aodv2 \
  -c collector --prefix --timestamps --since=24h --tail=-1 |
  grep -E 'AOD detected (userspace )?anomaly:'
```

- `-l` (`--selector`) selects **pods** with the AOD label across nodes.
- `-c` (`--container`) selects the **container** named `collector` in each pod.
- `--prefix` identifies the pod and container. `--timestamps` adds the log time.
- `--since=24h` limits the search to the last day. `--tail=-1` avoids the
  ten-line default per pod when using a label selector.

The filter matches both `AOD detected anomaly:` (for example, NFS latency or
errors) and `AOD detected userspace anomaly:` (for example, a socket change).
Note the **pod, anomaly type and UTC detection time** in each matching message.
One message may represent several events.

If nothing matches, `grep` exits with status 1. Check for `kubectl` errors
and rerun without the pipe and `grep` to confirm that logs are accessible.
No match means no detection was found in the **available** logs, not that
there was no incident. Rotation and pod replacement can remove history.
For a restarted container in an existing pod, check its previous instance:

```bash
kubectl --context "$CTX" -n "$NS" logs POD_NAME -c collector --previous --timestamps
```

## 3. Check collection before exporting

Replace `POD_NAME` with the collector name from step 1:

```bash
kubectl --context "$CTX" -n "$NS" logs POD_NAME -c collector --timestamps --since=24h |
  grep -E 'Completed log collection for anomaly event|snapshot bundled:'
```

Match the event type and time to the detection. A path after `quick=` means
the quick archive was created. Optional packet or trace archives finish
separately; look for a path after `snapshot bundled:`. A value of `None`
in either message is **not** an archive. Nearby
requests may share a capture or be skipped during recorder cooldown. If a
message is missing, check the unfiltered logs for errors or collection still
in progress.

Use the [export guide](../log_export/README.md) to copy and verify retained
archives. Export all retained bundles or choose a UTC window around the
**detection**, not the completion time. If filtering by node, use the node
name, not the pod name. Export while the collector is running on the
original node, before retention or node
removal can delete the data.
