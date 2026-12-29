# Deploy and manage AOD on AKS

> [!WARNING]
> Keep `trace-cmd` disabled on AKS. It changes the node's shared kernel
> tracer and can leave tracing active after the collector is gone.

## Deploy

Use the supplied `deployment/` folder, Bash, `kubectl` and `jq`. Set the
registry and tag in [kustomization.yaml](kustomization.yaml) to a collector
image that supports the systemd lifecycle. Older images may record immediately.

Set retention under `cleanup` in [config.yaml](config.yaml). Defaults:
`max_log_age_days: 2` and `max_total_log_size_mb: 0.5` per node. Increase the
test budget before relying on manual export. Size limits can shorten retention.

Choose the context **NAME** from `kubectl config get-contexts` and a namespace
approved for privileged pods, host networking and node mounts.

```bash
cd deployment
CTX="YOUR_CONTEXT_NAME"
NS="YOUR_APPROVED_NAMESPACE"
kubectl --context "$CTX" -n "$NS" apply -k .
kubectl --context "$CTX" -n "$NS" rollout status ds/aodv2 --timeout=5m
```

**A fresh `kubectl apply -k .` deploys collectors but does not start AOD.**
Start collection below. Reapplying preserves the saved state.

## Start and stop collection

> [!WARNING]
> [Export and verify](../log_export/README.md) needed bundles **before starting
> or restarting AOD**. Cleanup can delete them immediately.

Start or stop without `--node` applies to **all eligible Linux/amd64 nodes**
and clears individual settings. New nodes inherit the result.
Run one manager command at a time. Overlapping starts and stops can leave
the service in a different state from the saved request.

**Start monitoring NFS:**

```bash
bash aod_manager.sh start "$CTX" "$NS"
```

**Check status:**

```bash
bash aod_manager.sh status "$CTX" "$NS"
```

```text
NODE    POD          AOD_TARGET  POD_PHASE  COLLECTOR_READINESS
node-1  aodv2-abcde  running     Running    Ready
node-2  aodv2-fghij  idle        Running    Ready
```

- `NODE` and `POD` identify the AKS node and its collector pod.
- `AOD_TARGET` is the saved request for that node: `idle` keeps AOD stopped;
  `running` requests monitoring. It is not a live service check.
- `POD_PHASE` is the Kubernetes pod phase. The pod stays `Running` when AOD stops.
- `COLLECTOR_READINESS` is Kubernetes' last reported `Ready` or `NotReady` status
  for the collector container. The probe expects AOD to be stopped for `idle`
  and active for `running`, so both rows above are healthy. Readiness can lag
  a start or stop. [Check for detections](detect_anomalies.md) separately.

> [!WARNING]
> **Use the manager to keep AOD stopped.** A direct `systemctl stop aodv2`
> is temporary. If the saved state is `running`, AOD starts again on restart
> or pod replacement.

**Stop collection:**

```bash
bash aod_manager.sh stop "$CTX" "$NS"
```

### Find and control one node

Copy **NODE** from `status`, or find your application pod below and copy
**NODE** from its row:

```sh
kubectl --context "$CTX" -n YOUR_WORKLOAD_NAMESPACE get pods -o wide
```

Append `--node` to any manager command. For example, stop only that node:

```sh
NODE="PASTE_NODE_NAME_HERE"
bash aod_manager.sh stop "$CTX" "$NS" --node "$NODE"
```

Settings follow the node name, even if reused. If no collector is found,
check the spelling: the request was saved but not verified.

## Inspect or export diagnostics

To request a snapshot while AOD is running, copy **POD** from `status`:

```sh
POD="PASTE_COLLECTOR_POD_NAME_HERE"
kubectl --context "$CTX" -n "$NS" exec "$POD" -c collector -- systemctl kill --kill-whom=main -s SIGUSR1 aodv2
```

After stopping, confirm each node was verified. Resolve failures and retry.
[Export bundles](../log_export/README.md) while collectors are deployed.
Nothing uploads automatically. Node replacement or scale-in can erase data.

## Update or uninstall

To pick up a new build under the same image tag:

```sh
kubectl --context "$CTX" -n "$NS" rollout restart ds/aodv2
kubectl --context "$CTX" -n "$NS" rollout status ds/aodv2 --timeout=5m
```

To uninstall **after exporting**, run `kubectl --context "$CTX" -n "$NS" delete -k .`
from the same folder. This removes saved settings, not node files.
