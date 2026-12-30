# Two-node AKS acceptance test (operator-run)

Use an isolated cluster or two quiet, dedicated Linux/amd64 test nodes with
no other AOD collector. This test deliberately uses sensitive thresholds;
**never apply its config to production**. Prepare the collector image as in
the testing guide. Keep the same unique
image tag throughout the test so replacement pods run the same software.
Provide a dedicated NFSv4.1
RWX test PVC accessible to UID/GID 1000 in the workload namespace. This
fixture does not provision storage, install packages on nodes or upload data.
The verifier uses Python 3.9+, GNU tar and zstd on the operator workstation.
The commands require Bash, `kubectl` and `jq`.
This profile also checks for changes in established TCP connections to remote
port 2049 once per watch interval (one second). Neither `tcpdump` nor `trace-cmd`
is enabled.

1. Label **only** the two test nodes `aodv2-test=true`. In a namespace
   approved for the collector, apply the [test overlay](kustomization.yaml),
   not a second copy of the base. It reuses the actual image, DaemonSet and
   host paths and substitutes a write/ENOENT profile. Check desired = ready =
   2 and one pod on each intended node:

   ```sh
   kubectl -n aod-system apply -k tests/personal_aks_testing
   kubectl -n aod-system rollout status ds/aodv2
   kubectl -n aod-system get ds aodv2
   kubectl -n aod-system get pods -l app.kubernetes.io/name=aodv2 -o wide
   ```

   **Real image check:** unlike the build smoke test, this runs against pods
   booted with the image's actual entrypoint. Set `IMAGE` to the exact image
   reference you built, not a value read back from the cluster.

   ```bash
   CTX=$(kubectl config current-context)
   IMAGE=YOUR_REGISTRY/aodv2:YOUR_UNIQUE_TAG
   bash tests/personal_aks_testing/check_image.sh "$CTX" aod-system "$IMAGE" idle
   ```

   On a fresh deployment of the systemd image, verify that each collector boots with `systemctl
   is-system-running` reporting `running` and `systemctl is-active aodv2`
   reporting `inactive` (exit 3). From the repository root, start AOD on both
   nodes. Both pods are replaced, so expect new UIDs and zero restarts.

   ```sh
   CTX=$(kubectl config current-context)
   collectors() {
     kubectl -n aod-system get pods -l app.kubernetes.io/name=aodv2 \
       -o custom-columns='NODE:.spec.nodeName,NAME:.metadata.name,UID:.metadata.uid,RESTARTS:.status.containerStatuses[?(@.name=="collector")].restartCount'
   }
   service() {
     kubectl -n aod-system set env ds/aodv2 "AOD_SERVICE=$1" &&
       kubectl -n aod-system rollout status ds/aodv2 --timeout=5m
   }
   collectors
   service start
   collectors
   service start    # Same value: the UIDs must not change.
   collectors
   bash tests/personal_aks_testing/check_image.sh "$CTX" aod-system "$IMAGE" running
   ```

   This checks PID 1, systemd, cgroup and BPF mounts, service state and restarts.
   It does not prove that the NFS tools attached. Verify actual bundles in step 3.
   Reapplying the overlay resets `AOD_SERVICE` to `stop`, so do not reapply it
   until step 5.

   **Check one-node control and readiness before generating traffic.** Set
   `POD` to one collector's name. Stop only its service. Expect NotReady until
   you start it again. Neither pod should restart.

   ```sh
   kubectl -n aod-system exec "$POD" -c collector -- systemctl stop aodv2
   kubectl -n aod-system wait --for=condition=Ready=false "pod/$POD" --timeout=2m
   kubectl -n aod-system exec "$POD" -c collector -- systemctl start aodv2
   kubectl -n aod-system wait --for=condition=Ready "pod/$POD" --timeout=2m
   collectors
   ```

   Require unchanged pod UIDs and restart counts.

