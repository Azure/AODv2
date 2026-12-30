# AOD on AKS: live demo

Six apps on three nodes use one NFS share. Each app does 10 operations in 10
seconds. **Every operation has a 10% chance of going wrong**, so each run is
different: usually 2 to 11 problems, 6 on average. AOD should detect all of them.

| Node | What can go wrong in app A | What can go wrong in app B |
|---|---|---|
| 1 | Slow writes | Looks up a missing file |
| 2 | Slow writes | Deletes a folder that is not empty |
| 3 | Slow writes | Opens a missing file |

- **The slow writes are real.** The app writes 64 MB at once, so the requests
  queue up and take about 140 ms each instead of 6 ms. AOD's rule is "20 or more
  writes slower than 50 ms", so it ignores the normal writes.
- **The errors are real** answers from the NFS server. The rule is one error.
- The normal operations are read, write, open, make folder, list folder, chmod,
  rename, symlink, hard link and delete.

## What the demo shows

| Step | Same as on a VM |
|---|---|
| 1. Deploy | Installing the package |
| 2. Start | `systemctl enable --now aodv2` |
| 3. Detect problems | |
| 4. Look at the logs on a node | Looking in `/var/log/aod/batches` |
| 5. Copy the logs to this computer | Copying from `/var/log/aod/batches` |
| 6. Take a snapshot and inspect its logs | `systemctl kill -s SIGUSR1 aodv2` |
| 7. Change the settings | Editing `config.yaml`, then `systemctl restart aodv2` |
| 8. Stop | `systemctl disable --now aodv2` |
| 9. Uninstall | `dnf remove aodv2` |

## Before the demo

Open three terminals on the operator VM, and one editor tab.

| Window | Shows |
|---|---|
| **Terminal 1** | Every command you type |
| **Terminal 2** | AOD's messages from all nodes |
| **Terminal 3** | CPU and memory of AOD on one node, every second |
| **Editor tab** | AOD's settings: [config.yaml](../../../deploy_aks/deployment/config.yaml) |

**Terminal 1.** Make the lab the default cluster and namespace, so that no command
needs `--context` or `-n`. This changes `~/.kube/config`. Also back up the settings,
because step 7 changes them.

```bash
cd ~/repos/AODv2          # Your clone of this branch.
CTX=sreyas-aks-aod-lab
NS=aod-lab
DEMO=tests/personal_aks_testing/demo
kubectl config use-context "$CTX"
kubectl config set-context --current --namespace="$NS"
cp deploy_aks/deployment/config.yaml ~/aod-demo-config.yaml
```

