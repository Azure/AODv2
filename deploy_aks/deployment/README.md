# Deploy and manage AOD on AKS

> [!WARNING]
> **Isolated lab only.** These settings count a single failed NFS operation as a
> problem and record NFS packets on the whole node.

This runs one AOD pod on every Linux/amd64 node. **The pod is always running, but
AOD inside it can be off or on**, like a VM where AOD is installed and you choose
when to start it.

| | AOD off (after deploying) | AOD on |
|---|---|---|
| **Setting** | `AOD_SERVICE=stop` | `AOD_SERVICE=start` |
| **AOD pod** | Running and Ready | Running and Ready |
| **Watches for NFS problems** | No | Yes |
| **Saves new bundles** | No | On each problem, on a snapshot, and when turned off |
| **Runs `tcpdump`**, if enabled in `config.yaml` | No | Yes, all the time, even when nothing is wrong. Packets are saved only with a new bundle |
| **Deletes old logs** | No | Yes, as soon as it starts. See [the limits](#when-old-logs-are-deleted) |
| **You can copy logs** | Yes | Yes |

A *bundle* is a `.tar.zst` file of logs, saved on the node in
`/var/lib/aod/batches`.

## Deploy

You need Bash, `kubectl` and this `deployment/` folder. Nodes must run Ubuntu or
Azure Linux 3; Azure Container Linux is not supported.
Use a namespace that allows privileged pods.

1. Set the registry and tag of your AOD image in [kustomization.yaml](kustomization.yaml).
2. Set how long to keep logs under `cleanup` in [config.yaml](config.yaml). The
   lab keeps up to 128 MB per node for one day.
3. Deploy:

```bash
cd deployment
CTX="YOUR_CONTEXT_NAME"          # From: kubectl config get-contexts
NS="YOUR_APPROVED_NAMESPACE"
kubectl --context "$CTX" -n "$NS" apply -k .
kubectl --context "$CTX" -n "$NS" rollout status ds/aodv2 --timeout=5m
```

AOD is now installed on every node, but **off**.

## Start and stop collection

> [!WARNING]
> **Starting AOD deletes old logs from the nodes**, using the `cleanup` limits in
> [config.yaml](config.yaml). To keep logs for later, first
> [copy them somewhere else](#keep-logs-for-later).

```bash
kubectl --context "$CTX" -n "$NS" set env ds/aodv2 AOD_SERVICE=start   # or stop
kubectl --context "$CTX" -n "$NS" rollout status ds/aodv2 --timeout=5m
```

This turns AOD on or off on all nodes together, including nodes added later. It
replaces the AOD pods; your application pods are not affected. Stopping can take
up to two minutes, because AOD first saves a final bundle on each node.

While AOD is on, [check for detections](detect_anomalies.md) or
[copy the logs](../log_export/README.md). Nothing is uploaded automatically.

## When old logs are deleted

Each time AOD starts, and while it stays on, it clears `/var/lib/aod/batches` on
the node using these limits in [config.yaml](config.yaml):

| Setting | What AOD deletes | When it checks |
|---|---|---|
| `max_log_age_days` | Bundles older than this | At start, then once every `max_log_age_days` |
| `max_total_log_size_mb` | The oldest bundles, when the total gets close to this | At start, then every `cleanup_interval_sec` |

"Each time AOD starts" includes a restart, an upgrade and a settings change. While
AOD is off, it deletes nothing, but the logs keep getting older. If AOD was off for
a week, last week's logs are deleted as soon as you start it.

### Keep logs for later

Do not rely on the nodes to store logs. Copy them to another folder, such as one on
your computer. AOD never deletes these copies:

```bash
python3 ../log_export/export_logs.py --context "$CTX" --namespace "$NS" \
  --output "$HOME/aod-logs-$(date -u +%Y-%m-%d_%H-%M-%S)"
```

This works with AOD on or off, and copies the logs from all nodes. See
[more options](../log_export/README.md). Logs left on a node are also lost if that
node is deleted or replaced.

## Change settings or upgrade

> [!IMPORTANT]
> **Starting or stopping AOD does not need `apply`.** `set env` takes effect by itself.
> Use `apply` only after you edit a file in this folder.

1. Edit [config.yaml](config.yaml) or [daemonset.yaml](daemonset.yaml), or change the
   image tag in [kustomization.yaml](kustomization.yaml).
2. Apply the change. This replaces the AOD pods on all nodes together:

   ```bash
   kubectl --context "$CTX" -n "$NS" apply -k .
   ```

3. If AOD was on, start it again, because `apply` **turns AOD off**:

   ```bash
   kubectl --context "$CTX" -n "$NS" set env ds/aodv2 AOD_SERVICE=start
   kubectl --context "$CTX" -n "$NS" rollout status ds/aodv2 --timeout=5m
   ```

`apply` turns AOD off because it puts `AOD_SERVICE` back to the value in
`daemonset.yaml`, which is `stop`. This happens even if you edited nothing. To skip
step 3, change that value to `start`.

To pick up a new image under the **same** tag, `apply` is not enough. This does not
turn AOD off:

```bash
kubectl --context "$CTX" -n "$NS" rollout restart ds/aodv2
```

## Check status

```bash
kubectl --context "$CTX" -n "$NS" get pods -l app.kubernetes.io/name=aodv2 -o wide
```

| `AOD_SERVICE` | Ready | NotReady |
|---|---|---|
| `stop` | Normal: AOD is off | The pod is still starting |
| `start` | AOD is on | AOD has stopped or keeps failing; check `kubectl logs` |

A Ready pod does not tell you whether AOD is on. To see the setting:

```bash
kubectl --context "$CTX" -n "$NS" set env ds/aodv2 --list
```

## Commands compared with a VM

| What you do | On a VM | On AKS, all nodes |
|---|---|---|
| **Install** | DEB: `apt install ./aodv2.deb` (starts AOD)<br>RPM: `dnf install ./aodv2.rpm` (doesn't start AOD) | `kubectl apply -k .` (doesn't start AOD) |
| **Start** | `systemctl enable --now aodv2` | `kubectl set env ds/aodv2 AOD_SERVICE=start` (replaces the AOD pods) |
| **Stop** | `systemctl disable --now aodv2` | `kubectl set env ds/aodv2 AOD_SERVICE=stop` (replaces the AOD pods) |
| **Snapshot** (AOD must be on) | `systemctl kill --kill-whom=main -s SIGUSR1 aodv2` | `for p in $(kubectl get pods -l app.kubernetes.io/name=aodv2 -o name); do kubectl exec $p -- systemctl kill --kill-whom=main -s SIGUSR1 aodv2; done` |
| **Check status** | `systemctl status aodv2` | `kubectl get pods -l app.kubernetes.io/name=aodv2 -o wide` |
| **See messages** | `journalctl -u aodv2 -f` | `kubectl logs -f -l app.kubernetes.io/name=aodv2 --prefix --max-log-requests=100` |
| **Change settings** | Edit `/etc/aodv2/config.yaml`, then `systemctl restart aodv2` | Edit `config.yaml`, then `kubectl apply -k .` |
| **Limit CPU and memory** | `systemctl edit aodv2`, then `systemctl restart aodv2` | Edit `daemonset.yaml`, then `kubectl apply -k .` |
| **Copy logs** | Copy from `/var/log/aod/batches` | Run [`export_logs.py`](../log_export/README.md) |
| **Upgrade** | Install the new DEB or RPM | Change the image tag, then `kubectl apply -k .` |
| **Uninstall** | `apt remove aodv2` or `dnf remove aodv2` | `kubectl delete -k .` |

VM commands need `sudo`. On Azure Linux 3, use `tdnf` instead of `dnf`. Add
`--context "$CTX" -n "$NS"` to each `kubectl` command unless they are your current
context and namespace. `--max-log-requests` must be at least the number of nodes.

### One node only

`systemctl` works inside an AOD pod as on a VM. The change lasts until that pod is
replaced; the new pod follows `AOD_SERVICE` again.

```bash
POD="PASTE_AOD_POD_NAME_HERE"
kubectl --context "$CTX" -n "$NS" exec "$POD" -- systemctl start aodv2   # or stop, status
```

## Uninstall

[Copy the logs you need](#keep-logs-for-later) first, while the AOD pods are still
there. Then run this from the same folder:

```bash
kubectl --context "$CTX" -n "$NS" delete -k .
```

Logs stay on the nodes. ConfigMaps from earlier settings also stay; remove them with:

```bash
kubectl --context "$CTX" -n "$NS" get configmap -o name | grep '/aodv2-config-' |
  xargs -r kubectl --context "$CTX" -n "$NS" delete
```