2. Make two copies of [workload.yaml](workload.yaml), one per node. Set the
   names to `aod-test-writer-a` / `aod-test-writer-b`, substitute each node's
   `kubernetes.io/hostname` label and the test claim, and apply them in its
   namespace. Wait for both pods to be Ready. Allow the loaders to attach
   after mount; inspect collector logs if they continue to exit. There must
   be no unrelated NFS traffic while attributing test events.

3. From the repository root, record a UTC window and generate a write/fsync
   and a unique failed lookup in **each separate workload pod**. Set `NS` to
   the workload namespace, `NODE_A` and `NODE_B` to the Kubernetes node names.

   ```sh
   START=$(date -u +%FT%TZ)
   for id in a b; do
     kubectl -n "$NS" exec -i "aod-test-writer-$id" -- python3 - \
       < tests/personal_aks_testing/trigger.py > "trigger-$id.txt" || exit 1
   done
   sleep 6
   END=$(date -u +%FT%TZ)
   python3 deploy_aks/log_export/export_logs.py --start "$START" --end "$END" --output before
   UID_A=$(kubectl -n "$NS" get pod aod-test-writer-a -o jsonpath='{.metadata.uid}')
   UID_B=$(kubectl -n "$NS" get pod aod-test-writer-b -o jsonpath='{.metadata.uid}')
   python3 tests/personal_aks_testing/verify.py "before/$NODE_A" trigger-a.txt "$UID_A"
   python3 tests/personal_aks_testing/verify.py "before/$NODE_B" trigger-b.txt "$UID_B"
   ```

   Require **both** latency and error bundles per node, with a detection
   timestamp in the respective operation window (plus collection slack) and
   a `mounts.log` containing the correct workload UID in an NFS mount target.
   A Ready pod, interactive snapshot or nonempty archive alone is not a pass.
   If bundling is still in progress, retry export into a new directory.

   The test profile also requests `journalctl`, `dmesg`, and `syslogs` on
   both triggers. The verifier checks the mount snapshot, not those logs.
   For each archive it names, use `tar --zstd -tvf ARCHIVE` locally to see
   the members and sizes. Inspect `journalctl.log` for node journal records
   from the last five minutes, `dmesg.log` for kernel journal records from
   that window (`journalctl -k`, not the `dmesg` command), and `syslogs.log`
   for up to 100 lines from the node's `/var/log/syslog`. Don't count a
   missing file, an empty file, or `-- No entries --` as collected records.
   A quiet journal window and an unavailable source are different: check the
   corresponding command in the collector if the bundle has no records.
   Keep node-wide log contents on the trusted operator machine.

   To test `sockconn` separately, let the collector take its baseline, then
   open one additional TCP connection from the node's network namespace to a
   dedicated lab listener on port 2049. Hold it open for several watch intervals,
   close it, and wait several more intervals. Leave the existing NFS mount alone.
   On an otherwise quiet node, expect `Sockconn change for nfs: +1 -0` followed by
   `+0 -1` in the collector log, and a timestamp-matched
   `aod_quick_*_nfs_sockconn.tar.zst` containing `mounts.log` for each change.
   The write/lookup verifier does not check this trigger.

4. Delete **only the collector pod on node A**, not the node or workload.
   Wait for a new Ready pod with a **different UID on node A** and exactly
   two Ready collectors again. Confirm the replacement started AOD by itself.
   Set `POD` to the new pod name; expect `0` and `active`:

   ```sh
   kubectl -n aod-system get pod "$POD" -o jsonpath='{.status.containerStatuses[?(@.name=="collector")].restartCount}{"\n"}'
   kubectl -n aod-system exec "$POD" -c collector -- systemctl is-active aodv2
   ```

   Re-export the original window and compare it
   byte-for-byte, then require a fresh pair of events on the replacement:

   ```sh
   python3 deploy_aks/log_export/export_logs.py --node "$NODE_A" --start "$START" --end "$END" --output retained
   diff -qr "before/$NODE_A" "retained/$NODE_A"
   START2=$(date -u +%FT%TZ)
   kubectl -n "$NS" exec -i aod-test-writer-a -- python3 - \
     < tests/personal_aks_testing/trigger.py > trigger-replaced.txt
   sleep 6
   END2=$(date -u +%FT%TZ)
   python3 deploy_aks/log_export/export_logs.py --node "$NODE_A" --start "$START2" --end "$END2" --output after
   python3 tests/personal_aks_testing/verify.py "after/$NODE_A" trigger-replaced.txt "$UID_A"
   ```