Start the lab if it is stopped. The second command must show three Ready nodes,
and the third must show nothing. Otherwise [clean up](#after-the-demo) first.

```bash
az aks start -g sreyas-aks-rg -n "$CTX"
kubectl get nodes
kubectl get ds,pods
```

Create the six apps.

```bash
mapfile -t NODES < <(kubectl get nodes -o name | cut -d/ -f2 | sort)
bash "$DEMO/setup.sh" "$CTX" "$NS" sreyas-aod-nfs-lab-pvc "${NODES[@]}"
```

**Terminal 2.** The loop reconnects when AOD pods are created or replaced. It is
empty until AOD starts.

```bash
while true; do kubectl logs -f -l app.kubernetes.io/name=aodv2 --prefix 2>/dev/null; sleep 5; done
```

**Terminal 3.** `systemd-cgtop` is systemd's own live view of CPU and memory. It
shows errors until AOD is deployed, and reconnects when the pod is replaced.

```bash
while true; do kubectl exec -it ds/aodv2 -- nsenter -t 1 -C systemd-cgtop -d 1; sleep 3; done
```

- `system.slice/aodv2.service` is AOD with `tcpdump` and the NFS tools. It is only
  there while AOD is on.
- `/` is the whole pod. Its memory is what the 512 MB limit counts.
- `%CPU` is of one core, so the 250m limit is 25%.

**Editor tab.** Open `deploy_aks/deployment/config.yaml`.

## The demo

Type everything in **Terminal 1**.

### 1. Deploy AOD to every node

First show the editor tab. Point at `track_commands` (writes slower than 50 ms),
`track_errors` (which errors count), `actions` (which logs to save) and `cleanup`
(when old logs are deleted).

```bash
kubectl get pods -o wide                      # Only the apps, two per node.
kubectl apply -k deploy_aks/deployment
kubectl rollout status ds/aodv2
kubectl get pods -o wide                      # Now also one aodv2 pod per node.
```

Say: a DaemonSet puts one AOD pod on every node, and on any node added later.
Nothing is installed on the nodes. Terminal 3 has no `aodv2.service` line, because
deploying does not start AOD.

### 2. Start AOD on all nodes

```bash
kubectl set env ds/aodv2 AOD_SERVICE=start
kubectl rollout status ds/aodv2
```

Say: Terminal 2 shows `AODv2 service started successfully` for each pod after a few
seconds, and `aodv2.service` appears in Terminal 3. The limits are 250m CPU and
512 MB per node. Then show that it is the same `systemd` service as on a VM:

```bash
kubectl exec ds/aodv2 -- systemctl status aodv2 -n 0
```

The list shows AOD, `nfsslower`, `nfsiosnoop` and `tcpdump`.

### 3. Cause problems and watch AOD detect them

```bash
RUN=$(mktemp -d ~/aod-demo.XXXXXX)/run
python3 "$DEMO/simulate.py" --context "$CTX" --namespace "$NS" --run "$RUN"
```

- **Terminal 1:** what each app does. Yellow is slow, red is an error.
- **Terminal 2:** `detected anomaly` for each yellow or red cell, and nothing for
  normal operations. Then `Completed log collection` and `tcpdump snapshot bundled`,
  with the file names.
- **Terminal 3:** close to 0% before the run, then a short rise while AOD saves the
  logs, if that node had a problem in this run.

### 4. Look at the logs on a node

Open a shell in one AOD pod. `/var/lib/aod` in the pod is a folder on the node's own
disk, so the logs stay there when the pod is replaced.

```bash
kubectl exec -it ds/aodv2 -- bash
```

**Inside the pod**, list what AOD saved, newest first. `aod_quick` files have the logs
and `aod_capture` files have the packets. Each problem has both, but two problems close
together can share one capture.

```bash
cd /var/lib/aod/batches
ls -lht | head
```

Open the newest capture file and show the NFS packets inside:

```bash
rm -rf /tmp/open; mkdir /tmp/open
python3 -m tarfile -e "$(ls -t aod_capture_*_nfs_* | head -1)" /tmp/open
ls -lh /tmp/open
tcpdump -nn -r /tmp/open/cap.pcap0 | tail -5
```

Open the newest log file and show a few lines:

```bash
python3 -m tarfile -e "$(ls -t aod_quick_*_nfs_* | head -1)" /tmp/open
cd /tmp/open/aod_quick_*
ls -lh
grep 'detected anomaly' journalctl.log | tail -1     # The node's log at that moment
tail -3 dmesg.log                                    # Kernel messages
grep ' nfs4 ' mounts.log | head -1                   # The node's NFS mounts
exit
```

Say: AOD collected the last five minutes of the node's logs by itself, at the moment
of the problem. The lab encrypts NFS traffic, so the packets show when traffic
happened, not its content.

### 5. Copy the logs from all nodes to this computer

```bash
python3 deploy_aks/log_export/export_logs.py --context "$CTX" --namespace "$NS" \
  --start "$(cat "$RUN/start")" --end "$(cat "$RUN/end")" --output "$RUN/bundles"
ls "$RUN"/bundles/*
python3 "$DEMO/verify_demo.py" --run "$RUN"
```

The last command lists every problem the apps had and when AOD detected it. It should
end with the same number twice, such as `AOD detected 6 of 6 problems`. `Detected after`
counts from the start of the operation until AOD noticed the problem. Slow writes take
about a second, because the write must finish first and AOD checks once a second. AOD
collects the logs right after that.

### 6. Take a snapshot when nothing is wrong

```bash
for p in $(kubectl get pods -l app.kubernetes.io/name=aodv2 -o name); do
  kubectl exec $p -- systemctl kill --kill-whom=main -s SIGUSR1 aodv2
done
```

Say: this saves the same logs on demand, without stopping AOD. Terminal 2 shows a
file with `aod_snapshot` in its name for each node.

Wait for a snapshot to finish in **Terminal 2**. From the same line, copy the pod name
(just `aodv2-...`) and the `aod_snapshot...tar.zst` filename. In **Terminal 1**, run
this block and paste each value when prompted:

```bash
read -rp 'AOD pod: ' POD
read -rp 'Snapshot filename: ' SNAPSHOT
kubectl exec -i "$POD" -- bash -s -- "${SNAPSHOT##*/}" <<'BASH'
set -e
cd /var/lib/aod/batches
ls -lh -- "$1"
out=$(mktemp -d)
python3 -m tarfile -e "$1" "$out"
find "$out" -type f -printf '%P\n'
find "$out" -type f \( -name journalctl.log -o -name dmesg.log \) -exec tail -v -n 3 {} +
find "$out" -type f -name mounts.log -exec grep -m 1 ' nfs4 ' {} \;
BASH
```

Point out the files in the snapshot, then the journal entries, kernel messages and NFS
mount. These are saved logs, not the live stream in Terminal 2. Repeat with another pod
and its matching filename to show a different node.

### 7. Change the settings on all nodes

In the **editor tab**, make AOD ignore missing files. Change this line and save:

```yaml
      track_errors: [NFS4ERR_NOENT, NFS4ERR_NOTEMPTY]     # Before
      track_errors: [NFS4ERR_NOTEMPTY]                    # After
```

Apply it and start AOD again:

```bash
kubectl apply -k deploy_aks/deployment
kubectl set env ds/aodv2 AOD_SERVICE=start
kubectl rollout status ds/aodv2
```

Say: one edit reaches every node. `apply` also puts `AOD_SERVICE` back to `stop`,
as in `daemonset.yaml`, so we start AOD again.

Wait for `started successfully` in Terminal 2. Then run a new simulation with a random
seed and copy its logs:

```bash
python3 "$DEMO/simulate.py" --context "$CTX" --namespace "$NS" --run "$RUN-2"
python3 deploy_aks/log_export/export_logs.py --context "$CTX" --namespace "$NS" \
  --start "$(cat "$RUN-2/start")" --end "$(cat "$RUN-2/end")" --output "$RUN-2/bundles"
python3 "$DEMO/verify_demo.py" --run "$RUN-2"
```

If the new run includes `BAD LOOKUP` or `BAD OPEN`, expect `not detected` because AOD
now ignores missing files. You can compare the bundle counts:

```bash
find "$RUN/bundles" -name '*.zst' | wc -l       # Before the change
find "$RUN-2/bundles" -name '*.zst' | wc -l     # After the change
```

The workloads can differ, so use the verification output rather than the bundle counts
alone to check the settings change.

### 8. Stop AOD on all nodes

```bash
kubectl set env ds/aodv2 AOD_SERVICE=stop
kubectl rollout status ds/aodv2
```

Say: AOD saves a final bundle on each node, shown as `bundled at shutdown` in
Terminal 2. The pods stay, but `aodv2.service` is gone from Terminal 3.

### 9. Uninstall AOD from every node

**Optional: first clear the logs on the nodes.** This permanently deletes everything
AOD saved on all nodes, including earlier runs. It needs the AOD pods, so do it before
uninstalling. Copies on this computer are not affected.

```bash
for p in $(kubectl get pods -l app.kubernetes.io/name=aodv2 -o name); do
  kubectl exec $p -- sh -c 'rm -f /var/lib/aod/batches/aod_*.tar.zst; ls /var/lib/aod/batches | wc -l'
done
```

It prints `0` for each node. Then uninstall:

```bash
kubectl delete -k deploy_aks/deployment
kubectl get ds,pods -o wide
```

Say: the DaemonSet and its pods are gone, and the apps were never touched. Logs that
AOD already saved stay on the nodes, unless you cleared them.

## After the demo

Press Ctrl+C in Terminal 2, and `q` then Ctrl+C in Terminal 3. Then in **Terminal 1**, restore the settings,
remove the apps and stop the lab. Reload the editor tab if it asks.

```bash
cp ~/aod-demo-config.yaml deploy_aks/deployment/config.yaml
kubectl delete ds aodv2 --ignore-not-found
kubectl delete pod nfs-app-{1,2,3}{a,b}
kubectl get cm -o name | grep aodv2-config | xargs -r kubectl delete
az aks stop -g sreyas-aks-rg -n "$CTX"
```

Do not delete the PVC.

**To run the demo again** without stopping the lab, restore the settings with the
`cp` command above and start from step 1.

## If something goes wrong

| Problem | What to do |
|---|---|
| `missed schedule` or `worker stopped` | A slow `kubectl` connection. Run step 3 again. |
| `not detected` in step 5 | Look for `ERROR` in Terminal 2, then repeat steps 3 and 5. |
| `File exists` in step 5 or 7 | That folder is from an earlier try. Run step 3 again to get a new one. |
| `release unlocked lock` in Terminal 2 after starting | A rare AOD start-up bug that loses the first anomaly. Run `kubectl rollout restart ds/aodv2` and `kubectl rollout status ds/aodv2` before the workload. |
| Terminal 2 misses a pod | Press Ctrl+C twice and run its command again. |
| AOD is off after step 7 | `apply` turned it off. Run the `set env` command again. |

## Optional: the kernel's own NFS counters

To prove that AOD and Linux agree, run this in another terminal:

```bash
watch -n 1 'for a in 1a 2a 3a; do echo "== nfs-app-$a"; kubectl exec nfs-app-$a -- grep -wE "WRITE:|OPEN:|LOOKUP:|REMOVE:" /proc/self/mountstats; done'
```

The first number is how many times the operation ran, and the last is how many
failed: `LOOKUP` on node 1, `REMOVE` on node 2 and `OPEN` on node 3.

`watch.py` shows the same things in a shorter, coloured form: `logs` for Terminal 2,
`ops` for these counters, and `usage` for CPU and memory of each AOD process on all
three nodes.