5. Run `service stop`. Require two new Ready collectors, each with inactive
   AOD, and a new `aod_shutdown` bundle on each node. Repeat `service stop` and
   confirm pod UIDs are unchanged. Export the original window to a fresh
   directory and compare with `before` to verify idle access.

6. Remove the two test workload pods, `kubectl -n aod-system delete -k tests/personal_aks_testing`
   and remove the test labels. Retain or discard node bundles and local
   exports according to your incident policy. Do not delete the PVC as part
   of collector cleanup.

## SpaceWatcher retention (one node, no rollout)

Pick the collector on a dedicated test node. Stream the [test](spacewatcher.py)
into it from the repository root:

```sh
kubectl -n "$NS" exec -i "$POD" -c collector -- \
  env PYTHONPATH=/opt/aodv2/src python3 - < tests/personal_aks_testing/spacewatcher.py
```

This runs the image's real worker in a separate process with its own cleanup
config (1 MiB, one day, one-second interval). It creates sparse fixtures in a
fresh private directory under `/var/lib/aod`, outside the live `batches`
directory, and removes that private directory on exit. Expect both `PASS age`
and `PASS size` and a zero exit status. This checks retention on the node
volume, not the live daemon's scheduling or ConfigMap. No image build, pod
restart, or change to the running collector's retention is needed.

## Syslog socket probe (one node, no rollout)

The standalone [probe pod](syslog-probe.yaml) mounts just the node's `/dev/log`
socket and calls the existing AOD logger once. It does not start the daemon or
mount its data. A read-only socket mount still permits sending to host syslog;
use only on an approved test node. The probe is not part of the test overlay.

From the repo root, set `CTX`, `NS`, and `NODE` to the lab context, namespace,
and node name. Use the existing collector on that node as both the image source
and the reader for the node journal:

```bash
k() { kubectl --context="$CTX" -n "$NS" "$@"; }
COL=$(k get pods -l app.kubernetes.io/name=aodv2 \
  --field-selector "spec.nodeName=${NODE:?},status.phase=Running" \
  -o jsonpath='{.items[0].metadata.name}')
IMAGE=$(k get pod "${COL:?}" -o jsonpath='{.spec.containers[?(@.name=="collector")].image}')
PROBE=$(sed -e "s|REPLACE_NODE|${NODE:?}|" -e "s|REPLACE_IMAGE|${IMAGE:?}|" \
  tests/personal_aks_testing/syslog-probe.yaml | k create -f - -o name)
k wait --for=jsonpath='{.status.phase}'=Succeeded "${PROBE:?}" --timeout=90s
```

If the wait fails, inspect `k describe "$PROBE"`; a missing socket or an
admission denial is a test finding, not a reason to loosen cluster policy.
If the pod succeeded, verify delivery (a logging error need not cause a nonzero
exit):

```bash
MARK="AOD-SYSLOG-PROBE $(k get "$PROBE" -o jsonpath='{.metadata.uid}')"
k logs "$PROBE" -c probe
k exec "$COL" -c collector -- journalctl --no-pager -o cat \
  -t aodv2 _TRANSPORT=syslog --grep="$MARK"
```

Require the same UID-tagged warning in both outputs, with no logging traceback
in the pod. The transport filter excludes copies forwarded from container
stderr. If the node uses a syslog receiver instead of journald, check its
configured sink for the same marker and `aodv2` tag. After inspection, delete
only the generated probe with `k delete "$PROBE"`.
